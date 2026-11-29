# infra/minikube

Owner: platform-engineer. Decisions: [ADR-0006](../../docs/adr/0006-namespace-minikube-sizing-and-smoke-job.md)
and [ADR-0005](../../docs/adr/0005-secrets-catalog-auth-and-storage-credentials.md).

## Pinned versions

The pins live in [`versions.mk`](versions.mk); `make cluster-up` enforces them.

| Item | Version | Source |
|---|---|---|
| minikube | v1.39.0 | local tool; `cluster-up` fails on any other version |
| Kubernetes | v1.36.4 | `minikube config defaults kubernetes-version` (minikube v1.39.0) |
| Calico | v3.32.2 | embedded in minikube v1.39.0 (`--cni=calico`); `cluster-up` checks the calico-node image tag |
| Container runtime | containerd (2.3.4 in the kicbase image) | minikube v1.39.0 default, set explicitly |

Profile `dev`: docker driver, 8 CPUs, 24 GiB memory, 80 GiB disk.

## Targets (`mk/cluster.mk`)

- `make cluster-up` creates or starts profile `dev`, checks the pins, waits for the
  node and Calico, and applies `namespaces.yaml` and `quotas.yaml`. If `dev` is
  already running, minikube is not touched and the manifests report `unchanged`.
- `make cluster-down` stops `dev`. It never deletes it.
- `make verify-etcd-encryption` writes a probe Secret with a random dummy marker,
  reads its raw etcd entry with `etcdctl` in the etcd pod, asserts the
  `k8s:enc:secretbox:v1:` prefix and the absence of the marker, and deletes the
  probe. It prints only PASS or FAIL and the prefix.
- `make validate-cluster-manifests` runs `kubeconform -strict` on the manifests,
  with the kubeconform and schema pins from `mk/helm.mk`.

## etcd encryption at rest

`etcd-encryption.sh ensure` generates `~/.config/lakehouse/etcd/encryption-config.yaml`
(mode 0600, `secretbox` first, `identity` as read fallback, random 32-byte key) only
if it is missing. It never rotates the key. Losing it makes existing Secrets
unreadable; recovery is a fresh cluster.

Delivery: while `minikube start` runs, the file is staged in minikube's file-sync
tree, and minikube copies it to `/var/lib/minikube/certs/encryption-config.yaml`
on the node. That is kubeadm's certificates directory, which the kube-apiserver
static pod already mounts. The apiserver gets
`--extra-config=apiserver.encryption-provider-config=/var/lib/minikube/certs/encryption-config.yaml`.
The staged copy is removed when `minikube start` returns, also on failure.

Host-side locations holding the key (for the Read deny rules, #15):

- `~/.config/lakehouse/etcd/encryption-config.yaml` (source of truth);
- `~/.minikube/files/var/lib/minikube/certs/encryption-config.yaml` (or under
  `$MINIKUBE_HOME`), only while `make cluster-up` runs `minikube start`.

On the node, the file is in the `dev` container's `/var` volume (inside the
Docker Desktop VM). No copy is ever written to the repo.

## Namespaces and quotas

`lh-storage`, `lh-catalog` and `lh-ops`, each with a `ResourceQuota` named
`lh-quota` (numbers from ADR-0006) and no `LimitRange`, so a pod without
requests and limits is rejected.

## Secrets (`make secrets`, `make secrets-verify`)

Decisions: [ADR-0005](../../docs/adr/0005-secrets-catalog-auth-and-storage-credentials.md).
The targets live in `mk/deploy.mk` and the logic in `scripts/secrets.sh`. Both
targets take the cluster lock, and `make deploy` runs `make secrets` first.

Pinned tools (`versions.mk`): sops 3.13.3 and age v1.3.2 (`age`, `age-keygen`),
found on `PATH` or in `.tools/bin`. `make secrets` fails with an `ERROR:` line
naming the tool, the version found and the version required.

- **Age key**: `~/.config/sops/age/keys.txt` (override: `SOPS_AGE_KEY_FILE`),
  mode 0600, generated only if missing. The recipient is derived from it, so no
  `.sops.yaml` exists in the repo.
