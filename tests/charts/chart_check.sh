#!/usr/bin/env bash
# chart_check.sh - render Helm charts and validate the output.
# Owner: test-engineer. Called by mk/helm.mk; pins come from there (ADR-0003).
#
# Usage: chart_check.sh <template|policy> [chart-dir ...]
#
#   template  for every chart and each of its values*.yaml files:
#             scripts/helm-repos.sh, helm dependency build, helm lint --strict,
#             helm template, then kubeconform -strict -summary on the rendered
#             output. Kubernetes schemas and CRD schemas (datreeio
#             CRDs-catalog) both come from commit-pinned URLs; a resource
#             without a schema is an error. CustomResourceDefinition
#             documents are the one exception: they
#             are validated in a separate pass against the non-strict schema
#             (see crd_kind_schema below, #8).
#   policy    for every chart and each of its values*.yaml files:
#             scripts/helm-repos.sh, helm dependency build, helm template, then
#             kube-linter with $KUBE_LINTER_CONFIG (the requests/limits and
#             container image digest policies) and an image-volume digest
#             check on the output.
#
# A chart without values*.yaml files is rendered once with its defaults.
# With no chart dirs the script passes and says so. Exits non-zero if any
# chart fails; every chart is still checked so the output lists all failures.
set -euo pipefail

mode="${1:?usage: chart_check.sh <template|policy> [chart-dir ...]}"
shift
case "$mode" in
  template | policy) ;;
  *) echo "ERROR: unknown mode '$mode' (expected template or policy)" >&2; exit 2 ;;
esac

if [ "$#" -eq 0 ]; then
  echo "==> $mode: no charts found, nothing to check"
  exit 0
fi

here="$(cd "$(dirname "$0")" && pwd)"
helm="$("$here/ensure_tool.sh" helm)"
# Registers a chart's HTTP(S) dependency repos (#10); called before every
# helm dependency build below (#53).
helm_repos="$here/../../scripts/helm-repos.sh"
: "${KUBERNETES_VERSION:?}"
if [ "$mode" = template ]; then
  kubeconform="$("$here/ensure_tool.sh" kubeconform)"
  : "${K8S_SCHEMAS_SHA:?}" "${CRDS_CATALOG_SHA:?}" "${KUBECONFORM_CACHE:?}"
  mkdir -p "$KUBECONFORM_CACHE"
  # Same layout as kubeconform's built-in default, but pinned to a commit
  # instead of the moving master branch.
  k8s_schemas="https://raw.githubusercontent.com/yannh/kubernetes-json-schema/${K8S_SCHEMAS_SHA}/{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json"
  crd_schemas="https://raw.githubusercontent.com/datreeio/CRDs-catalog/${CRDS_CATALOG_SHA}/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
  # Non-strict fallback for kind CustomResourceDefinition ONLY (#8,
  # https://github.com/StefanNieuwenhuis/lakehouse/issues/8). yannh/kubernetes-json-schema
  # ships no customresourcedefinition-apiextensions-v1.json in its -standalone
  # or -standalone-strict folders (upstream issues yannh/kubernetes-json-schema
  # #39 and #26); only the non-standalone folder at the same pinned commit has
  # it. A third -schema-location would apply to every kind, so instead the
  # rendered output is split: CRD documents go to their own kubeconform pass,
  # whose only schema location is this one literal file (no {{.ResourceKind}}),
  # and every other document keeps the strict locations above. Both passes fail
  # closed: a CRD that lands in the strict pass has no schema and fails, and a
  # non-CRD document that lands in the CRD pass is checked against the CRD
  # schema and fails.
  crd_kind_schema="https://raw.githubusercontent.com/yannh/kubernetes-json-schema/${K8S_SCHEMAS_SHA}/{{.NormalizedKubernetesVersion}}/customresourcedefinition-apiextensions-v1.json"
else
  kube_linter="$("$here/ensure_tool.sh" kube-linter)"
  : "${KUBE_LINTER_CONFIG:?KUBE_LINTER_CONFIG is not set (run through make)}"
fi

out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT

failed=()

