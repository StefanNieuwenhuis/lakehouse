#!/usr/bin/env bash
# test_fixture_charts.sh - prove the chart checks catch what they claim to (#2).
# Owner: test-engineer. Run by `make test-charts` (through `make test`), which
# sets FIXTURES_DIR, CHART_CHECK and the tool pins.
#
# Each case runs one chart_check.sh mode on one fixture chart and asserts the
# exit status and, for failures, the reason, so a fixture can't "fail" for an
# unrelated cause (a typo, a download error) and still count as caught.
# Exits non-zero if any case does not behave as expected.
set -uo pipefail

: "${FIXTURES_DIR:?FIXTURES_DIR is not set (run through make)}"
: "${CHART_CHECK:?CHART_CHECK is not set (run through make)}"

log="$(mktemp)"
trap 'rm -f "$log"' EXIT
passed=0
failed=0

# expect <case-name> <template|policy> <fixture> <pass|fail> [expected-output ...]
expect() {
  local name="$1" mode="$2" fixture="$3" want="$4" got rc needle ok=1
  shift 4
  "$CHART_CHECK" "$mode" "$FIXTURES_DIR/$fixture" >"$log" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ]; then got=pass; else got=fail; fi
  if [ "$got" != "$want" ]; then
    echo "FAIL $name: expected $mode on $fixture to $want, but it did $got (exit $rc)"
    ok=0
  fi
  for needle in "$@"; do
    if ! grep -qF -- "$needle" "$log"; then
      echo "FAIL $name: output of $mode on $fixture lacks: $needle"
      ok=0
    fi
  done
  if [ "$ok" -eq 1 ]; then
    echo "ok   $name"
    passed=$((passed + 1))
  else
    echo "---- output of $CHART_CHECK $mode $FIXTURES_DIR/$fixture:"
    sed 's/^/     /' "$log"
    failed=$((failed + 1))
  fi
}

echo "==> test-charts: fixture charts in $FIXTURES_DIR"

# AC: a valid fixture passes (every values file, built-in and CRD-backed kinds).
expect valid_fixture_passes_helm_template template valid pass \
  "with values.yaml" "with values-dev.yaml" "Valid: 4, Invalid: 0, Errors: 0, Skipped: 0"
expect valid_fixture_passes_lint_charts_policy policy valid pass \
  "No lint errors found!"

# AC: a schema error fails kubeconform.
expect schema_error_fails_helm_template template broken-schema fail \
  "Deployment ci-web is invalid" "at '/spec/replicas': got string"

# AC: missing limits fail the lint-charts policy. The fixture is schema-valid,
# so it is the policy, not kubeconform, that catches it.
# It also covers a Job container and a CronJob init container.
expect missing_limits_is_schema_valid template broken-missing-limits pass \
  "Valid: 3, Invalid: 0"
expect missing_limits_fails_lint_charts_policy policy broken-missing-limits fail \
  'ci-nolimits batch/v1, Kind=Job) container "run" has cpu limit 0' \
  'ci-nolimits batch/v1, Kind=Job) container "run" has memory limit 0' \
  'ci-nightly batch/v1, Kind=CronJob) container "prepare" has memory limit 0' \
  "found 3 lint errors"

# AC (#58): an image not pinned by sha256 digest fails the lint-charts policy,
# in containers, in initContainers and in a helm.sh/hook: test Pod. Each
# fixture is schema-valid and sets requests/limits, so only the image digest
# check fires ("found 1 lint errors").
expect image_tag_only_is_schema_valid template broken-image-tag-only pass \
  "Valid: 1, Invalid: 0"
expect image_tag_only_in_containers_fails_lint_charts_policy policy broken-image-tag-only fail \
  'container "web" is using an invalid container image, "busybox:1.37.0"' \
  "check: image-pinned-by-digest" \
  "found 1 lint errors"
# ADR-0003 asks for tag AND digest, so a digest-only image fails as well.
expect image_digest_only_without_tag_fails_lint_charts_policy policy broken-image-digest-only fail \
  'container "web" is using an invalid container image, "busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"' \
  "check: image-pinned-by-digest" \
  "found 1 lint errors"
expect image_latest_in_init_containers_fails_lint_charts_policy policy broken-image-latest-init fail \
  'container "wait" is using an invalid container image, "busybox:latest"' \
  "check: image-pinned-by-digest" \
  "found 1 lint errors"
