#!/bin/sh
# Idempotent bootstrap (issues #11, #66, ADR-0005), run by the Job
# lakekeeper-bootstrap-<revision> in lh-catalog:
#   1. bucket   create S3 bucket $BUCKET on SeaweedFS if it is missing;
#   2. server   run Lakekeeper's server bootstrap if it hasn't been done;
#   3. warehouse create warehouse $WAREHOUSE if it is missing; if it exists,
#               push the current S3 key pair to it as its storage credential
#               (ADR-0005 amendment "Manual S3 key rotation"); then check its
#               storage and delete profile.
# A step that has nothing to do prints "already exists".
#
# JSON: every request body is built with `jq -n` (--arg for plain values)
# and every response is parsed with jq. $JQ is the pinned binary from the
# official jq image, mounted as an image volume; nothing is downloaded at
# runtime.
#
# Credentials: AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY come from the
# lh-catalog Secret by secretKeyRef. They are never in argv and never printed:
# xtrace stays off, jq reads them from its environment (env.<name>), curl
# reads them from a config on stdin (-K -) and request bodies from stdin
# (--data-binary @-). A key with a control character fails the Job before any
# request; the error names the variable, never its value. Response bodies
# that are printed go through redact() first.
set -eu

: "${CATALOG_URL:?}" "${S3_ENDPOINT:?}" "${S3_REGION:?}" "${BUCKET:?}"
: "${WAREHOUSE:?}" "${KEY_PREFIX:?}" "${DELETE_PROFILE:?}" "${READY_TIMEOUT:?}"
: "${AWS_ACCESS_KEY_ID:?}" "${AWS_SECRET_ACCESS_KEY:?}"
JQ="${JQ:-/tools/jq}"

MGMT="$CATALOG_URL/management/v1"
TMP="$(mktemp -d)"
OUT="$TMP/out"
WH="$TMP/warehouse.json"

log() { printf '%s\n' "$*"; }
fail() {
  printf 'FAIL: %s\n' "$*"
  exit 1
}

# Print file $1 with every occurrence of either S3 key replaced, as a literal
# string (awk index, no regex), so no key material reaches the log. Used only
# on bodies that are printed, never to parse JSON. Each key is hidden in its
# raw form and in its JSON-escaped form (#107: a body that echoes a key with
# `"` or `\` shows it as `\"` or `\\`); the escaped forms come from jq, see
# ID_JSON and SECRET_JSON below. awk reads all four from its environment, so
# none is in argv. Longer forms are replaced first, so a raw key that is part
# of an escaped one cannot leave a fragment behind. The scan moves past each
# replacement, so a key that occurs in "[REDACTED]" cannot loop forever, and
# an empty form is skipped, so it never redacts everything.
redact() {
  RK1="$AWS_ACCESS_KEY_ID" RK2="$AWS_SECRET_ACCESS_KEY" \
  RK3="$ID_JSON" RK4="$SECRET_JSON" \
  awk 'BEGIN {
         n = 0
         for (j = 1; j <= 4; j++) {
           v = ENVIRON["RK" j]
           if (v == "") continue
           dup = 0
           for (m = 1; m <= n; m++) if (k[m] == v) dup = 1
           if (dup) continue
           # insertion sort, longest first
           for (m = n; m >= 1 && length(k[m]) < length(v); m--) k[m + 1] = k[m]
           k[m + 1] = v
           n++
         }
       }
       { for (j = 1; j <= n; j++) {
           out = ""; rest = $0
           while ((i = index(rest, k[j])) > 0) {
             out = out substr(rest, 1, i - 1) "[REDACTED]"
             rest = substr(rest, i + length(k[j]))
           }
           $0 = out rest
         }
         print }' "$1"
}

[ -x "$JQ" ] || fail "jq not found at $JQ (the jq image volume is mounted there)"

# A key with CR, LF or another control character can't go on one curl config
# line safely, so it fails here, before any request. The message names the
# variable only.
for var in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY; do
  case "$var" in
    AWS_ACCESS_KEY_ID) val="$AWS_ACCESS_KEY_ID" ;;
    *) val="$AWS_SECRET_ACCESS_KEY" ;;
  esac
  case "$val" in
    *[[:cntrl:]]*) fail "$var contains a control character (CR, LF or another); fix the S3 key pair" ;;
  esac
done
val=""
# JSON-escaped form of each key, without the outer quotes, for redact().
# jq reads the keys from its environment, so they are not in argv. @json
# escapes every character that JSON escapes; the control-character check
# above means the result never ends in a newline that $(...) would strip.
ID_JSON="$("$JQ" -rn 'env.AWS_ACCESS_KEY_ID | @json | .[1:-1]')" ||
  fail "jq could not JSON-escape AWS_ACCESS_KEY_ID"
