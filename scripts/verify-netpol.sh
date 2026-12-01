#!/usr/bin/env bash
# scripts/verify-netpol.sh - owner: platform-engineer (#17).
#
# Negative checks for the Phase 1 NetworkPolicies (charts/network-policies,
# matrix in docs/architecture.md). Run by `make verify-netpol` under the
# cluster lock.
#
# It starts three short-lived probe Pods (curl image, CPU/memory limits,
# activeDeadlineSeconds, no service account token):
#   lh-ops/netpol-probe      no allow selects it (a "non-operator pod")
#   lh-catalog/netpol-probe  no allow selects it
#   lh-ops/netpol-control    carries the smoke Job's pod label, so it gets
#                            the smoke Job's allows. Its expected successes
#                            prove the probe method does detect a connection,
#                            so a "blocked" result is not just a broken probe.
# and runs `curl` TCP connects from them. A check passes when the outcome is
# the expected one:
#   blocked    curl did not connect (time_connect 0) and failed with exit 28
#              (connect timeout: Calico drops the SYN of a denied flow);
#   reachable  curl connected (time_connect > 0), whatever came after.
# Any other result (for example a DNS failure, exit 6, or a refused
# connection, exit 7, which means the path is open) is an ERROR and fails
# the run, so a probe that cannot resolve names never counts as blocked.
# It also checks that the API server ipBlock/port in the deployed
# allow-*-to-apiserver policies still match EndpointSlice default/kubernetes
# (FAIL means: rerun `make deploy`).
# Each check prints PASS or FAIL; the script exits 1 on any FAIL or ERROR,
# in particular on any unexpected success. The probe Pods are deleted on exit.
#
# Environment
#   KUBECTL        kubectl binary (default: kubectl)
#   KUBE_CONTEXT   kube context (default: dev)
#   PROBE_IMAGE    image with /bin/sh, sleep and curl (default: the pinned
#                  curl image of charts/lakekeeper-bootstrap/values.yaml)
#   PROBE_TIMEOUT  curl connect timeout in seconds (default 3)
set -euo pipefail
shopt -s inherit_errexit 2>/dev/null || true

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
kubectl_bin="${KUBECTL:-kubectl}"
context="${KUBE_CONTEXT:-dev}"
timeout="${PROBE_TIMEOUT:-3}"
case "$timeout" in '' | *[!0-9]* | 0) echo "ERROR: PROBE_TIMEOUT must be a positive integer" >&2; exit 2 ;; esac

kc() { "$kubectl_bin" --context "$context" "$@"; }

image="${PROBE_IMAGE:-}"
if [ -z "$image" ]; then
  image="$(sed -n 's/^image: *"\(.*\)" *$/\1/p' "$root/charts/lakekeeper-bootstrap/values.yaml")"
fi
case "$image" in
  *:*@sha256:*) ;;
  *) echo "ERROR: probe image '$image' is not pinned by tag and digest" >&2; exit 2 ;;
esac

# <ns> <name> <app label>
PODS="lh-ops netpol-probe netpol-probe
lh-catalog netpol-probe netpol-probe
lh-ops netpol-control smoke-phase1"

cleanup() {
  while read -r ns name _; do
    kc -n "$ns" delete pod "$name" --ignore-not-found --wait=false >/dev/null 2>&1 || true
  done <<<"$PODS"
}
trap cleanup EXIT

probe_pod() {
  local ns="$1" name="$2" app="$3"
  kc -n "$ns" delete pod "$name" --ignore-not-found --wait=true >/dev/null
  kc apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $name
  namespace: $ns
  labels:
    app.kubernetes.io/name: $app
    app.kubernetes.io/component: netpol-check
    app.kubernetes.io/part-of: lakehouse
spec:
  restartPolicy: Never
  activeDeadlineSeconds: 300
  automountServiceAccountToken: false
  enableServiceLinks: false
  terminationGracePeriodSeconds: 0
  securityContext:
    runAsNonRoot: true
    runAsUser: 100
    runAsGroup: 101
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: probe
      image: "$image"
      imagePullPolicy: IfNotPresent
      command: ["sleep", "280"]
      resources:
        requests: {cpu: 10m, memory: 16Mi}
        limits: {cpu: 100m, memory: 32Mi}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
EOF
}

echo "==> verify-netpol: probe image $image"
while read -r ns name app; do
  echo "==> verify-netpol: starting $ns/$name (app.kubernetes.io/name=$app)"
  probe_pod "$ns" "$name" "$app"
done <<<"$PODS"
while read -r ns name _; do
  kc -n "$ns" wait --for=condition=Ready "pod/$name" --timeout=120s >/dev/null
done <<<"$PODS"

# Postgres instance pod IP, for the status port (no Service exposes 8000).
pg_ip="$(kc -n lh-storage get pod -l cnpg.io/cluster=postgres,cnpg.io/podRole=instance -o jsonpath='{.items[0].status.podIP}')"
[ -n "$pg_ip" ] || { echo "ERROR: no Postgres instance pod in lh-storage" >&2; exit 1; }

fails=0
# check <expect blocked|reachable> <ns> <pod> <host> <port> <description>
check() {
  local expect="$1" ns="$2" pod="$3" host="$4" port="$5" desc="$6" out rc tc got
  rc=0
  out="$(kc -n "$ns" exec "$pod" -- curl -s -o /dev/null --connect-timeout "$timeout" \
    --max-time $((timeout + 2)) -w '%{time_connect}' "http://$host:$port/" 2>/dev/null)" || rc=$?
  tc="${out:-0}"
  if [ "$tc" != "0" ] && [ "$tc" != "0.000000" ]; then
    got=reachable
  elif [ "$rc" -eq 28 ]; then
    got=blocked
  else
    got="error(curl exit $rc)"
  fi
  if [ "$got" = "$expect" ]; then
    echo "PASS  $desc: $ns/$pod -> $host:$port $got"
  else
    echo "FAIL  $desc: $ns/$pod -> $host:$port expected $expect, got $got"
    fails=$((fails + 1))
  fi
}

