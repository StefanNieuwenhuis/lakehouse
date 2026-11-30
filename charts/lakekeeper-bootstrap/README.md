# charts/lakekeeper-bootstrap

In-repo chart for the idempotent bootstrap Job (issue #11). Owner:
platform-engineer. `make bootstrap` installs it as release
`lakekeeper-bootstrap` in namespace `lh-catalog`; `make deploy` runs
`bootstrap` last, under the same cluster lock.

## What the Job does

Each step does its work only when needed, and otherwise logs
`already exists`:

1. Creates S3 bucket `lakehouse` on SeaweedFS (`HEAD`, then `PUT` on 404),
   path-style, signed with SigV4 by curl's `--aws-sigv4`.
2. Runs Lakekeeper's server bootstrap (`POST /management/v1/bootstrap`,
   accepting the terms of use) unless `GET /management/v1/info` reports
   `"bootstrapped":true`.
3. Creates warehouse `lakehouse` (`POST /management/v1/warehouse`) unless
   it is listed, then checks the listed warehouse's storage and delete profile.
   A mismatch, also on a warehouse that already existed, fails the Job.

The warehouse settings (ADR-0005 and its spike #3 amendment):

| Setting | Value |
|---|---|
| `storage-profile.endpoint` | `http://seaweedfs-s3.lh-storage.svc.cluster.local:8333` (full DNS name, resolvable from every `lh-` namespace) |
| `flavor`, `region` | `s3-compat`, `us-east-1` |
| `bucket`, `key-prefix` | `lakehouse`, `warehouse` |
| `path-style-access` | `true` |
| `sts-enabled` | `false` |
| `remote-signing-enabled`, `remote-signing-url-style` | `true`, `path` (not `path-style`, finding C4) |
| `delete-profile` | `hard`, so `purge_table` removes the files (#12) |
| `storage-credential` | `access-key`, from Secret `s3-credentials` in `lh-catalog` |

## Job and credentials

- Image: `curlimages/curl:8.17.0@sha256:935d9100e9ba842cdb060de42472c7ca90cfe9a7c96e4dacb55e79e560b3ff40`
  (ADR-0003). curl does both the S3 calls and the management API calls.
- The Job is named `lakekeeper-bootstrap-<revision>`. Every
  `helm upgrade --install` creates a new one, and Helm deletes the Job of the
  previous revision. `make bootstrap` waits for it, always prints its logs and
  fails if the Job fails. `backoffLimit: 0`, `activeDeadlineSeconds: 300`.
- Resources: requests 50m / 32Mi, limits 100m / 64Mi (issue #11 allows at
  most 250m / 256Mi).
- The S3 key pair comes only from Secret `s3-credentials` in `lh-catalog`
  (keys `access-key-id`, `secret-access-key`), by `secretKeyRef`. The script
  never puts the keys in argv and never prints them: curl reads them from a
  config on stdin, the warehouse body is sent on stdin, xtrace stays off, and
  every printed response body is passed through a literal-string redaction of
  both keys. Lakekeeper never returns the storage credential.
- Non-root (uid 100), read-only root filesystem, no service account token,
  all capabilities dropped.
