# charts/lakekeeper

Wrapper chart for the Iceberg REST catalog, [Lakekeeper](https://github.com/lakekeeper/lakekeeper)
(issue #10). Owner: platform-engineer. `make deploy` installs it as release
`lakekeeper` in namespace `lh-catalog`.

- Upstream chart: `lakekeeper/lakekeeper` 0.15.0 from
  <https://lakekeeper.github.io/lakekeeper-charts> (no OCI artifact exists, so
  `scripts/helm-repos.sh` registers the repository before
  `helm dependency build`; ADR-0003 amendment). `Chart.lock` is committed.
- Image: `quay.io/lakekeeper/catalog:v0.15.1@sha256:22dcb6044c106a962c242b70051bd226bd50c9134c763121d8713c37fe9a70ec`
  (ADR-0003), for the catalog, `check-db` and migration containers.
- Subcharts `postgresql` and `openfga` are disabled (ADR-0003, ADR-0004).
- Auth none, authorization `allowall` (ADR-0005). OIDC, OpenFGA and
  NetworkPolicies are out of scope (#17).

## Endpoint (for #11, #12, #17)

| What | Value |
|---|---|
| Service | `lakekeeper` in `lh-catalog`, type `ClusterIP` only (no Ingress, no NodePort) |
| Base URL | `http://lakekeeper.lh-catalog.svc.cluster.local:8181` |
| Port 8181 (`http`) | Iceberg REST catalog `/catalog`, management API `/management`, health `/health`. The only Service port. |

Health check from inside the cluster (a short-lived Pod in `lh-catalog`;
requests and limits are needed because of the namespace quota):

```sh
img=curlimages/curl:8.17.0@sha256:935d9100e9ba842cdb060de42472c7ca90cfe9a7c96e4dacb55e79e560b3ff40
kubectl --context dev -n lh-catalog run lakekeeper-health --rm -i --restart=Never \
  --image="$img" --overrides='{"spec":{"automountServiceAccountToken":false,
  "containers":[{"name":"lakekeeper-health","image":"'"$img"'",
  "command":["curl","-fsS","-w","\nHTTP %{http_code}\n",
  "http://lakekeeper.lh-catalog.svc.cluster.local:8181/health"],
  "resources":{"requests":{"cpu":"50m","memory":"32Mi"},
  "limits":{"cpu":"100m","memory":"64Mi"}}}]}}'
```

## Database and credentials (ADR-0004, ADR-0005)

- Postgres: `postgres-rw.lh-storage.svc.cluster.local:5432`, database
  `lakekeeper`, for reads and writes (one CNPG instance, so `postgres-ro` has
  no endpoints).
- User and password: Secret `pg-lakekeeper` in `lh-catalog` (keys `username`,
  `password`), by `secretKeyRef`.
- Encryption key for stored storage credentials: Secret
  `lakekeeper-encryption-key` in `lh-catalog` (key `encryption-key`), by
  `secretKeyRef`. The chart renders no key Secret of its own.
- All three come from `make secrets` (#6). The Deployment mounts no S3 keys;
  Lakekeeper gets the storage credential from the warehouse that #11 creates,
  and keeps it encrypted in Postgres.

## db migration (spike #3, finding C1)

`helmWait: true` renders the migration Job `lakekeeper-db-migration-<revision>`
as a normal resource instead of a `post-install,post-upgrade` hook. With the
hook, `helm --wait` deadlocks: the Deployment's `check-db` init container waits
for a migration that only runs after the wait.

## Upstream helm-test Pod (spike #3, finding C5)

The upstream chart hard-codes a helm-test Pod (`templates/tests/bootstrap.yaml`)
with `curlimages/curl:latest` and no resources. Values can't pin or disable it,
so `templates/_exclude-upstream-test.tpl` replaces that template with an empty
one. `helm template ci charts/lakekeeper` renders no test Pod, and every
rendered image is pinned by digest.

## Warehouse storage profile (for #11)

Issue #11 creates the warehouse through the management API
(`POST /management/v1/warehouse`). Its storage profile must use these settings
(ADR-0005 amendment, spike #3 finding C4):

```yaml
storage-profile:
  type: s3
  flavor: s3-compat
  bucket: <warehouse bucket>
  region: us-east-1
  endpoint: http://seaweedfs-s3.lh-storage.svc.cluster.local:8333
  path-style-access: true
  sts-enabled: false
  remote-signing-enabled: true
  # "path", not "path-style". Lakekeeper 0.15.1 accepts only path,
  # virtual_host or auto, even though its OpenAPI docs say path-style.
  remote-signing-url-style: "path"
storage-credential:
  type: s3
  credential-type: access-key
  # aws-access-key-id / aws-secret-access-key: from the lh-catalog Secret
  # s3-credentials (keys access-key-id, secret-access-key), never in git.
```

Clients (PyIceberg, later Trino) get write access through remote signing and
hold no S3 keys (ADR-0005). The bootstrap output of #11 must show
`"remote-signing-url-style": "path"`.

## Resources (lh-catalog quota: limits 2 CPU / 2Gi, requests 1 / 1Gi)

| Container | Requests | Limits |
|---|---|---|
| catalog (`lakekeeper`) | 100m / 256Mi | 500m / 512Mi |
| `check-db` init (catalog pod and migration Job) | 50m / 64Mi | 250m / 128Mi |
| migration Job | 100m / 128Mi | 500m / 512Mi |
