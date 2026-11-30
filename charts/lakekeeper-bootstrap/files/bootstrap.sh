#!/bin/sh
# Idempotent bootstrap (issue #11, ADR-0005), run by the Job
# lakekeeper-bootstrap-<revision> in lh-catalog:
#   1. bucket   create S3 bucket $BUCKET on SeaweedFS if it is missing;
#   2. server   run Lakekeeper's server bootstrap if it hasn't been done;
#   3. warehouse create warehouse $WAREHOUSE if it is missing, then check its
#               storage and delete profile.
# A step that has nothing to do prints "already exists".
#
# Credentials: AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY come from the
# lh-catalog Secret by secretKeyRef. They are never in argv and never printed:
# xtrace stays off, curl reads them from a config on stdin (-K -) and the
# warehouse request body from stdin (--data-binary @-). Response bodies that
# are printed go through redact() first.
set -eu

: "${CATALOG_URL:?}" "${S3_ENDPOINT:?}" "${S3_REGION:?}" "${BUCKET:?}"
: "${WAREHOUSE:?}" "${KEY_PREFIX:?}" "${DELETE_PROFILE:?}" "${READY_TIMEOUT:?}"
: "${AWS_ACCESS_KEY_ID:?}" "${AWS_SECRET_ACCESS_KEY:?}"

MGMT="$CATALOG_URL/management/v1"
TMP="$(mktemp -d)"
OUT="$TMP/out"

log() { printf '%s\n' "$*"; }
fail() {
  printf 'FAIL: %s\n' "$*"
  exit 1
}

# Print file $1 with every occurrence of either S3 key replaced, as a literal
# string (awk index, no regex), so no key material reaches the log.
redact() {
  awk 'BEGIN { k[1] = ENVIRON["AWS_ACCESS_KEY_ID"]; k[2] = ENVIRON["AWS_SECRET_ACCESS_KEY"] }
       { for (j = 1; j <= 2; j++) {
           if (k[j] == "") continue
           while ((i = index($0, k[j])) > 0)
             $0 = substr($0, 1, i - 1) "[REDACTED]" substr($0, i + length(k[j]))
         }
         print }' "$1"
}

# s3 <curl args...>: one SigV4-signed, path-style request to the S3 gateway.
# Prints the HTTP status; the body goes to $OUT.
s3() {
  printf 'user = "%s:%s"\n' "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" |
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
if grep -q '"bootstrapped":true' "$OUT"; then
  log "server bootstrap: already exists (server is bootstrapped)"
else
  code="$(lk POST /bootstrap --data-binary '{"accept-terms-of-use":true}')"
  case "$code" in
    2??) log "server bootstrap: done (HTTP $code)" ;;
    *)
      redact "$OUT"
      fail "POST /management/v1/bootstrap: HTTP $code"
      ;;
  esac
fi

# --- 3. warehouse -------------------------------------------------------------
# list_warehouse: the JSON object of warehouse $WAREHOUSE from the list, or
# nothing. Lakekeeper never returns the storage credential.
list_warehouse() {
  code="$(lk GET /warehouse)"
  [ "$code" = 200 ] || {
    redact "$OUT"
    fail "GET /management/v1/warehouse: HTTP $code"
  }
  # One object per line, then the one whose name matches exactly.
  sed 's/^{"warehouses":\[//; s/\]}$//; s/},{"id"/}\n{"id"/g' "$OUT" |
    grep -F "\"name\":\"$WAREHOUSE\"" || true
}

wh="$(list_warehouse)"
if [ -n "$wh" ]; then
  log "warehouse $WAREHOUSE: already exists"
else
  # Body on stdin, so the key pair is never in argv.
  code="$(
    printf '{"warehouse-name":"%s","delete-profile":{"type":"%s"},"storage-profile":{"type":"s3","flavor":"s3-compat","bucket":"%s","key-prefix":"%s","endpoint":"%s","region":"%s","path-style-access":true,"sts-enabled":false,"remote-signing-enabled":true,"remote-signing-url-style":"path"},"storage-credential":{"type":"s3","credential-type":"access-key","aws-access-key-id":"%s","aws-secret-access-key":"%s"}}' \
      "$WAREHOUSE" "$DELETE_PROFILE" "$BUCKET" "$KEY_PREFIX" "$S3_ENDPOINT" "$S3_REGION" \
      "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" |
      lk POST /warehouse --data-binary @-
  )"
  case "$code" in
    2??) log "warehouse $WAREHOUSE: created (HTTP $code)" ;;
    *)
      redact "$OUT"
      fail "POST /management/v1/warehouse: HTTP $code"
      ;;
  esac
  wh="$(list_warehouse)"
  [ -n "$wh" ] || fail "warehouse $WAREHOUSE not listed after create"
fi

# The listed warehouse (storage and delete profile, no credential).
printf '%s\n' "$wh" >"$OUT"
log "warehouse $WAREHOUSE:"
redact "$OUT"

# The settings ADR-0005 depends on must hold also for a warehouse that already
# existed; a mismatch fails the Job instead of silently passing.
for want in \
  "\"status\":\"active\"" \
  "\"bucket\":\"$BUCKET\"" \
  "\"endpoint\":\"$S3_ENDPOINT" \
  "\"flavor\":\"s3-compat\"" \
  "\"path-style-access\":true" \
  "\"sts-enabled\":false" \
  "\"remote-signing-enabled\":true" \
  "\"remote-signing-url-style\":\"path\"" \
  "\"delete-profile\":{\"type\":\"$DELETE_PROFILE\""; do
  grep -qF "$want" "$OUT" || fail "warehouse $WAREHOUSE: expected $want"
done
log "warehouse $WAREHOUSE: profile checked (s3-compat, path-style, STS off, remote signing path, delete $DELETE_PROFILE)"
log "==> bootstrap: done"