- **Credentials file**: `.env.dev.sops` in the root of the main checkout (the
  parent of git's common dir), shared by every worktree (override:
  `SECRETS_ENV_FILE`, absolute path). It is a SOPS (age) encrypted dotenv file,
  gitignored by `.env.dev*`; `make secrets` refuses to run if it is not ignored.
  Keys: `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `LAKEKEEPER_PG_PASSWORD`,
  `LAKEKEEPER_PG_ENCRYPTION_KEY`. Missing keys get random values; existing
  values are never changed.
- Decryption is in memory only (shell variables and pipes; no heredocs, no
  temp file holds plaintext). Errors name keys, never values, and sops and
  kubectl output that could contain a value is suppressed.
- Apply is `kubectl apply --server-side --field-manager=make-secrets`, so no
  `last-applied-configuration` annotation copies the data. If an in-cluster
  value differs from the file, `make secrets` aborts without applying
  (values are never rotated, so that means the file or key was replaced).
  `SECRETS_ALLOW_OVERWRITE=1` overrides this, only for the recovery below.
- `make secrets-verify` prints, per Secret key, the sha256 of the in-cluster
  value and of the file value and whether they match. It also fails if a Secret
  labelled `app.kubernetes.io/managed-by=make-secrets` exists outside the
  table below (for example in `lh-ops`).

### Secret names, types and keys (for the consuming charts)

All are labelled `app.kubernetes.io/managed-by: make-secrets` and
`app.kubernetes.io/part-of: lakehouse`. Charts reference them by name through
`existingSecret` or `secretKeyRef`; they never create them.

| Namespace | Secret | Type | Keys | Consumer |
|---|---|---|---|---|
| `lh-storage` | `s3-credentials` | `Opaque` | `access-key-id`, `secret-access-key` | check pods, bucket tooling (#7) |
| `lh-storage` | `seaweedfs-s3-config` | `Opaque` | `seaweedfs_s3_config` (SeaweedFS identity JSON, identity `lakehouse-admin`) | SeaweedFS `s3.existingConfigSecret` (#7) |
| `lh-storage` | `pg-lakekeeper` | `kubernetes.io/basic-auth` | `username` (`lakekeeper`), `password`; label `cnpg.io/reload: "true"` | CNPG managed role `passwordSecret` (#9) |
| `lh-catalog` | `s3-credentials` | `Opaque` | `access-key-id`, `secret-access-key` | bootstrap Job: warehouse storage credential (#11) |
| `lh-catalog` | `pg-lakekeeper` | `kubernetes.io/basic-auth` | `username` (`lakekeeper`), `password`; label `cnpg.io/reload: "true"` | Lakekeeper DB connection and migration Job (#10) |
| `lh-catalog` | `lakekeeper-encryption-key` | `Opaque` | `encryption-key` | Lakekeeper Postgres encryption key (#10) |
| `lh-ops` | (none) | | | |

### Losing `.env.dev.sops` or the age key is destructive

There is no rotation and no second copy. Without both the file and the age key,
the values can't be recovered, and a new `make secrets` would generate new ones:

- Postgres keeps the old `lakekeeper` password, so Lakekeeper can't connect;
- Lakekeeper can't decrypt the warehouse storage credentials it stored in
  Postgres with the old encryption key;
- SeaweedFS and every client would disagree about the S3 key pair.

`make secrets` detects this (the in-cluster values differ) and stops without
applying anything. Recovery is a fresh cluster, which loses all lakehouse data:

1. Back up the age key now, outside the repo and off this machine's disk
   (for example in a password manager): `~/.config/sops/age/keys.txt`.
2. If the file or the key is gone, recreate the cluster: `minikube delete -p dev`
   (run it yourself; agents may not), then `make cluster-up deploy`. A fresh
   cluster has no Secrets, so `make secrets` applies the new values. On a
   cluster you keep, `SECRETS_ALLOW_OVERWRITE=1 make secrets` is safe only
   before any consumer has stored data.
