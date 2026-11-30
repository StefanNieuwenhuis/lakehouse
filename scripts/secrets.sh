#!/usr/bin/env bash
# scripts/secrets.sh - owner: platform-engineer (ADR-0005, issue #6).
#
# The only path that decrypts the lakehouse credentials. Called by
# `make secrets` (apply) and `make secrets-verify` (verify) in mk/deploy.mk,
# both under the cluster lock (scripts/cluster-lock.sh).
#
# Usage
#   secrets.sh apply    ensure the age key and .env.dev.sops, then apply each
#                       value as a Kubernetes Secret only in the namespaces of
#                       the ADR-0005 placement table.
#   ROTATE=s3 secrets.sh apply
#                       the same, but the three S3 Secrets may differ from the
#                       cluster: a differing one is applied and logged
#                       `rotated` (#66, ADR-0005 amendment "Manual S3 key
#                       rotation"). Any other differing Secret still fails.
#   secrets.sh verify   per Secret key, print the sha256 of the in-cluster
#                       value, the sha256 of the decrypted file value, and
#                       whether they match. Exits 1 on any mismatch.
#
# Files
#   Age key     ${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}, mode
#               0600, generated with age-keygen only if missing. Its public
#               recipient is derived with `age-keygen -y`, so no .sops.yaml
#               with a personal recipient exists in the repo.
#   Credentials ${SECRETS_ENV_FILE:-<main checkout>/.env.dev.sops}: a SOPS
#               (age) encrypted dotenv file, gitignored (.env.dev*). The
#               default is the main checkout's root (the parent of git's
#               common dir), so every worktree shares one file and a fresh
#               worktree never generates a second set of values.
#
# Values are generated in memory only when a key is missing; existing values
# are never changed or rotated. A cluster value that differs from the file is
# refused, except for the S3 Secrets with ROTATE=s3, after the user changed
# the S3 key pair in the file by hand. Decryption happens in memory: plaintext lives
# only in shell variables and pipes (printf is a builtin, so values never show
# up in a process argument list). No heredocs or here-strings, because bash
# 3.2 (macOS /bin/bash) backs them with temp files. Nothing here enables
# xtrace, and every message names keys, never values.
#
# Environment (set by mk/deploy.mk)
#   SOPS_VERSION, AGE_VERSION  pinned versions; the tools must match exactly.
#   KUBE_CONTEXT               kubectl context (the minikube profile, `dev`).
#   CLUSTER_LOCK               path to scripts/cluster-lock.sh.
#   ROTATE                     empty (unset) or s3; s3 only with apply.
set -euo pipefail
set +x
umask 077

die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "==> secrets: $*"; }

cmd="${1:-}"
case "$cmd" in
  apply|verify) ;;
  *) die "usage: secrets.sh <apply|verify>" ;;
esac

: "${SOPS_VERSION:?SOPS_VERSION is not set (run through make)}"
: "${AGE_VERSION:?AGE_VERSION is not set (run through make)}"
: "${KUBE_CONTEXT:?KUBE_CONTEXT is not set (run through make)}"
: "${CLUSTER_LOCK:?CLUSTER_LOCK is not set (run through make)}"

# ROTATE is checked before anything is decrypted or applied. Empty counts as
# unset, so a plain `make secrets` behaves as before.
ROTATE="${ROTATE:-}"
case "$ROTATE" in
  "") ;;
  s3) [ "$cmd" = apply ] || die "ROTATE=s3 is valid only with make secrets. Nothing was applied." ;;
  *) die "ROTATE accepts only s3 (make secrets ROTATE=s3). Nothing was applied." ;;
esac

"$CLUSTER_LOCK" held || die "secrets.sh $cmd must run under the cluster lock; use make secrets or make secrets-verify."

# --- Placement (ADR-0005) ---------------------------------------------------
# One entry per Secret: <namespace>:<name>:<type>. Nothing goes to lh-ops.
PLACEMENT="lh-storage:s3-credentials:Opaque
lh-storage:seaweedfs-s3-config:Opaque
lh-storage:pg-lakekeeper:kubernetes.io/basic-auth
lh-catalog:s3-credentials:Opaque
lh-catalog:pg-lakekeeper:kubernetes.io/basic-auth
lh-catalog:lakekeeper-encryption-key:Opaque"

