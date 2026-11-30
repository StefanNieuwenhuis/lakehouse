#!/usr/bin/env bash
# tests/smoke/secrets_log_scan.sh - owner: test-engineer (issue #12, ADR-0005).
#
# Startup-log credential check, run by `make secrets-log-scan` (and by
# `make smoke-phase1` after the smoke Job), under the cluster lock.
#
# Collects the logs of every container of every pod in SCAN_NAMESPACES
# (default: lh-storage lh-catalog lh-ops), including init containers, the
# previous instance of any restarted container, and the pods of completed
# Jobs. Searches them for every value in the SOPS-encrypted credentials file.
#
# Prints only, per pod, PASS/FAIL and the names of matching keys. It never
# prints a value or a log line. Exits 1 on any match or unreadable log.
#
# Decryption happens in memory, inside this make recipe process: values live
# only in shell variables and are handed to grep through a pipe (process
# substitution), never in a process argument list or a file. No heredocs or
# here-strings (bash 3.2 backs them with temp files). Nothing enables xtrace.
#
# Environment (set by mk/smoke.mk)
#   SOPS_VERSION    pinned sops version (infra/minikube/versions.mk).
#   KUBE_CONTEXT    kubectl context (the minikube profile, `dev`).
#   CLUSTER_LOCK    path to scripts/cluster-lock.sh.
# Optional (same names and defaults as scripts/secrets.sh)
#   SECRETS_ENV_FILE    credentials file; default: the main checkout's
#                       encrypted dotenv file (see scripts/secrets.sh).
#   SOPS_AGE_KEY_FILE   age identity; default ~/.config/sops/age/keys.txt.
#   SCAN_NAMESPACES     space-separated namespaces to scan.
#   SCAN_EXTRA_VALUES_FILE  absolute path to a plaintext KEY=VALUE file of
#                       planted DUMMY values, searched in addition to the
#                       decrypted ones. Only for proving that the scan
#                       detects a planted value; every key must start with
#                       PLANTED_, so a real credentials file is refused.
set -euo pipefail
set +x
umask 077

die() { echo "secrets-log-scan: ERROR: $*" >&2; exit 2; }

: "${SOPS_VERSION:?SOPS_VERSION is not set (run through make)}"
: "${KUBE_CONTEXT:?KUBE_CONTEXT is not set (run through make)}"
: "${CLUSTER_LOCK:?CLUSTER_LOCK is not set (run through make)}"
SCAN_NAMESPACES="${SCAN_NAMESPACES:-lh-storage lh-catalog lh-ops}"

"$CLUSTER_LOCK" held || die "must run under the cluster lock; use make secrets-log-scan."

for t in sops kubectl grep git; do
  command -v "$t" >/dev/null 2>&1 || die "$t not found (sops $SOPS_VERSION: put it on PATH or in .tools/bin)."
done
have="$(sops --version --disable-version-check 2>/dev/null | awk 'NR==1 {print $2}')"
[ "$have" = "$SOPS_VERSION" ] || die "sops $SOPS_VERSION is required, found: ${have:-unknown version}."

kc() { kubectl --context "$KUBE_CONTEXT" "$@"; }

# --- Values (in memory only) ------------------------------------------------
common_dir="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
  || die "not inside a git checkout."
