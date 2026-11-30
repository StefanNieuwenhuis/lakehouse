#!/usr/bin/env bash
# scripts/helm-repos.sh - owner: platform-engineer (ADR-0003 amendment, #7, #10).
#
# Registers every HTTP(S) Helm repository that a wrapper chart's Chart.yaml
# names as a dependency repository, so `helm dependency build` works with a
# clean Helm config (CI, a fresh host). OCI dependencies need no
# registration and are skipped.
#
# Usage
#   scripts/helm-repos.sh [chart-dir ...]     default: every charts/*/
#
# Each repository is added under the name of the dependency that uses it,
# with `helm repo add --force-update`, which also refreshes its index. Only
# the URLs from the committed Chart.yaml files are added. HELM overrides the
# helm binary (default: helm on PATH).
set -euo pipefail

helm="${HELM:-helm}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(dirname "$here")"

if [ "$#" -eq 0 ]; then
  set -- "$root"/charts/*/
fi

for chart in "$@"; do
  chart="${chart%/}"
  [ -f "$chart/Chart.yaml" ] || { echo "ERROR: $chart has no Chart.yaml" >&2; exit 1; }
  # Emit "<name> <repository>" per dependency. Chart.yaml lists each
  # dependency as "- name: ..." followed by its "repository: ..." key.
  awk '
    /^dependencies:/ { in_deps = 1; next }
    in_deps && /^[^[:space:]-]/ { in_deps = 0 }
    in_deps && /^[[:space:]]*-[[:space:]]*name:/ { sub(/.*name:[[:space:]]*/, ""); name = $0 }
    in_deps && /^[[:space:]]*name:/ { sub(/.*name:[[:space:]]*/, ""); name = $0 }
    in_deps && /^[[:space:]]*repository:/ { sub(/.*repository:[[:space:]]*/, ""); print name, $0 }
  ' "$chart/Chart.yaml" | tr -d '"'"'" |
  while read -r name repo; do
    case "$repo" in
      https://*|http://*)
        echo "==> helm repo add $name $repo (for $chart)"
        "$helm" repo add "$name" "$repo" --force-update >/dev/null
        ;;
      *) ;;
    esac
  done
done