SECRET_JSON="$("$JQ" -rn 'env.AWS_SECRET_ACCESS_KEY | @json | .[1:-1]')" ||
  fail "jq could not JSON-escape AWS_SECRET_ACCESS_KEY"
# curl splits `user = "<id>:<secret>"` at the first colon, so a colon in the
# access key id would shift part of it into the secret.
case "$AWS_ACCESS_KEY_ID" in
  *:*) fail "AWS_ACCESS_KEY_ID contains a colon; fix the S3 key pair" ;;
esac

# curl config line `user = "<id>:<secret>"`, with `\` and `"` escaped in both
# keys. jq reads the keys from its environment, so they are not in argv.
curl_user() {
  "$JQ" -rn '"user = \"" + ([env.AWS_ACCESS_KEY_ID, env.AWS_SECRET_ACCESS_KEY]
    | map(gsub("(?<c>[\\\\\"])"; "\\\(.c)")) | join(":")) + "\""'
}

# jq expression for the S3 storage credential, keys from jq's environment.
CREDENTIAL='{"type": "s3", "credential-type": "access-key",
  "aws-access-key-id": env.AWS_ACCESS_KEY_ID,
  "aws-secret-access-key": env.AWS_SECRET_ACCESS_KEY}'

# Built once and checked, so a jq failure stops the Job here, not as an
# HTTP error from a curl that ran without credentials. printf is a shell
# builtin, so the config never reaches argv.
CURL_CFG="$(curl_user)" || fail "jq could not build the curl credentials"

# s3 <curl args...>: one SigV4-signed, path-style request to the S3 gateway.
# Prints the HTTP status; the body goes to $OUT.
s3() {
  printf '%s\n' "$CURL_CFG" |
    curl -sS -K - --aws-sigv4 "aws:amz:$S3_REGION:s3" -o "$OUT" -w '%{http_code}' "$@"
}

# lk <method> <path> [curl args...]: one request to the management API.
# Prints the HTTP status; the body goes to $OUT.
lk() {
  m="$1" p="$2"
  shift 2
  curl -sS -X "$m" -H 'Content-Type: application/json' -o "$OUT" -w '%{http_code}' "$@" "$MGMT$p"
}

# wait_for <name> <url>: until <url> answers with any HTTP status.
wait_for() {
  t=0
  until curl -s -o /dev/null --max-time 5 "$2"; do
    t=$((t + 5))
    [ "$t" -lt "$READY_TIMEOUT" ] || fail "$1 not reachable at $2 after ${READY_TIMEOUT}s"
    log "waiting for $1 ($2)"
    sleep 5
  done
}

log "==> bootstrap: catalog $CATALOG_URL, S3 $S3_ENDPOINT (region $S3_REGION, path-style)"
wait_for "S3 gateway" "$S3_ENDPOINT/"
wait_for "Lakekeeper" "$CATALOG_URL/health"

# --- 1. bucket ----------------------------------------------------------------
code="$(s3 --head "$S3_ENDPOINT/$BUCKET")"
case "$code" in
  200) log "bucket $BUCKET: already exists" ;;
  404)
    code="$(s3 -X PUT "$S3_ENDPOINT/$BUCKET")"
    [ "$code" = 200 ] || {
      redact "$OUT"
      fail "create bucket $BUCKET: HTTP $code"
    }
    log "bucket $BUCKET: created (HTTP $code)"
    ;;
  *) fail "HEAD bucket $BUCKET: HTTP $code" ;;
esac

# --- 2. Lakekeeper server bootstrap -------------------------------------------
code="$(lk GET /info)"
[ "$code" = 200 ] || {
  redact "$OUT"
  fail "GET /management/v1/info: HTTP $code"
}
bootstrapped="$("$JQ" -r '.bootstrapped | if type == "boolean" then tostring else error("not a boolean") end' "$OUT" 2>/dev/null)" ||
  fail "GET /management/v1/info: no boolean \"bootstrapped\" in the response"
if [ "$bootstrapped" = true ]; then
  log "server bootstrap: already exists (server is bootstrapped)"
else
  body="$("$JQ" -n '{"accept-terms-of-use": true}')" ||
    fail "jq could not build the bootstrap request body"
  code="$(printf '%s' "$body" | lk POST /bootstrap --data-binary @-)"
  case "$code" in
    2??) log "server bootstrap: done (HTTP $code)" ;;
    *)
      redact "$OUT"
      fail "POST /management/v1/bootstrap: HTTP $code"
      ;;
  esac
fi