# The Secrets that hold the S3 key pair: the only ones ROTATE=s3 may change.
is_s3_secret() { # <ns> <name>
  case "$1/$2" in
    lh-storage/s3-credentials|lh-storage/seaweedfs-s3-config|lh-catalog/s3-credentials) return 0 ;;
    *) return 1 ;;
  esac
}

# Splits a PLACEMENT entry into the caller's ns, name and type.
split_entry() { ns="${1%%:*}"; name="${1#*:}"; type="${name#*:}"; name="${name%%:*}"; }

# Keys in .env.dev.sops, in file order.
ENV_KEYS="S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY LAKEKEEPER_PG_PASSWORD LAKEKEEPER_PG_ENCRYPTION_KEY"

LABEL_SELECTOR="app.kubernetes.io/managed-by=make-secrets"
PG_USERNAME="lakekeeper"

keys_of() {
  case "$1" in
    s3-credentials) echo "access-key-id secret-access-key" ;;
    seaweedfs-s3-config) echo "seaweedfs_s3_config" ;;
    pg-lakekeeper) echo "username password" ;;
    lakekeeper-encryption-key) echo "encryption-key" ;;
    *) die "no keys defined for Secret $1" ;;
  esac
}

# --- Tools ------------------------------------------------------------------
install_hint() {
  case "$1" in
    sops) echo "https://github.com/getsops/sops/releases/tag/v${SOPS_VERSION}" ;;
    *) echo "https://github.com/FiloSottile/age/releases/tag/${AGE_VERSION}" ;;
  esac
}

check_tool() { # <tool> <want>
  local tool="$1" want="$2" have
  command -v "$tool" >/dev/null 2>&1 \
    || die "$tool $want is required, found: not installed. Install the release from $(install_hint "$tool") onto PATH or into .tools/bin."
  case "$tool" in
    sops) have="$(sops --version --disable-version-check 2>/dev/null | awk 'NR==1 {print $2}')" ;;
    *) have="$("$tool" --version 2>/dev/null | head -n1)" ;;
  esac
  [ "$have" = "$want" ] \
    || die "$tool $want is required, found: ${have:-unknown version} at $(command -v "$tool"). Install the release from $(install_hint "$tool")."
}

check_tool sops "$SOPS_VERSION"
check_tool age "$AGE_VERSION"
check_tool age-keygen "$AGE_VERSION"
for t in kubectl openssl base64 awk git; do
  command -v "$t" >/dev/null 2>&1 || die "$t not found; it is needed by make secrets."
done
if command -v sha256sum >/dev/null 2>&1; then SHA=(sha256sum); else SHA=(shasum -a 256); fi

kc() { kubectl --context "$KUBE_CONTEXT" "$@"; }

# sha256 of stdin, hex only.
digest() { "${SHA[@]}" | awk '{print $1}'; }

# --- Paths ------------------------------------------------------------------
common_dir="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
  || die "not inside a git checkout; run make secrets from the lakehouse repo."
