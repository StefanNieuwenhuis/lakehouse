# 0003. Chart sourcing, image pinning and tool pinning

Date: 2026-11-28

## Status

Accepted. Amended 2026-11-29 (issue #7): wrapper-chart dependencies come from official OCI registries where available (see Amendment). Amended 2026-11-29 (issue #9): the floating `postgresql:17` reference is replaced by the pinned image used by `charts/postgres` (see Amendment). Amended 2026-11-30 (issue #10): the Lakekeeper chart comes from its HTTP repository, and the wrapper excludes the upstream helm-test Pod with a template override (see Amendment).

## Context

CLAUDE.md requires every chart and image version to be pinned (never `latest`) and everything to be reproducible from a clean cluster through `make`. In 2025 Bitnami moved its free images to a frozen `bitnamilegacy` repository, so Bitnami charts and images are no longer a sustainable default. The host is arm64, so every image must have a linux/arm64 variant. CI runs `lint` and `helm-template`. At the moment CI installs linters without pinned versions, and the `helm-template` job has its own inline script instead of calling a `make` target.

## Decision

### Charts

- Every component gets an **in-repo wrapper chart** in `charts/<component>/`:
  - `Chart.yaml` declares exactly one pinned upstream chart as a dependency (exact version, no ranges) from its official repository, preferably its official OCI registry (see Amendment);
  - `values.yaml` holds the shared defaults and `values-dev.yaml` the `dev` overrides;
  - `Chart.lock` is committed. Downloaded dependency archives (`charts/*/charts/*.tgz`) are gitignored and rebuilt with `helm dependency build`.
- No Bitnami charts or images, directly or as subcharts. Subcharts that pull Bitnami or Bitnami-derived images are disabled.
- Pinned upstream charts for Phase 1 (verified 2026-11-28 with `helm search repo`):

| Wrapper chart | Upstream chart | Chart version | App version | Repository |
|---|---|---|---|---|
| `charts/seaweedfs` | `seaweedfs/seaweedfs` | 4.55.0 | 4.55 | `oci://ghcr.io/seaweedfs` (amended 2026-11-29; was <https://seaweedfs.github.io/seaweedfs/helm>) |
| `charts/cnpg-operator` | `cnpg/cloudnative-pg` | 0.29.2 | 1.30.2 | `oci://ghcr.io/cloudnative-pg/charts` (amended 2026-11-29; was <https://cloudnative-pg.github.io/charts>) |
| `charts/postgres` | none (in-repo templates for a CNPG `Cluster`; the database comes from the `initdb` bootstrap, no `Database` resource; amended 2026-11-29, #9) | n/a | Postgres 17 (ADR-0004) | n/a |
| `charts/lakekeeper` | `lakekeeper/lakekeeper` | 0.15.0 | 0.15.1 | <https://lakekeeper.github.io/lakekeeper-charts> |

- In the Lakekeeper chart, the optional `postgresql` subchart (groundhog2k/postgres 1.6.9, default image `quay.io/lakekeeper/postgresql:15.4.0-debian-11-r45`, Bitnami-derived) is **disabled** in favour of CloudNativePG (ADR-0004). The optional `openfga` subchart (0.4.1) is **disabled**, since auth is `none` in Phase 1 (ADR-0005).

### Images

- Images are referenced by **tag and digest** (`repo:tag@sha256:<index digest>`) in the values files, so they stay multi-arch while being immutable. Floating tags such as `postgresql:17` are not allowed in values. Each one is replaced by an exact minor tag plus its digest.
- arm64 availability is checked with `docker buildx imagetools inspect IMAGE:TAG`, not with `docker manifest inspect`, which returns nothing for several registries. The index digest and the linux/arm64 digest are recorded below. When an image is bumped, this table gets an amendment.

Verified 2026-11-28, all multi-arch with linux/amd64 and linux/arm64:

| Image | Index digest | linux/arm64 digest |
|---|---|---|
| `quay.io/lakekeeper/catalog:v0.15.1` | `sha256:22dcb6044c106a962c242b70051bd226bd50c9134c763121d8713c37fe9a70ec` | `sha256:c76b758e0bd67d052c411f0d5194f1203beb24a8ce31466ca09f3be8ba58dee9` |
| `chrislusf/seaweedfs:4.55` | `sha256:7ca46aeae2f223b37e5d91593c17ab37738eec6df6ab69b48a0487f7643342b9` | `sha256:1d857dc0ff7f0829e5f0228c7dd8d6907b4d1e7b01b553eb5c05c17c9a9a7b49` |
| `ghcr.io/cloudnative-pg/cloudnative-pg:1.30.2` | `sha256:f96f6be3d81ec93819b443c665c575c609342fca840df90d4d87dae314a5b913` | `sha256:9be85561bd93beb1dfac8c1976562b4acb6585c9b58c0dfd5169fba8d6b85807` |
| `ghcr.io/cloudnative-pg/postgresql:17.11-standard-trixie` (pinned by `charts/postgres`; verified 2026-11-29, issue #9, see Amendment; replaces the floating `postgresql:17` reference) | `sha256:b310491521ece4ec0f5a44008ac607352e96bff20883833d0acd833d80d26c5b` | `sha256:140e1473bd6e2fd19ea392b11a136f1b70f0cffff5b97529fce0b7a6c0da1986` |
| `ghcr.io/cloudnative-pg/postgresql:18` (floating; reference only, not used) | `sha256:899d3ed526b659d77935dde0e6bf2d69dbbf17d3d8c6486ca8cfd04bd3c18533` | `sha256:63079eb3fcef08657344d06c477c20d6c8737e0e315caf5576948a6a6e96fa73` |

### Tools

- All lint and test tools are pinned in the repo and used **identically by CI and locally**:
  - Python tools (yamllint, ruff, sqlfluff, pytest and later pyiceberg) are pinned in a `uv` project with a committed `uv.lock`, on Python 3.12;
  - binary tools (Helm, kubeconform, kube-linter) are pinned as version variables in the Makefile. CI installs them from those variables, and local runs check the installed version against them. Helm is **v4.3.1**, in sync with the local version;
  - CRD schemas for kubeconform come from the datreeio CRDs-catalog, **pinned to a commit SHA**. `-ignore-missing-schemas` is not used.
- CI calls `make` targets only (`make lint`, `make test`, `make helm-template`). It doesn't run linters through inline scripts. Make targets are split into `mk/*.mk` files per owner (ADR-0006).
- GitHub Actions are pinned to full commit SHAs, with the version in a trailing comment.
- `make helm-template` renders every chart with each of its values files and validates the output with `kubeconform -strict`. `make lint` includes a requests/limits policy check (pinned kube-linter or a small script) on the rendered output. Both are proven by fixture charts under `tests/`: a valid one must pass and a broken one must fail.
- chart-testing (`ct`) is not used in Phase 1.

## Consequences

- Upgrading a chart or image is an explicit, reviewable change: bump the version, update `Chart.lock` and the digest, amend the table here.
- Wrapper charts add a layer, but CI validates exactly what `make deploy` installs, and the `dev` overrides stay in the repo.
- Pinning by digest means a re-pushed tag can't silently change what runs.
- Running `uv`, kubeconform and kube-linter locally becomes a prerequisite. `make lint` fails with a clear message if a tool is missing or has the wrong version.

## Alternatives considered

- **Bitnami charts and images.** Rejected: the free catalog is frozen (`bitnamilegacy`) and Bitnami Secure Images need a subscription.
- **Install upstream charts directly with `--set` flags.** Rejected: overrides would live in Makefile lines, and CI couldn't render what is deployed.
- **Vendored (copied) upstream charts.** Rejected: hard to upgrade and diff. A dependency plus a committed lock gives the same reproducibility.
- **Tags without digests.** Rejected: tags can be re-pushed. Digests are cheap to record.
- **`kubeconform -ignore-missing-schemas`.** Rejected: CNPG `Cluster` and `Database` resources would go unvalidated.
- **chart-testing (`ct lint`).** Deferred: `helm lint`, `helm template` and kubeconform cover Phase 1.

## Amendment (2026-11-29, issue #7): chart dependencies from OCI registries

Raised by the PR #43 reviewer (reviews 1-3): the table above listed HTTP repositories, but the wrapper charts pull their dependencies from OCI registries.

### OCI sourcing: context

With a clean Helm config, as in CI, an HTTP-repo dependency fails `helm dependency build` with `no repository definition ... Please add the missing repos via 'helm repo add'`. Every `make` target and CI job would need a `helm repo add` step. OCI dependencies need no repository registration. SeaweedFS and CloudNativePG both publish the same charts to ghcr.io as official OCI artifacts. For seaweedfs 4.55.0, the OCI package unpacks to exactly the same files as the HTTP tgz (`diff -r` is empty), and the HTTP tgz sha256 matches the one recorded in spike #3.

### OCI sourcing: decision

- Prefer the upstream's official OCI registry when it publishes one. Use an HTTP repository only when no OCI artifact exists. In that case, the `make` target that builds dependencies must run `helm repo add` itself.
- Charts sourced from OCI (manifest digests printed by `helm dependency build` / `make deploy` and `make lint` on 2026-11-29):

| Wrapper chart | Dependency | Repository | OCI artifact | OCI manifest digest | `Chart.lock` digest |
|---|---|---|---|---|---|
| `charts/seaweedfs` | `seaweedfs` 4.55.0 | `oci://ghcr.io/seaweedfs` | `ghcr.io/seaweedfs/seaweedfs:4.55.0` | `sha256:2e12715c9a13ab6f74b9629de3a682bb8ca1c7dc20604546f56e79c07ca3dbd0` | `sha256:7fe7fcf11365b4d6cd99fae22f0d3640ac254ebdcb9979697854b0904bfe1839` |
| `charts/cnpg-operator` | `cloudnative-pg` 0.29.2 | `oci://ghcr.io/cloudnative-pg/charts` | `ghcr.io/cloudnative-pg/charts/cloudnative-pg:0.29.2` | `sha256:3bfb3670ccb80c7f2e6bef3189c1599ad4b6d6f0a52fb745f986ac5b511d2fc0` | `sha256:c52050c47535003c38a4d5809562108d04b1c6ed077ed100d4d281a6c45f443a` |

- `charts/postgres` has no upstream dependency. The Lakekeeper source is chosen under this rule in its own issue (see the issue #10 amendment).
- Pinning:
  - `Chart.yaml` pins the exact chart version, with no ranges.
  - `Chart.lock` is committed. Its `digest:` is a hash of the resolved dependency list, not of the chart content.
  - The OCI manifest digests are recorded here for audit and manual re-verification only. Helm's dependency resolution does **not** enforce them: a re-pushed tag would not be detected by `helm dependency build`.
  - Images stay pinned by tag plus index digest in the values files, as before.

### OCI sourcing: consequences

- `make` targets and CI build dependencies without `helm repo add` for OCI-sourced charts.
- Chart content integrity rests on the version tag plus manual digest checks, not on Helm enforcement. A chart bump records the new OCI manifest digest in this amendment.

## Amendment (2026-11-29, issue #9): pinned Postgres image

Raised in PR #45. The image table above listed `ghcr.io/cloudnative-pg/postgresql:17` as a floating reference, to be replaced by an exact minor tag in the Postgres issue.

### Postgres image: decision

- The floating `ghcr.io/cloudnative-pg/postgresql:17` row is replaced by the pinned image used by `charts/postgres`, verified 2026-11-29:

| Image | Index digest | linux/arm64 digest |
|---|---|---|
| `ghcr.io/cloudnative-pg/postgresql:17.11-standard-trixie` | `sha256:b310491521ece4ec0f5a44008ac607352e96bff20883833d0acd833d80d26c5b` | `sha256:140e1473bd6e2fd19ea392b11a136f1b70f0cffff5b97529fce0b7a6c0da1986` |

- The `standard` flavour (Debian trixie) is the CNPG-recommended image for PostgreSQL 17.
- The same image runs the `helm test` check Pod (`psql`).
- `charts/postgres` templates a CNPG `Cluster` only. The database comes from the `initdb` bootstrap; there is no CNPG `Database` resource.

### Postgres image: consequences

- The `postgresql:17` floating reference is no longer recorded. The `postgresql:18` row stays as a reference only, not used.
- A Postgres minor bump changes the tag and both digests in the values file and amends this table.

## Amendment (2026-11-30, issue #10): Lakekeeper chart source and the upstream helm-test Pod

Raised in PR #55. The review noted that this ADR did not record how the Lakekeeper chart source was chosen. The wrapper chart also overrides an upstream template, which is an architectural choice that needs a record.

### Lakekeeper source: decision

Lakekeeper publishes no OCI artifact for its chart. Under the OCI sourcing rule above, `charts/lakekeeper` therefore depends on `lakekeeper/lakekeeper` 0.15.0 from the HTTP repository <https://lakekeeper.github.io/lakekeeper-charts>. `scripts/helm-repos.sh` registers that repository before `helm dependency build`, so `make` targets and CI work with a clean Helm config. `Chart.lock` is committed. If Lakekeeper later publishes an official OCI chart, a chart bump switches to it and drops the `helm repo add` step.

### Upstream helm-test Pod: context

- `lakekeeper/lakekeeper` 0.15.0 hard-codes a helm-test Pod in `templates/tests/bootstrap.yaml` (annotation `helm.sh/hook: test`, spike #3 finding C5).
- Its image is the literal `curlimages/curl:latest`, and it sets no resources.
- No value sets the image, and no condition disables the template. Values can't pin or remove it.
- The plain CI render, `helm template ci charts/lakekeeper`, must contain no unpinned image. Passing `--skip-tests` in one `make` target is not enough: every other render (CI, `make helm-template`, a manual `helm template`, `helm test`) would still contain the Pod.
- The upstream test only calls the bootstrap API. Issue #11 owns the bootstrap and its checks.

### Upstream helm-test Pod: decision

- The wrapper chart has `charts/lakekeeper/templates/_exclude-upstream-test.tpl`. It redefines the named template `lakekeeper/charts/lakekeeper/templates/tests/bootstrap.yaml` with a body that renders nothing:

```yaml
{{- define "lakekeeper/charts/lakekeeper/templates/tests/bootstrap.yaml" -}}
{{- "" -}}
{{- end -}}
```

- This relies on two Helm internals:
  - Helm parses all template files of a chart and its subcharts into one template set, each named by its path. It parses parent-chart files after subchart files, so the parent's definition wins.
  - Go's `text/template` keeps an earlier definition when a later `define` of the same name has an empty body. The body must therefore be non-empty (`{{- "" -}}`), not empty.
- Verified on Helm v4.3.1, the pinned version: `helm template ci charts/lakekeeper` renders no test Pod, and every rendered image is pinned by digest.
- The override is keyed to three names: the wrapper chart name (`lakekeeper`), the subchart directory (`charts/lakekeeper`) and the upstream file path (`templates/tests/bootstrap.yaml`). If any of them changes, the override silently stops working and the Pod returns.
- Re-check rule: every Lakekeeper chart bump and every Helm bump must render `helm template ci charts/lakekeeper` and confirm that there is no test Pod and no unpinned image. The PR for the bump states the result.

### Upstream helm-test Pod: safety net

Today kube-linter (`make lint-charts`) checks only requests and limits. A returning upstream Pod fails that check only while it has no resources. If upstream adds resources but keeps `curl:latest`, nothing fails. A follow-up test-engineer issue adds a CI check that fails on any rendered image without an `@sha256` digest. Until it lands, the re-check rule above is the only guard.

### Template overrides in other wrapper charts

Overriding an upstream template from a wrapper chart is allowed only when:

- the upstream chart offers no value to pin or disable the resource; and
- the override file documents the upstream file, the reason and the three names it is keyed to; and
- the same re-check rule applies on every bump of that chart and of Helm.

Prefer values first, then an upstream fix. Record each new override as an amendment to this ADR.

### Upstream helm-test Pod: consequences

- CI and `make deploy` render and install the same manifests, with no unpinned image and no upstream test Pod.
- `helm test lakekeeper` runs no upstream Pod. Catalog checks live in the smoke suite and in #11.
- The wrapper depends on undocumented Helm behaviour. A Helm or chart bump can break the override without any error, which is why the re-check rule and the digest check exist.

### Upstream helm-test Pod: alternatives considered

- **Upstream PR to make the test image configurable (or the test optional).** Preferred long-term. Not available for 0.15.0, and #10 can't wait for an upstream release. Once upstream ships it, the wrapper sets the value and removes `_exclude-upstream-test.tpl`.
- **Helm post-renderer that drops the Pod.** Rejected for now: `helm template ci charts/lakekeeper` without the post-renderer would still render the Pod, so every render path (CI, `make`, manual) would need the extra flag and the plugin or binary. That is the same gap as `--skip-tests`, with more tooling.
- **Vendoring (copying) the upstream chart and deleting the file.** Rejected for the same reasons as vendoring in general (see Alternatives considered above): hard to upgrade and diff, and it gives up the pinned dependency plus `Chart.lock`.
- **`--skip-tests` in the `make` targets only.** Rejected: the plain render, which CI and reviewers use, would still contain `curl:latest`.