expect image_unpinned_in_helm_test_pod_fails_lint_charts_policy policy broken-image-test-hook fail \
  'ci-test-connection /v1, Kind=Pod) The container "curl" is using an invalid container image, "curlimages/curl:latest"' \
  "check: image-pinned-by-digest" \
  "found 1 lint errors"
expect image_volume_tag_only_is_schema_valid template broken-image-volume-tag-only pass \
  "Valid: 1, Invalid: 0"
expect image_volume_tag_only_fails_lint_charts_policy policy broken-image-volume-tag-only fail \
  'Pod ci-image-volume volume "tool" has an invalid image volume reference, "busybox:1.37.0"' \
  "check: image-pinned-by-digest"

# AC: an unknown field on a CRD-backed resource fails kubeconform, using the
# schema from the pinned datreeio CRDs-catalog.
expect crd_unknown_field_fails_helm_template template broken-crd-unknown-field fail \
  "datreeio/CRDs-catalog/${CRDS_CATALOG_SHA:-}/postgresql.cnpg.io/cluster_v1.json" \
  "additional properties 'unknownField' not allowed"

# AC: every values*.yaml is checked, not only values.yaml.
expect dev_values_schema_error_fails_helm_template template broken-dev-values fail \
  "template check failed: $FIXTURES_DIR/broken-dev-values with values-dev.yaml" \
  "FAILED for 1 chart/values combination(s)" \
  "Deployment ci-web is invalid" "at '/spec/replicas': got string"

# AC: missing schemas are errors, never skipped, so a kind without a schema fails.
expect missing_schema_fails_helm_template template broken-missing-schema fail \
  "could not find schema for Widget"

# AC (#8): the non-strict schema fallback applies to CustomResourceDefinition
# only. The CRD passes through the fallback pass, while a core kind with an
# unknown field still fails strict validation in the strict pass.
expect crd_fallback_is_crd_only_non_crd_still_strict_helm_template template broken-crd-fallback-strict fail \
  "ConfigMap ci-cfg is invalid" \
  "additional properties 'unknownField' not allowed" \
  "Summary: 1 resource found in 1 file - Valid: 0, Invalid: 1, Errors: 0, Skipped: 0" \
  "CustomResourceDefinition only, non-strict schema fallback (#8)" \
  "/${K8S_SCHEMAS_SHA:-}/v${KUBERNETES_VERSION:-}-standalone-strict/configmap-v1.json" \
  "Summary: 1 resource found in 1 file - Valid: 1, Invalid: 0, Errors: 0, Skipped: 0"

# AC (#53): a chart with an HTTP(S) dependency repo passes helm-template with a
# clean Helm config, as in CI, because chart_check.sh registers the repo itself
# before helm dependency build. The fixture is copied to a temp dir, so the
# build leaves no Chart.lock or charts/*.tgz in the repo. HELM_CONFIG_HOME,
# HELM_CACHE_HOME and HELM_DATA_HOME point at empty temp dirs, so no repo in
# the host's Helm config can help, and none is added to it.
http_dependency_with_clean_helm_config() {
  local work rc=0
  work="$(mktemp -d)"
  mkdir -p "$work/config" "$work/cache" "$work/data" "$work/fixtures"
  cp -R "$FIXTURES_DIR/http-dependency" "$work/fixtures/"
  # Subshell: the Helm homes and FIXTURES_DIR change only for this case.
  (
    export HELM_CONFIG_HOME="$work/config" HELM_CACHE_HOME="$work/cache" \
      HELM_DATA_HOME="$work/data"
    FIXTURES_DIR="$work/fixtures"
    before="$failed"
    expect http_repo_dependency_passes_helm_template_with_clean_helm_config \
      template http-dependency pass \
      "==> helm repo add lakekeeper https://lakekeeper.github.io/lakekeeper-charts" \
      "Valid: 1, Invalid: 0, Errors: 0, Skipped: 0"
    [ "$failed" -eq "$before" ]
  ) || rc=1
  rm -rf "$work"
  if [ "$rc" -eq 0 ]; then passed=$((passed + 1)); else failed=$((failed + 1)); fi
}
http_dependency_with_clean_helm_config

echo "==> test-charts: $passed passed, $failed failed"
[ "$failed" -eq 0 ]