# --- 3. warehouse -------------------------------------------------------------
# find_warehouse: write the warehouse whose name is exactly $WAREHOUSE to $WH,
# or leave $WH empty if it isn't listed. Lakekeeper never returns the storage
# credential.
find_warehouse() {
  code="$(lk GET /warehouse)"
  [ "$code" = 200 ] || {
    redact "$OUT"
    fail "GET /management/v1/warehouse: HTTP $code"
  }
  # shellcheck disable=SC2016 # $name is a jq variable, not a shell one.
  "$JQ" -c --arg name "$WAREHOUSE" \
    '[.warehouses[] | select(.name == $name)]
     | if length > 1 then error("not unique") else .[] end' \
    "$OUT" >"$WH" 2>/dev/null ||
    fail "GET /management/v1/warehouse: no warehouse list in the response, or $WAREHOUSE is not unique"
}

find_warehouse
if [ -s "$WH" ]; then
  log "warehouse $WAREHOUSE: already exists"
  id="$("$JQ" -r '."warehouse-id" // .id // empty' "$WH")"
  [ -n "$id" ] || fail "warehouse $WAREHOUSE: listed without an id"
  # Push the current key pair on every run, so a re-run after a manual key
  # rotation updates the credential Lakekeeper signs with (ADR-0005). The
  # response (the warehouse, without its credential) isn't printed on success.
  body="$("$JQ" -n "{\"new-storage-credential\": $CREDENTIAL}")" ||
    fail "jq could not build the storage credential request body"
  code="$(printf '%s' "$body" |
    lk POST "/warehouse/$id/storage-credential" --data-binary @-)"
  case "$code" in
    2??) log "storage credential: synced" ;;
    *)
      redact "$OUT"
      fail "POST /management/v1/warehouse/$id/storage-credential: HTTP $code"
      ;;
  esac
else
  body="$(
    "$JQ" -n \
      --arg name "$WAREHOUSE" --arg delete "$DELETE_PROFILE" --arg bucket "$BUCKET" \
      --arg prefix "$KEY_PREFIX" --arg endpoint "$S3_ENDPOINT" --arg region "$S3_REGION" \
      "{\"warehouse-name\": \$name,
        \"delete-profile\": {\"type\": \$delete},
        \"storage-profile\": {\"type\": \"s3\", \"flavor\": \"s3-compat\",
          \"bucket\": \$bucket, \"key-prefix\": \$prefix, \"endpoint\": \$endpoint,
          \"region\": \$region, \"path-style-access\": true, \"sts-enabled\": false,
          \"remote-signing-enabled\": true, \"remote-signing-url-style\": \"path\"},
        \"storage-credential\": $CREDENTIAL}"
  )" || fail "jq could not build the warehouse request body"
  code="$(printf '%s' "$body" | lk POST /warehouse --data-binary @-)"
  case "$code" in
    2??) log "warehouse $WAREHOUSE: created (HTTP $code)" ;;
    *)
      redact "$OUT"
      fail "POST /management/v1/warehouse: HTTP $code"
      ;;
  esac
  find_warehouse
  [ -s "$WH" ] || fail "warehouse $WAREHOUSE not listed after create"
fi

# The listed warehouse (storage and delete profile, no credential).
log "warehouse $WAREHOUSE:"
redact "$WH"

# The settings ADR-0005 depends on must hold also for a warehouse that already
# existed; a mismatch fails the Job instead of silently passing.
# shellcheck disable=SC2016 # $sp, $bucket etc. are jq variables.
mismatch="$(
  "$JQ" -r --arg bucket "$BUCKET" --arg endpoint "$S3_ENDPOINT" --arg delete "$DELETE_PROFILE" '
    def want(what; ok): if ok then empty else what end;
    ."storage-profile" as $sp
    | [ want("status active"; .status == "active"),
        want("storage-profile type s3"; $sp.type == "s3"),
        want("bucket \($bucket)"; $sp.bucket == $bucket),
        want("endpoint \($endpoint)"; ($sp.endpoint // "") | startswith($endpoint)),
        want("flavor s3-compat"; $sp.flavor == "s3-compat"),
        want("path-style-access true"; $sp."path-style-access" == true),
        want("sts-enabled false"; $sp."sts-enabled" == false),
        want("remote-signing-enabled true"; $sp."remote-signing-enabled" == true),
        want("remote-signing-url-style path"; $sp."remote-signing-url-style" == "path"),
        want("delete-profile \($delete)"; ."delete-profile".type == $delete) ]
    | join(", ")' "$WH"
)" || fail "warehouse $WAREHOUSE: could not parse the listed warehouse"
[ -z "$mismatch" ] || fail "warehouse $WAREHOUSE: expected $mismatch"
log "warehouse $WAREHOUSE: profile checked (s3-compat, path-style, STS off, remote signing path, delete $DELETE_PROFILE)"
log "==> bootstrap: done"