ENV_FILE="${SECRETS_ENV_FILE:-$(dirname "$common_dir")/.env.dev.sops}"
KEY_FILE="${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}"
case "$ENV_FILE" in /*) ;; *) die "SECRETS_ENV_FILE must be an absolute path." ;; esac
case "$KEY_FILE" in /*) ;; *) die "SOPS_AGE_KEY_FILE must be an absolute path." ;; esac
[ -f "$ENV_FILE" ] || die "credentials file missing at $ENV_FILE; run make secrets first."
unset SOPS_AGE_KEY SOPS_AGE_KEY_CMD SOPS_AGE_SSH_PRIVATE_KEY_FILE
export SOPS_AGE_KEY_FILE="$KEY_FILE"

PLAIN="$(sops decrypt --input-type dotenv --output-type dotenv "$ENV_FILE" 2>/dev/null)" \
  || die "could not decrypt $ENV_FILE (sops output suppressed)."
if [ -n "${SCAN_EXTRA_VALUES_FILE:-}" ]; then
  case "$SCAN_EXTRA_VALUES_FILE" in /*) ;; *) die "SCAN_EXTRA_VALUES_FILE must be an absolute path." ;; esac
  [ -f "$SCAN_EXTRA_VALUES_FILE" ] || die "SCAN_EXTRA_VALUES_FILE not found: $SCAN_EXTRA_VALUES_FILE"
  # Dummy values only: refuse any key that doesn't start with PLANTED_.
  if grep -v -e '^$' -e '^#' -e '^PLANTED_[A-Za-z0-9_]*=' "$SCAN_EXTRA_VALUES_FILE" >/dev/null; then
    die "every key in SCAN_EXTRA_VALUES_FILE must start with PLANTED_ (dummy values only)."
  fi
  echo "==> secrets-log-scan: also searching planted dummy values from $SCAN_EXTRA_VALUES_FILE"
  PLAIN="$PLAIN
$(cat "$SCAN_EXTRA_VALUES_FILE")"
fi

KEYS=()
VALS=()
IFS_SAVE="$IFS"
IFS='
'
set -f
for line in $PLAIN; do
  case "$line" in ''|'#'*) continue ;; *=*) ;; *) continue ;; esac
  k="${line%%=*}"
  v="${line#*=}"
  case "$k" in ''|*[!A-Za-z0-9_]*) continue ;; esac
  if [ -z "$v" ]; then
    echo "secrets-log-scan: WARNING: key $k is empty, not searched" >&2
    continue
  fi
  KEYS+=("$k")
  VALS+=("$v")
done
set +f
IFS="$IFS_SAVE"
PLAIN=""
line=""
v=""
[ "${#KEYS[@]}" -gt 0 ] || die "no keys found in $ENV_FILE."
echo "==> secrets-log-scan: searching for ${#KEYS[@]} values (keys: ${KEYS[*]}) in: $SCAN_NAMESPACES"

# Prints the names of the keys whose value occurs in $1 (the logs).
matching_keys() {
  local i rc hits=""
  for i in "${!KEYS[@]}"; do
    rc=0
    # No -q: grep reads all input, so printf never gets SIGPIPE under pipefail.
    printf '%s' "$1" | grep -F -f <(printf '%s\n' "${VALS[$i]}") >/dev/null 2>&1 || rc=$?
    case "$rc" in
      0) hits="$hits ${KEYS[$i]}" ;;
      1) ;;
      *) die "grep failed while searching for ${KEYS[$i]}." ;;
    esac
  done
  printf '%s' "${hits# }"
}

# --- Logs -------------------------------------------------------------------
# One line per container: <name> <restartCount> <started|waiting>.
STATUS_TPL='{{range .status.initContainerStatuses}}{{.name}} {{.restartCount}} {{if .state.waiting}}waiting{{else}}started{{end}}{{"\n"}}{{end}}{{range .status.containerStatuses}}{{.name}} {{.restartCount}} {{if .state.waiting}}waiting{{else}}started{{end}}{{"\n"}}{{end}}'
NAMES_TPL='{{range .items}}{{.metadata.name}}{{"\n"}}{{end}}'

pods_total=0
streams_total=0
failed=0
for ns in $SCAN_NAMESPACES; do
  pods="$(kc get pods -n "$ns" -o go-template="$NAMES_TPL" 2>/dev/null)" \
    || die "cannot list pods in $ns."
  for pod in $pods; do
    statuses="$(kc get pod "$pod" -n "$ns" -o go-template="$STATUS_TPL" 2>/dev/null)" || {
      echo "SKIP $ns/$pod (pod gone before its logs were read)"
      continue
    }
    pods_total=$((pods_total + 1))
    logs=""
    streams=0
    unreadable=""
    IFS='
'
    for cline in $statuses; do
      IFS="$IFS_SAVE"
      # shellcheck disable=SC2086 # split "<name> <restarts> <state>"
      set -- $cline
      cname="${1:-}"; restarts="${2:-0}"; state="${3:-}"
      [ -n "$cname" ] || continue
      if [ "$state" = started ]; then
        if out="$(kc logs -n "$ns" "$pod" -c "$cname" 2>/dev/null)"; then
          logs="$logs$out
"
          streams=$((streams + 1))
        else
          unreadable="$unreadable $cname"
        fi
      fi
      if [ "$restarts" -gt 0 ]; then
        if out="$(kc logs -n "$ns" "$pod" -c "$cname" --previous 2>/dev/null)"; then
          logs="$logs$out
"
          streams=$((streams + 1))
        else
          unreadable="$unreadable $cname(previous)"
        fi
      fi
    done
    IFS="$IFS_SAVE"
    out=""
    streams_total=$((streams_total + streams))
    hits="$(matching_keys "$logs")"
    logs=""
    if [ -n "$hits" ]; then
      echo "FAIL $ns/$pod ($streams log streams): matching keys: $hits"
      failed=$((failed + 1))
    elif [ -n "$unreadable" ]; then
      echo "FAIL $ns/$pod ($streams log streams): unreadable logs:$unreadable"
      failed=$((failed + 1))
    else
      echo "PASS $ns/$pod ($streams log streams)"
    fi
  done

  # Completed Jobs: their pods were scanned above. A Job whose pods are gone
  # has no logs left to leak or scan; say so instead of passing it silently.
  jobs="$(kc get jobs -n "$ns" -o go-template="$NAMES_TPL" 2>/dev/null)" || die "cannot list Jobs in $ns."
  for job in $jobs; do
    n="$(kc get pods -n "$ns" -l "job-name=$job" -o go-template="$NAMES_TPL" 2>/dev/null | grep -c . || true)"
    if [ "${n:-0}" -eq 0 ]; then
      echo "NOTE $ns/job/$job: no pods left, no logs to scan"
    else
      echo "JOB  $ns/job/$job: $n pod(s), scanned above"
    fi
  done
done

if [ "$failed" -gt 0 ]; then
  echo "==> secrets-log-scan: FAIL, $failed of $pods_total pods ($streams_total log streams). Matching values are not printed." >&2
  exit 1
fi
echo "==> secrets-log-scan: PASS, $pods_total pods, $streams_total log streams, ${#KEYS[@]} keys, no matches"
