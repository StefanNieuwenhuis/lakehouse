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
   it is listed. If it is listed, pushes the current S3 key pair to it as its
   storage credential and logs `storage credential: synced` (#66, ADR-0005
   amendment "Manual S3 key rotation"):
   `POST /management/v1/warehouse/{warehouse-id}/storage-credential` with
   body `{"new-storage-credential": {"type": "s3", "credential-type":
   "access-key", "aws-access-key-id": ..., "aws-secret-access-key": ...}}`
   (operation `update_storage_credential`, Lakekeeper 0.15.1). It then checks
   the listed warehouse's storage and delete profile. A mismatch, also on a
   warehouse that already existed, fails the Job.

All request bodies are built with `jq -n` and all responses are parsed with
jq; no `sed`, `grep` or `awk` runs on JSON.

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

- Images (ADR-0003), each pinned by tag and index digest; the linux/arm64
  digests were checked with `docker buildx imagetools inspect` (#66):

  | Image | Index digest | linux/arm64 digest |
  |---|---|---|
  | `curlimages/curl:8.17.0` | `sha256:935d9100e9ba842cdb060de42472c7ca90cfe9a7c96e4dacb55e79e560b3ff40` | `sha256:1501f7cbeae5e1669b57df757eae2ffa1530e143d957c46e2a60e37da93c7bf7` |
  | `ghcr.io/jqlang/jq:1.8.2` | `sha256:b9c68867e5766576263a222e91db3de422d802069c7af70440e667a95344e486` | `sha256:c2251d5642c7b55fbf8cc367f8741235c4b486928b76f4e94e257199d069a345` |

  curl does both the S3 calls and the management API calls.
- jq: the official jq image is `FROM scratch` with only `/jq`, so it has no
  shell or `cp`. Two initContainers copy it into the emptyDir `tools`:
  `stage-cp` (curl image) copies its busybox and musl loader there, then `jq`
  (jq image) runs that busybox through the loader to copy `/jq` there. The
  bootstrap container runs `/tools/jq` from a read-only mount. Nothing is
  downloaded at runtime.
- The Job is named `lakekeeper-bootstrap-<revision>`. Every
  `helm upgrade --install` creates a new one, and Helm deletes the Job of the
  previous revision. `make bootstrap` waits for it, always prints its logs and
  fails if the Job fails. `backoffLimit: 0`, `activeDeadlineSeconds: 300`.
- Resources: bootstrap container requests 50m / 32Mi, limits 100m / 64Mi;
  each initContainer requests 10m / 16Mi, limits 50m / 32Mi. Summed limits
  200m / 128Mi (issues #11 and #66 allow at most 250m / 256Mi).
- The S3 key pair comes only from Secret `s3-credentials` in `lh-catalog`
  (keys `access-key-id`, `secret-access-key`), by `secretKeyRef`. The script
  never puts the keys in argv and never prints them: jq reads them from its
  environment (`env.AWS_ACCESS_KEY_ID`), curl reads them from a config on
  stdin (`-K -`, with `\` and `"` escaped) and request bodies from stdin
  (`--data-binary @-`), xtrace stays off, and every printed response body is
  passed through a literal-string redaction of both keys. A key with CR, LF
  or another control character fails the Job before any request, with an
  error that names the variable, never the value. Lakekeeper never returns
  the storage credential.
- Non-root (uid 100), read-only root filesystem, no service account token,
  all capabilities dropped.