S=lh-storage.svc.cluster.local
C=lh-catalog.svc.cluster.local
O=lh-ops.svc.cluster.local

# The API server allows pin the IP:port of EndpointSlice default/kubernetes
# at install time (Helm lookup in charts/network-policies). Compare the live
# slice with what the deployed allow-*-to-apiserver policies carry, so a
# changed node IP or port is reported instead of silently cutting off the
# CNPG operator and instances. Read-only kubectl, no Secrets.
echo "==> verify-netpol: API server endpoint vs deployed allow-*-to-apiserver policies"
# A failed read leaves live_ips/live_port empty, which is reported as a FAIL
# below (not a silent exit under set -e).
live_ips="$(kc -n default get endpointslice kubernetes -o jsonpath='{.endpoints[*].addresses[*]}' \
  | tr ' ' '\n' | sort -u | tr '\n' ' ')" || live_ips=""
live_port="$(kc -n default get endpointslice kubernetes -o jsonpath='{.ports[?(@.name=="https")].port}')" || live_port=""
live="${live_ips}port ${live_port}"
for np in lh-ops/allow-cnpg-operator-to-apiserver lh-storage/allow-cnpg-instances-to-apiserver; do
  np_ips="$(kc -n "${np%%/*}" get networkpolicy "${np#*/}" -o jsonpath='{.spec.egress[*].to[*].ipBlock.cidr}' 2>/dev/null \
    | tr ' ' '\n' | sed 's#/32$##' | sort -u | tr '\n' ' ')" || np_ips=""
  np_port="$(kc -n "${np%%/*}" get networkpolicy "${np#*/}" -o jsonpath='{.spec.egress[*].ports[*].port}' 2>/dev/null \
    | tr ' ' '\n' | sort -u | tr '\n' ' ' | sed 's/ $//')" || np_port=""
  pol="${np_ips}port ${np_port}"
  if [ -z "$live_ips" ] || [ -z "$live_port" ]; then
    echo "FAIL  API server allow not checked: $np; could not read the IPs and https port of EndpointSlice default/kubernetes"
    fails=$((fails + 1))
  elif [ "$pol" = "$live" ]; then
    echo "PASS  API server allow matches the live endpoint: $np -> ${live_ips}port $live_port"
  else
    echo "FAIL  API server allow is stale: $np has '${pol}', EndpointSlice default/kubernetes has '${live}'; rerun \`make deploy\` to re-render the policies"
    fails=$((fails + 1))
  fi
done

echo "==> verify-netpol: controls (smoke-labelled pod in lh-ops, expected reachable)"
check reachable lh-ops netpol-control "lakekeeper.$C" 8181 "control: smoke Job -> Lakekeeper REST"
check reachable lh-ops netpol-control "seaweedfs-s3.$S" 8333 "control: smoke Job -> SeaweedFS S3"
echo "==> verify-netpol: negative checks (expected blocked)"
check blocked lh-ops netpol-control "postgres-rw.$S" 5432 "smoke Job can't reach Postgres"
check blocked lh-ops netpol-control "seaweedfs-filer.$S" 8888 "smoke Job can't reach SeaweedFS filer"
check blocked lh-ops netpol-probe "postgres-rw.$S" 5432 "non-operator pod in lh-ops can't reach Postgres"
check blocked lh-ops netpol-probe "$pg_ip" 8000 "non-operator pod in lh-ops can't reach the CNPG status port"
check blocked lh-ops netpol-probe "seaweedfs-master.$S" 9333 "lh-ops pod can't reach SeaweedFS master"
check blocked lh-ops netpol-probe "seaweedfs-filer.$S" 8888 "lh-ops pod can't reach SeaweedFS filer"
check blocked lh-ops netpol-probe "seaweedfs-volume.$S" 8080 "lh-ops pod can't reach SeaweedFS volume"
check blocked lh-ops netpol-probe "seaweedfs-s3.$S" 8333 "non-smoke pod in lh-ops can't reach SeaweedFS S3"
check blocked lh-ops netpol-probe "lakekeeper.$C" 8181 "non-smoke pod in lh-ops can't reach Lakekeeper"
check blocked lh-catalog netpol-probe "cnpg-webhook-service.$O" 443 "lh-catalog pod can't reach lh-ops (CNPG webhook)"
check blocked lh-catalog netpol-probe "postgres-rw.$S" 5432 "non-Lakekeeper pod in lh-catalog can't reach Postgres"
check blocked lh-catalog netpol-probe "seaweedfs-master.$S" 9333 "lh-catalog pod can't reach SeaweedFS master"
check blocked lh-catalog netpol-probe "seaweedfs-s3.$S" 8333 "non-Lakekeeper pod in lh-catalog can't reach SeaweedFS S3"
check blocked lh-catalog netpol-probe "lakekeeper.$C" 8181 "non-bootstrap pod in lh-catalog can't reach Lakekeeper"

if [ "$fails" -ne 0 ]; then
  echo "verify-netpol: FAIL, $fails check(s) with an unexpected result" >&2
  exit 1
fi
echo "verify-netpol: PASS, every check had the expected result"
