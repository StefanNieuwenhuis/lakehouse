# network-policies

In-repo chart for the Phase 1 NetworkPolicies (issue #17, ADR-0006, matrix in
`docs/architecture.md`). Owner: platform-engineer.

- Core `networking.k8s.io/v1` NetworkPolicy only, no Calico CRDs.
- `lh-storage`, `lh-catalog` and `lh-ops` each get `default-deny` (all pods,
  Ingress and Egress) plus `allow-dns-egress` to CoreDNS in `kube-system`.
- Every other policy allows one flow of the matrix and starts with a
  `# Flow:` comment naming it. A cross-namespace flow has two policies: an
  egress half in the client namespace and an ingress half in the server
  namespace.
- Installed by `make deploy` as release `network-policies` in `lh-ops`, last
  in `DEPLOY_RELEASES`, so `make bootstrap` and `make smoke-phase1` run with
  the policies on. `make verify-netpol` runs the negative checks
  (`scripts/verify-netpol.sh`).

## Port sources

| Port | Flow | Source |
|---|---|---|
| UDP/TCP 53 | DNS to kube-system | Service `kube-system/kube-dns` ports `dns`/`dns-tcp` on the live cluster; CoreDNS pods labelled `k8s-app=kube-dns` |
| TCP 8181 | smoke Job and bootstrap Job → Lakekeeper | lakekeeper chart 0.15.0 `values.yaml` `catalog.service.externalPort: 8181`, `templates/catalog/catalog-deployment.yaml` container port `http` 8181; live Service `lh-catalog/lakekeeper` |
| TCP 8333 | smoke Job, Lakekeeper, bootstrap Job → SeaweedFS S3 | seaweedfs chart 4.55.0 `values.yaml` `s3.port: 8333`; live Service `lh-storage/seaweedfs-s3` |
| TCP 9333 / 19333 | SeaweedFS internal (master HTTP / gRPC) | seaweedfs chart 4.55.0 `values.yaml` `master.port`, `master.grpcPort` |
| TCP 8080 / 18080 | SeaweedFS internal (volume HTTP / gRPC) | seaweedfs chart 4.55.0 `values.yaml` `volume.port`, `volume.grpcPort` |
| TCP 8888 / 18888 | SeaweedFS internal (filer HTTP / gRPC) | seaweedfs chart 4.55.0 `values.yaml` `filer.port`, `filer.grpcPort` |
| TCP 5432 | Lakekeeper, migration Job, CNPG operator → Postgres | CNPG `pkg/management/url` `PostgresPort = 5432`; container port `postgresql` on the live instance pod; Service `lh-storage/postgres-rw` |
| TCP 8000 | CNPG operator → instance status | CNPG `pkg/management/url` `StatusPort = 8000`; container port `status` and readiness probe `/readyz` on 8000 on the live instance pod (CNPG 1.30.2) |
| TCP 9443 | API server → CNPG operator webhook | cloudnative-pg chart 0.29.2 `values.yaml` `webhook.port: 9443`, passed as `--webhook-port`; Service `cnpg-webhook-service` 443 → `webhook-server` |
| TCP 8443 | operator and CNPG instances → API server | minikube `constants.APIServerPort = 8443`; EndpointSlice `default/kubernetes` on the live cluster: `192.168.76.2:8443` |

The API server allow names the endpoint IP (Calico matches after kube-proxy's
DNAT of `kubernetes.default.svc:443`). The chart reads EndpointSlice
`default/kubernetes` at install time (Helm `lookup`). Under `helm template`
there is no cluster, so it renders the fallback `192.168.49.2:8443`, which is
an ASSUMPTION (minikube's first docker-network node IP) and is marked as such
in `values.yaml`. The IP is fixed at install time, so `make verify-netpol`
compares the deployed `allow-*-to-apiserver` policies with the live
EndpointSlice and prints a FAIL telling you to rerun `make deploy` when they
drift.

The API server → webhook allow uses `ipBlock` with the node IP. ASSUMPTION
(documented in `templates/ops.yaml`): with the docker driver the API server
runs in the host network of the single node, so its webhook calls reach the
operator pod from the node IP.