main_root="$(dirname "$common_dir")"
ENV_FILE="${SECRETS_ENV_FILE:-$main_root/.env.dev.sops}"
KEY_FILE="${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}"
case "$ENV_FILE" in /*) ;; *) die "SECRETS_ENV_FILE must be an absolute path." ;; esac
case "$KEY_FILE" in /*) ;; *) die "SOPS_AGE_KEY_FILE must be an absolute path." ;; esac

# sops reads only this key file, never a key from the environment.
unset SOPS_AGE_KEY SOPS_AGE_KEY_CMD SOPS_AGE_SSH_PRIVATE_KEY_FILE
export SOPS_AGE_KEY_FILE="$KEY_FILE"

# The credentials file must never be committable.
env_dir="$(dirname "$ENV_FILE")"
if git -C "$env_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
   && ! git -C "$env_dir" check-ignore -q "$ENV_FILE"; then
  # The checkout holding the file doesn't ignore it. Tolerated only while the
  # .env.dev* rule exists in this checkout's .gitignore but hasn't reached the
  # main checkout yet (a worktree branch ahead of main).
  top="$(git rev-parse --show-toplevel)"
  git -C "$top" check-ignore -q --no-index "$(basename "$ENV_FILE")" \
    || die "$(basename "$ENV_FILE") is not gitignored; add .env.dev* to .gitignore first."
  echo "WARNING: $env_dir does not gitignore $(basename "$ENV_FILE") yet (its .gitignore lacks .env.dev*). Never git add it there." >&2
fi

file_mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }

# --- Age key ----------------------------------------------------------------
ensure_age_key() {
  if [ ! -e "$KEY_FILE" ]; then
    [ "$cmd" = apply ] || die "age key missing at $KEY_FILE; run make secrets first."
    mkdir -p "$(dirname "$KEY_FILE")"
    chmod 700 "$(dirname "$KEY_FILE")"
    # age-keygen prints only the public key (on stderr).
    age-keygen -o "$KEY_FILE" 2>/dev/null || die "age-keygen could not create $KEY_FILE."
    chmod 600 "$KEY_FILE"
    log "generated a new age key at $KEY_FILE (mode 0600). Back it up now (infra/minikube/README.md)."
  fi
  [ -f "$KEY_FILE" ] || die "$KEY_FILE is not a regular file."
  local mode
  mode="$(file_mode "$KEY_FILE")"
  case "$mode" in
    600|400) ;;
    *) die "$KEY_FILE has mode $mode; it must be 0600 (chmod 600 it)." ;;
  esac
  RECIPIENT="$(age-keygen -y "$KEY_FILE" 2>/dev/null)" || die "could not derive the age recipient from $KEY_FILE."
  case "$RECIPIENT" in age1*) ;; *) die "$KEY_FILE does not hold an age X25519 identity." ;; esac
}

# --- Credentials file -------------------------------------------------------
# PLAIN holds the decrypted dotenv text, in memory only.
PLAIN=""

decrypt_env() {
  PLAIN="$(sops decrypt --input-type dotenv --output-type dotenv "$ENV_FILE" 2>/dev/null)" \
    || die "could not decrypt $ENV_FILE with the age key at $KEY_FILE (sops output suppressed). If the key was lost, see infra/minikube/README.md."
}

# Prints the value of key $1 from PLAIN; returns 1 if absent.
get_val() {
  local line IFS='
'
  set -f
  for line in $PLAIN; do
    case "$line" in
      "$1="*) set +f; printf '%s' "${line#*=}"; return 0 ;;
    esac
  done
  set +f
  return 1
}

generate() {
  case "$1" in
    # 20 characters, A-Z0-9, the usual S3 access key shape.
    S3_ACCESS_KEY_ID) openssl rand -hex 10 | tr '[:lower:]' '[:upper:]' ;;
    S3_SECRET_ACCESS_KEY) openssl rand -hex 20 ;;
    LAKEKEEPER_PG_PASSWORD) openssl rand -hex 32 ;;
    LAKEKEEPER_PG_ENCRYPTION_KEY) openssl rand -hex 32 ;;
    *) die "no generator for $1" ;;
  esac
}

# Encrypts PLAIN (from stdin, via a pipe) into ENV_FILE, atomically.
write_env() {
  local tmp
  tmp="$(mktemp "$env_dir/.env.dev.sops.tmp.XXXXXX")"
  # Only ciphertext ever reaches this temp file.
  if ! printf '%s\n' "$PLAIN" | sops encrypt --age "$RECIPIENT" \
        --input-type dotenv --output-type dotenv \
        --filename-override "$ENV_FILE" /dev/stdin >"$tmp" 2>/dev/null; then
    rm -f "$tmp"
    die "sops could not encrypt $ENV_FILE (output suppressed)."
  fi
  chmod 600 "$tmp"
  mv -f "$tmp" "$ENV_FILE"
}

ensure_env() {
  local k v added=""
  if [ -e "$ENV_FILE" ]; then
    decrypt_env
  else
    [ "$cmd" = apply ] || die "$ENV_FILE is missing; run make secrets first."
    log "$ENV_FILE is missing; generating new random values"
  fi
  for k in $ENV_KEYS; do
    if ! get_val "$k" >/dev/null; then
      v="$(generate "$k")"
      [ -n "$v" ] || die "could not generate $k."
      if [ -n "$PLAIN" ]; then PLAIN="$PLAIN
$k=$v"; else PLAIN="$k=$v"; fi
      added="$added $k"
    fi
  done
  v=""
  if [ -n "$added" ]; then
    [ "$cmd" = apply ] || die "$ENV_FILE lacks keys:$added; run make secrets first."
    write_env
    # Re-read the file just written, so what is applied is what is stored.
    decrypt_env
    log "added to $(basename "$ENV_FILE"):$added (encrypted for $RECIPIENT)"
  else
    log "$(basename "$ENV_FILE"): all keys present, values unchanged"
  fi
  for k in $ENV_KEYS; do
    v="$(get_val "$k")" || die "$k is missing from $ENV_FILE after update."
    case "$v" in
      "") die "$k is empty in $ENV_FILE." ;;
      *[!A-Za-z0-9]*) die "$k in $ENV_FILE has characters outside [A-Za-z0-9]." ;;
    esac
  done
}

# --- Secret values ----------------------------------------------------------
# Prints the value for <secret> <key>, derived from PLAIN.
value_of() {
  case "$1/$2" in
    s3-credentials/access-key-id) get_val S3_ACCESS_KEY_ID ;;
    s3-credentials/secret-access-key) get_val S3_SECRET_ACCESS_KEY ;;
    pg-lakekeeper/username) printf '%s' "$PG_USERNAME" ;;
    pg-lakekeeper/password) get_val LAKEKEEPER_PG_PASSWORD ;;
    lakekeeper-encryption-key/encryption-key) get_val LAKEKEEPER_PG_ENCRYPTION_KEY ;;
    seaweedfs-s3-config/seaweedfs_s3_config)
      # SeaweedFS S3 identity config, the format the upstream chart's
      # s3.existingConfigSecret expects. The values are [A-Za-z0-9] only
      # (checked above), so they need no JSON escaping.
      printf '{"identities":[{"name":"lakehouse-admin","credentials":[{"accessKey":"%s","secretKey":"%s"}],"actions":["Admin","Read","List","Tagging","Write"]}]}' \
        "$(get_val S3_ACCESS_KEY_ID)" "$(get_val S3_SECRET_ACCESS_KEY)" ;;
    *) die "no value defined for $1/$2" ;;
  esac
}

# base64 of the in-cluster value of <ns> <secret> <key>; empty if absent.
cluster_b64() {
  kc get secret "$2" -n "$1" --ignore-not-found \
    -o go-template="{{with index .data \"$3\"}}{{.}}{{end}}" 2>/dev/null || true
}

cluster_digest() { # <ns> <secret> <key>; prints "absent" if missing
  local b64
  b64="$(cluster_b64 "$1" "$2" "$3")"
  if [ -z "$b64" ]; then echo absent; return; fi
  printf '%s' "$b64" | base64 --decode | digest
}

file_digest() { value_of "$1" "$2" | digest; }

resource_version() {
  kc get secret "$2" -n "$1" --ignore-not-found -o go-template='{{.metadata.resourceVersion}}' 2>/dev/null || true
}

check_cluster() {
  kc version --request-timeout=10s >/dev/null 2>&1 \
    || die "cannot reach the cluster through kubectl context $KUBE_CONTEXT; run make cluster-up."
  local ns
  for ns in lh-storage lh-catalog lh-ops; do
    kc get namespace "$ns" -o name >/dev/null 2>&1 \
      || die "namespace $ns is missing; run make cluster-up."
  done
}

# Writes the Secret manifest for <ns> <name> <type> to stdout.
manifest() {
  local ns="$1" name="$2" type="$3" k b64
  printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: %s\n  namespace: %s\n' "$name" "$ns"
  printf '  labels:\n    app.kubernetes.io/managed-by: make-secrets\n    app.kubernetes.io/part-of: lakehouse\n'
  # CNPG reloads a managed role's password Secret only when it carries this label.
  [ "$name" != pg-lakekeeper ] || printf '    cnpg.io/reload: "true"\n'
  printf 'type: %s\ndata:\n' "$type"
  for k in $(keys_of "$name"); do
    b64="$(value_of "$name" "$k" | base64 | tr -d '\n')"
    printf '  %s: "%s"\n' "$k" "$b64"
  done
}

apply_secrets() {
  local entry ns name type k have want conflicts="" rotating=" " before after
  # Refuse to overwrite a different in-cluster value: no rotation (ADR-0005),
  # so a difference means .env.dev.sops or the age key was replaced. The one
  # exception is ROTATE=s3 for the S3 Secrets (#66): those are collected in
  # `rotating` and applied. Only digests are compared, and none is printed.
  for entry in $PLACEMENT; do
    split_entry "$entry"
    for k in $(keys_of "$name"); do
      have="$(cluster_digest "$ns" "$name" "$k")"
      [ "$have" != absent ] || continue
      want="$(file_digest "$name" "$k")"
      [ "$have" != "$want" ] || continue
      if [ "$ROTATE" = s3 ] && is_s3_secret "$ns" "$name"; then
        case "$rotating" in *" $ns/$name "*) ;; *) rotating="$rotating$ns/$name " ;; esac
      else
        conflicts="$conflicts $ns/$name/$k"
      fi
    done
  done
  have=""; want=""
  if [ -n "$conflicts" ]; then
    die "in-cluster values differ from $(basename "$ENV_FILE") for:$conflicts. Values are never rotated, so the file or age key was probably lost or replaced. Nothing was applied. Recovery (ADR-0005): recreate the cluster with 'minikube delete -p dev' (run it yourself; agents may not), then 'make cluster-up deploy'. See infra/minikube/README.md."
  fi

  for entry in $PLACEMENT; do
    split_entry "$entry"
    before="$(resource_version "$ns" "$name")"
    manifest "$ns" "$name" "$type" \
      | kc apply --server-side --force-conflicts --field-manager=make-secrets -f - >/dev/null 2>&1 \
      || die "kubectl apply failed for Secret $name in $ns (output suppressed so no value can leak)."
    after="$(resource_version "$ns" "$name")"
    if [ -z "$before" ]; then
      log "$ns/$name ($type): created"
    elif case "$rotating" in *" $ns/$name "*) true ;; *) false ;; esac; then
      log "$ns/$name ($type): rotated"
    elif [ "$before" = "$after" ]; then
      log "$ns/$name ($type): unchanged"
    else
      log "$ns/$name ($type): updated"
    fi
  done
}

verify_secrets() {
  local entry ns name type k have want status total=0 bad=0 placed line
  printf '%-11s %-46s %-71s %-71s %s\n' NAMESPACE SECRET/KEY "CLUSTER SHA256" "FILE SHA256" RESULT
  for entry in $PLACEMENT; do
    split_entry "$entry"
    for k in $(keys_of "$name"); do
      total=$((total + 1))
      have="$(cluster_digest "$ns" "$name" "$k")"
      want="$(file_digest "$name" "$k")"
      if [ "$have" = "$want" ]; then status=match; else status=MISMATCH; bad=$((bad + 1)); fi
      printf '%-11s %-46s %-71s %-71s %s\n' "$ns" "$name/$k" "$have" "$want" "$status"
    done
  done

  # No managed Secret may exist outside the placement table (lh-ops included).
  placed="$(for entry in $PLACEMENT; do split_entry "$entry"; echo "$ns/$name"; done)"
  for line in $(kc get secrets -A -l "$LABEL_SELECTOR" \
      -o go-template='{{range .items}}{{.metadata.namespace}}/{{.metadata.name}}{{"\n"}}{{end}}' 2>/dev/null); do
    if ! printf '%s\n' "$placed" | grep -qx "$line"; then
      echo "UNEXPECTED  $line (managed by make secrets, but not in the ADR-0005 placement table)"
      bad=$((bad + 1))
    fi
  done
  if [ -n "$(kc get secrets -n lh-ops -l "$LABEL_SELECTOR" -o name 2>/dev/null)" ]; then
    echo "UNEXPECTED  lh-ops holds a make-secrets Secret"; bad=$((bad + 1))
  else
    echo "lh-ops      no make-secrets Secrets (expected)"
  fi

  if [ "$bad" -eq 0 ]; then
    echo "==> secrets-verify: $total/$total keys match, no Secret outside the placement table"
  else
    die "secrets-verify: $bad problem(s) across $total keys"
  fi
}

ensure_age_key
ensure_env
check_cluster
case "$cmd" in
  apply) apply_secrets; log "done" ;;
  verify) verify_secrets ;;
esac
PLAIN=""