# check_one <chart-dir> <values-file or empty>; returns non-zero on failure.
check_one() {
  local chart="$1" values="$2" label rendered
  local -a vargs=()
  if [ -n "$values" ]; then
    vargs=(-f "$values")
    label="$chart with $(basename "$values")"
  else
    label="$chart with chart defaults"
  fi
  rendered="$out/$(echo "$label" | tr -c 'A-Za-z0-9._-' '_').yaml"

  if [ "$mode" = template ]; then
    echo "--> helm lint --strict: $label"
    "$helm" lint --strict --kube-version "$KUBERNETES_VERSION" "$chart" ${vargs[@]+"${vargs[@]}"} || return 1
  fi
  echo "--> helm template: $label"
  "$helm" template ci "$chart" --kube-version "$KUBERNETES_VERSION" ${vargs[@]+"${vargs[@]}"} >"$rendered" || return 1

  if [ "$mode" = template ]; then
    # Split the rendered stream: documents whose top-level kind is
    # CustomResourceDefinition go to $crds, everything else to $others.
    local crds="${rendered%.yaml}.crds.yaml" others="${rendered%.yaml}.others.yaml" rc=0
    awk -v crds="$crds" -v others="$others" '
      function flush() {
        if (doc != "") {
          if (is_crd) { printf "---\n%s", doc >> crds } else { printf "---\n%s", doc >> others }
        }
        doc = ""; is_crd = 0
      }
      BEGIN { printf "" > crds; printf "" > others }
      /^---/ { flush(); next }
      { doc = doc $0 "\n" }
      /^kind:[[:space:]]*"?CustomResourceDefinition"?[[:space:]]*$/ { is_crd = 1 }
      END { flush() }
    ' "$rendered" || return 1

    echo "--> kubeconform -strict (Kubernetes $KUBERNETES_VERSION): $label"
    "$kubeconform" -strict -summary \
      -kubernetes-version "$KUBERNETES_VERSION" \
      -schema-location "$k8s_schemas" \
      -schema-location "$crd_schemas" \
      -cache "$KUBECONFORM_CACHE" \
      "$others" || rc=1
    if [ -s "$crds" ]; then
      echo "--> kubeconform -strict, CustomResourceDefinition only, non-strict schema fallback (#8): $label"
      "$kubeconform" -strict -summary \
        -kubernetes-version "$KUBERNETES_VERSION" \
        -schema-location "$crd_kind_schema" \
        -cache "$KUBECONFORM_CACHE" \
        "$crds" || rc=1
    fi
    # Both passes always run, so the output reports every invalid document.
    return "$rc"
  else
    echo "--> kube-linter requests/limits and container image digest policy: $label"
    "$kube_linter" lint --config "$KUBE_LINTER_CONFIG" "$rendered" || return 1
    echo "--> image volume digest policy: $label"
    if ! uv run --locked python - "$rendered" <<'PY'
import re
import sys
from pathlib import Path

import yaml

image_reference = re.compile(r".*:[^/@:]+@sha256:[a-f0-9]{64}")
invalid = 0

for resource in yaml.safe_load_all(Path(sys.argv[1]).read_text(encoding="utf-8")):
    if not isinstance(resource, dict):
        continue

    kind = resource.get("kind")
    spec = resource.get("spec")
    if not isinstance(spec, dict):
        continue
    if kind == "CronJob":
        pod_spec = spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})
    elif kind == "Pod":
        pod_spec = spec
    elif kind in {"Deployment", "DaemonSet", "StatefulSet", "ReplicaSet", "ReplicationController", "Job"}:
        pod_spec = spec.get("template", {}).get("spec", {})
    else:
        continue

    if not isinstance(pod_spec, dict):
        continue
    volumes = pod_spec.get("volumes", [])
    if not isinstance(volumes, list):
        continue
    for volume in volumes:
        if not isinstance(volume, dict):
            continue
        image = volume.get("image")
        if image is None:
            continue
        reference = image.get("reference") if isinstance(image, dict) else None
        if not isinstance(reference, str) or not image_reference.fullmatch(reference):
            name = resource.get("metadata", {}).get("name", "<unnamed>")
            volume_name = volume.get("name", "<unnamed>")
            print(
                f'ERROR: {kind} {name} volume "{volume_name}" has an invalid image volume '
                f'reference, "{reference}" (check: image-pinned-by-digest)',
                file=sys.stderr,
            )
            invalid += 1

if invalid:
    print(f"found {invalid} invalid image volume reference(s)", file=sys.stderr)
    sys.exit(1)
PY
    then
      return 1
    fi
  fi
}

for chart in "$@"; do
  chart="${chart%/}"
  echo "==> $mode: $chart"
  if [ ! -f "$chart/Chart.yaml" ]; then
    echo "ERROR: $chart has no Chart.yaml" >&2
    failed+=("$chart")
    continue
  fi
  # Register the chart's HTTP(S) dependency repos first, with the pinned helm,
  # so dependency build works with a clean Helm config, as in CI (#53,
  # ADR-0003 amendment). OCI and dependency-free charts register nothing.
  if ! HELM="$helm" "$helm_repos" "$chart"; then
    echo "ERROR: registering HTTP dependency repos failed for $chart" >&2
    failed+=("$chart")
    continue
  fi
  if ! "$helm" dependency build "$chart"; then
    echo "ERROR: helm dependency build failed for $chart" >&2
    failed+=("$chart")
    continue
  fi
  shopt -s nullglob
  values_files=("$chart"/values*.yaml)
  shopt -u nullglob
  [ "${#values_files[@]}" -gt 0 ] || values_files=("")
  for values in "${values_files[@]}"; do
    if ! check_one "$chart" "$values"; then
      echo "ERROR: $mode check failed: $chart ${values:+with $(basename "$values")}" >&2
      failed+=("$chart${values:+ ($(basename "$values"))}")
    fi
  done
done

if [ "${#failed[@]}" -gt 0 ]; then
  echo "==> $mode: FAILED for ${#failed[@]} chart/values combination(s):" >&2
  printf '    %s\n' "${failed[@]}" >&2
  exit 1
fi
echo "==> $mode: all $# chart(s) passed"
