#!/usr/bin/env bash
# scripts/wait-volumes.sh - owner: platform-engineer (#59).
#
# Waits until the volumes of a release that was just uninstalled are really
# gone from one lh-<ns> namespace, so the next `make deploy` can't race the
# minikube hostPath provisioner.
#
# Why: the provisioner (k8s.io/minikube-hostpath) provisions a PVC at
# /tmp/hostpath-provisioner/<namespace>/<pvc-name> and deletes a PV with
# os.RemoveAll on that path. A new PVC with the same name (CNPG: postgres-1)
# gets the same path. If the old PV is deleted after the new one is
# provisioned, the new directory is removed, the container runtime recreates
# it as 0755 root on mount, and CNPG initdb fails with "could not create
# directory ... Permission denied". The provisioner removes the directory
# before it deletes the PV object, so once the PV is gone the path is free.
#
# Usage
#   scripts/wait-volumes.sh <ns> [<pvc-label-selector>]
#
# <ns> is the suffix of lh-<ns> ([a-z]+). The wait ends when, in lh-<ns>:
#   - no PVC matches <pvc-label-selector> (when given; covers the delay
#     before the garbage collector deletes PVCs owned by a removed resource),
#   - no PVC is terminating, and
#   - no PV whose claim is in lh-<ns> is Released, Failed, being deleted, or
#     bound to a claim UID that no longer exists.
# PVs are read cluster-wide, but only those claimed from lh-<ns> are judged.
#
# Environment
#   KUBECTL               kubectl binary (default: kubectl on PATH)
#   VOLUME_WAIT_TIMEOUT   seconds before giving up (default 300)
#   VOLUME_WAIT_POLL      seconds between checks (default 2)
#
# Exits 1 on timeout and names every PVC or PV still present.
set -euo pipefail
# inherit_errexit needs bash 4.4+; macOS /bin/bash is 3.2 (#77). Enable it
# where it exists, but do not rely on it: pending() and the main loop check
# every command substitution's status explicitly.
shopt -s inherit_errexit 2>/dev/null || true

kubectl="${KUBECTL:-kubectl}"
timeout="${VOLUME_WAIT_TIMEOUT:-300}"
poll="${VOLUME_WAIT_POLL:-2}"

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || { echo "usage: $0 <ns> [<pvc-label-selector>]" >&2; exit 2; }
ns="$1"
selector="${2:-}"
case "$ns" in ''|*[![:lower:]]*) echo "ERROR: wait-volumes: bad namespace '$ns' (want [a-z]+)" >&2; exit 2 ;; esac
case "$timeout" in ''|*[!0-9]*) echo "ERROR: wait-volumes: VOLUME_WAIT_TIMEOUT must be whole seconds" >&2; exit 2 ;; esac
case "$poll" in ''|*[!0-9]*) echo "ERROR: wait-volumes: VOLUME_WAIT_POLL must be whole seconds" >&2; exit 2 ;; esac
namespace="lh-$ns"
deadline=$((SECONDS + timeout))

get_volumes() {
  local remaining=$((deadline - SECONDS))
  if (( remaining <= 0 )); then
    echo "ERROR: wait-volumes: could not check volumes in $namespace within ${timeout}s" >&2
    return 1
  fi
  "$kubectl" --request-timeout="${remaining}s" "$@"
}

# Print one line per PVC or PV that still blocks, as "pvc/<name> <reason>"
# or "pv/<name> <reason>". Empty output means done.
pending() {
  local pvcs pvs
  if [ -n "$selector" ]; then
    get_volumes -n "$namespace" get pvc -l "$selector" \
      -o jsonpath='{range .items[*]}{"pvc/"}{.metadata.name}{" matches '"$selector"'\n"}{end}' || return 1
  fi
  # <name> <uid> <deletionTimestamp>
  pvcs="$(get_volumes -n "$namespace" get pvc \
    -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.metadata.uid}{" "}{.metadata.deletionTimestamp}{"\n"}{end}')" || return 1
  # <name> <phase> <claim-name> <claim-uid> <deletionTimestamp>
  pvs="$(get_volumes get pv \
    -o jsonpath='{range .items[?(@.spec.claimRef.namespace=="'"$namespace"'")]}{.metadata.name}{" "}{.status.phase}{" "}{.spec.claimRef.name}{" "}{.spec.claimRef.uid}{" "}{.metadata.deletionTimestamp}{"\n"}{end}')" || return 1
  printf '%s\n' "$pvcs" | awk 'NF >= 3 { print "pvc/" $1 " terminating" }' || return 1
  printf '%s\n' "$pvs" | PVCS="$pvcs" awk '
    BEGIN { n = split(ENVIRON["PVCS"], lines, "\n"); for (i = 1; i <= n; i++) { split(lines[i], f, " "); if (f[2] != "") live[f[2]] = 1 } }
    NF == 0 { next }
    $2 == "Released" || $2 == "Failed" { print "pv/" $1 " " $2 " (claim " $3 ")"; next }
    NF >= 5 { print "pv/" $1 " being deleted (claim " $3 ")"; next }
    $4 != "" && !($4 in live) { print "pv/" $1 " " $2 ", claim " $3 " is gone" }
  '
}

timeout_error() {
  echo "ERROR: wait-volumes: volumes in $namespace still present after ${timeout}s:" >&2
  printf '%s\n' "$left" | sed 's/^/  /' >&2
  exit 1
}

while :; do
  # pending runs in a `||` context, where errexit is off; it returns 1 on any
  # failed kubectl call, so check its status here.
  left="$(pending)" || exit 1
  [ -n "$left" ] || { echo "==> wait-volumes: no released volumes left in $namespace"; exit 0; }
  remaining=$((deadline - SECONDS))
  if (( remaining <= 0 )); then timeout_error; fi
  if (( poll < remaining )); then sleep "$poll"; else sleep "$remaining"; fi
  if (( SECONDS >= deadline )); then timeout_error; fi
done
