# mk/deploy.mk - owner: platform-engineer (ADR-0006).
# Targets: secrets, secrets-verify, deploy, undeploy, bootstrap, storage-check,
#          postgres-check, verify-netpol.
#
#   deploy     take the cluster lock, run `secrets`, install every release in
#              DEPLOY_RELEASES in order (waiting for any DEPLOY_READY
#              resource of a release before the next one), then run
#              `bootstrap`. Before it installs a RELEASE_VOLUMES release, it
#              waits until no released volume of that release's namespace
#              is left (#59). Before each release's dependency build, the HTTP
#              chart repositories its Chart.yaml names are registered
#              (scripts/helm-repos.sh). Each upgrade passes --reset-values
#              (#51): release values come only from the chart's values.yaml,
#              never from an earlier manual `helm upgrade --set` or
#              `--reuse-values`, so a manual override does not survive
#              `make deploy`.
#   undeploy   take the cluster lock, then `helm uninstall -n lh-<ns>` every
#              release in DEPLOY_RELEASES in reverse order, deleting the
#              release's UNDEPLOY_TEST_PODS right after it. After a
#              RELEASE_VOLUMES release, it waits until its PVCs and their
#              PVs are gone (#59).
#   secrets    install the pinned sops, age and age-keygen into $(TOOLS_DIR)
#              (check-sops, check-age; #50, #54), take the cluster lock,
#              ensure the age key and .env.dev.sops, and apply each value only to the namespaces that consume it
#              (scripts/secrets.sh, ADR-0005). `make secrets ROTATE=s3`
#              also applies a manually rotated S3 key pair (#66).
#   secrets-verify  install the same pinned tools, take the cluster lock
#              and print, per Secret key, the
#              sha256 of the in-cluster and the file value and whether they
#              match. Never prints a value.
#   bootstrap  install the pinned jq (check-jq, #66), take the cluster lock
#              and `helm upgrade --install` release
#              lakekeeper-bootstrap (charts/lakekeeper-bootstrap) in
#              lh-catalog. Each run creates the Job
#              lakekeeper-bootstrap-<revision>, which creates bucket
#              lakehouse, runs Lakekeeper's server bootstrap and creates
#              warehouse lakehouse, each only if missing (#11); for an
#              existing warehouse it pushes the current S3 key pair as its
#              storage credential (#66). Waits until
#              the Job completes or fails, always prints its logs, and exits
#              non-zero if it failed. `deploy` runs it last, under its lock.
#   storage-check  take the cluster lock and run the seaweedfs chart's helm
#              test in lh-storage: a short-lived pod lists buckets path-style
#              with SigV4 (keys by secretKeyRef) and prints only the HTTP
#              status codes and bucket names (#7).
#   postgres-check  take the cluster lock and run `helm test postgres -n
#              lh-storage`: a Pod in lh-catalog connects to
#              postgres-rw.lh-storage.svc.cluster.local with the lh-catalog
#              copy of the lakekeeper password (secretKeyRef, never printed),
#              runs `select 1` and prints the encoding of database lakekeeper.
#              Prints the Pod log even when the test fails, then exits with
#              the test's status.
#   verify-netpol  take the cluster lock and run scripts/verify-netpol.sh
#              (#17): short-lived probe Pods (with limits) in lh-ops and
#              lh-catalog try TCP connects that the NetworkPolicies of
#              charts/network-policies must block (and two controls they
#              must allow). Prints PASS or FAIL per check and exits non-zero
#              on any unexpected result.
#
# ROTATE (#66, ADR-0005 amendment "Manual S3 key rotation"): only `secrets`
# accepts it, and only the value s3 (`make secrets ROTATE=s3`). Every other
# target here refuses a non-empty ROTATE before it installs tools, takes the
# lock or applies anything (prerequisite no-rotate). An empty ROTATE, what
# make passes when it is unset, counts as unset.
#
# Cluster lock: every target here runs through `scripts/cluster-lock.sh with`,
# a host-wide lock shared by all worktrees. Nested targets (`deploy` running
# `secrets` and `bootstrap`) see the exported CLUSTER_LOCK_HELD marker and
# reuse the lock instead of deadlocking. The `-locked` targets are internal:
# they refuse to run unless the caller holds the lock.

CLUSTER_LOCK := scripts/cluster-lock.sh
SUBMAKE      := $(MAKE) --no-print-directory

# Ordered list of <release>:<ns> pairs, in install (dependency) order. The
# chart is charts/<release>, the namespace is lh-<ns>. Chart issues append
# here, for example (ADR-0006): cnpg-operator:ops postgres:storage
# seaweedfs:storage lakekeeper:catalog. One entry per line, so parallel chart
# issues don't conflict.
DEPLOY_RELEASES := cnpg-operator:ops
DEPLOY_RELEASES += seaweedfs:storage
DEPLOY_RELEASES += postgres:storage
DEPLOY_RELEASES += lakekeeper:catalog
# Keep last (#17): the NetworkPolicies for lh-storage, lh-catalog and lh-ops
# go on after every other release, so `bootstrap` (run by deploy right after
# this loop) and the smoke gate already run with the policies on. The
# release lives in lh-ops; its policies name their own namespaces.
DEPLOY_RELEASES += network-policies:ops

# Readiness waits for custom resources that `helm --wait` doesn't judge (it
# returns as soon as a CNPG Cluster exists). One <release>=<kind>/<name> per
# line; deploy waits for condition Ready on it in lh-<ns> right after that
# release is installed, before the next release.
DEPLOY_READY := postgres=cluster/postgres

# helm test Pods outside their release namespace (#47). `helm uninstall`
# leaves hook resources behind, and `helm test --logs` reads only the release
# namespace, so hook-delete-policy hook-succeeded would delete the Pod before
# its log can be read. undeploy deletes each Pod by name, in lh-<ns> only,
# right after its release. One <release>=<ns>/<pod> per line.
UNDEPLOY_TEST_PODS := postgres=catalog/postgres-check

# Releases whose PVCs are deleted together with the release (#59). CNPG
# deletes the PVCs of a removed Cluster through owner references, after
# the release's uninstall has returned. The minikube hostPath provisioner
# reuses the path <ns>/<pvc-name> and deletes an old PV with rm -rf on that
# path, so a new postgres-1 provisioned before the old PV is gone loses its
# directory (recreated 0755 root, initdb "Permission denied").
# scripts/wait-volumes.sh waits, bounded by VOLUME_WAIT_TIMEOUT seconds:
#   undeploy  after the uninstall, until no PVC in lh-<ns> matches the
#             selector, none is terminating, and no PV claimed from lh-<ns>
#             is Released, Failed, being deleted or orphaned;
#   deploy    before the install, the same without the selector (guards a
#             deploy after an interrupted or external teardown).
# One <release>=<pvc-label-selector> per line.
RELEASE_VOLUMES := postgres=cnpg.io/cluster=postgres
VOLUME_WAIT_TIMEOUT ?= 300
WAIT_VOLUMES ?= scripts/wait-volumes.sh

# Bootstrap release (#11): installed by `bootstrap`, not by the DEPLOY_RELEASES
# loop, so `make bootstrap` can re-run it on its own. undeploy removes it
# before the releases it depends on. <release>:<ns>, chart charts/<release>.
BOOTSTRAP_RELEASE := lakekeeper-bootstrap:catalog
# Seconds `bootstrap` waits for the Job; above the chart's
# job.activeDeadlineSeconds (300), so the Job itself times out first.
BOOTSTRAP_TIMEOUT := 360

HELM ?= helm
KUBECTL ?= kubectl
SECRETS_SCRIPT ?= scripts/secrets.sh

# $(call reverse,<words>): the words in reverse order.
reverse = $(if $(1),$(call reverse,$(wordlist 2,$(words $(1)),$(1))) $(firstword $(1)))

# Shell snippet: split $$pair into $$rel and $$ns, and reject anything that
# isn't <release>:<ns> with a lowercase namespace suffix, so every helm call
# uses `-n lh-<ns>` exactly. The recipes validate every entry before the
# first helm call, so a bad entry never leaves a half-applied list.
define SPLIT_PAIR
rel="$${pair%%:*}"; ns="$${pair#*:}"; \
case "$$pair" in \
  *:*) ;; \
  *) echo "ERROR: bad DEPLOY_RELEASES entry '$$pair' (want <release>:<ns>, ns in [a-z]+)" >&2; exit 1 ;; \
esac; \
case "$$pair" in \
  *[![:lower:][:digit:]:-]*|:*|*:|*:*:*) echo "ERROR: bad DEPLOY_RELEASES entry '$$pair' (want <release>:<ns>, ns in [a-z]+)" >&2; exit 1 ;; \
esac; \
case "$$ns" in *[![:lower:]]*) echo "ERROR: bad namespace '$$ns' in '$$pair' (want [a-z]+)" >&2; exit 1 ;; esac
endef

# Shell snippet: split an UNDEPLOY_TEST_PODS entry $$t (<release>=<ns>/<pod>)
# into $$trel, $$tns and $$pod. undeploy validates and deletes with this one
# parse, so the two can never disagree on which Pod an entry names.
define SPLIT_TEST_POD
trel="$${t%%=*}"; tns="$${t#*=}"; pod="$${tns#*/}"; tns="$${tns%%/*}"
endef

# ROTATE guards. $(error) stops make before the target's recipe runs, and
# make itself prints the value, so no shell quoting is involved.
ROTATE_STEPS := For the rotation steps see docs/adr/0005-secrets-catalog-auth-and-storage-credentials.md, amendment "Manual S3 key rotation"
NO_ROTATE = $(if $(strip $(ROTATE)),$(error ROTATE=$(ROTATE) is valid only on `make secrets` (as ROTATE=s3), not on `make $(1)`. Nothing was applied. $(ROTATE_STEPS)))
ROTATE_S3_ONLY = $(if $(filter-out s3,$(strip $(ROTATE))),$(error ROTATE=$(ROTATE) is not supported: `make secrets` accepts only ROTATE=s3. Nothing was applied. $(ROTATE_STEPS)))

REQUIRE_LOCK = @$(CLUSTER_LOCK) held || { echo "ERROR: $@ is internal; run it through its public target, which takes the cluster lock" >&2; exit 1; }

# scripts/secrets.sh gets the pinned sops/age versions (infra/minikube/versions.mk)
# and finds them on PATH or in $(TOOLS_DIR). SECRETS_TOOLS (mk/lint.mk, #50)
# put them there first, so a clean checkout or fresh worktree needs no manual
# install (#54). They run before the cluster lock is taken, so a download
# never holds the lock; the script still checks the exact versions.
SECRETS_TOOLS := check-sops check-age
SECRETS_ENV = SOPS_VERSION="$(SOPS_VERSION)" AGE_VERSION="$(AGE_VERSION)" \
              KUBE_CONTEXT="$(MINIKUBE_PROFILE)" CLUSTER_LOCK="$(CLUSTER_LOCK)" \
              PATH="$(TOOLS_DIR):$$PATH"

.PHONY: secrets secrets-verify deploy undeploy bootstrap secrets-locked secrets-verify-locked deploy-locked undeploy-locked bootstrap-locked
.PHONY: storage-check storage-check-locked
.PHONY: postgres-check postgres-check-locked
.PHONY: verify-netpol verify-netpol-locked
.PHONY: no-rotate rotate-s3-only

# Parse-time guard: ROTATE with any goal other than secrets fails before any
# recipe runs, also under `make -j` and in `make secrets deploy ROTATE=s3`.
ifneq ($(strip $(ROTATE)),)
ifneq ($(filter-out secrets secrets-locked,$(MAKECMDGOALS)),)
$(call NO_ROTATE,$(filter-out secrets secrets-locked,$(MAKECMDGOALS)))
endif
endif

# Backstop for targets reached without that goal list (e.g. make -C, nested
# make): ROTATE fails the target before anything is applied.
no-rotate:
	$(call NO_ROTATE,$(or $(filter-out no-rotate,$(MAKECMDGOALS)),<target>))
	@:

rotate-s3-only:
	$(ROTATE_S3_ONLY)
	@:

## deploy: secrets, every release in DEPLOY_RELEASES in order, then bootstrap.
deploy: no-rotate
	@$(CLUSTER_LOCK) with deploy -- $(SUBMAKE) deploy-locked

## undeploy: helm uninstall -n lh-<ns> every release, in reverse order.
undeploy: no-rotate
	@$(CLUSTER_LOCK) with undeploy -- $(SUBMAKE) undeploy-locked

## secrets: create/extend .env.dev.sops and apply its Secrets to their lh- namespaces.
secrets: rotate-s3-only $(SECRETS_TOOLS)
	@$(CLUSTER_LOCK) with secrets -- $(SUBMAKE) secrets-locked

## secrets-verify: sha256 of each in-cluster Secret key vs .env.dev.sops (digests only).
secrets-verify: no-rotate $(SECRETS_TOOLS)
	@$(CLUSTER_LOCK) with secrets-verify -- $(SUBMAKE) secrets-verify-locked

## bootstrap: idempotent Job in lh-catalog: bucket, Lakekeeper bootstrap, warehouse lakehouse.
bootstrap: no-rotate check-jq
	@$(CLUSTER_LOCK) with bootstrap -- $(SUBMAKE) bootstrap-locked

## postgres-check: helm test pod in lh-catalog runs `select 1` and the lakekeeper encoding check.
postgres-check: no-rotate
	@$(CLUSTER_LOCK) with postgres-check -- $(SUBMAKE) postgres-check-locked

## verify-netpol: negative NetworkPolicy checks with short-lived probe pods (#17).
verify-netpol: no-rotate
	@$(CLUSTER_LOCK) with verify-netpol -- $(SUBMAKE) verify-netpol-locked

verify-netpol-locked: no-rotate
	$(REQUIRE_LOCK)
	@KUBECTL="$(KUBECTL)" KUBE_CONTEXT="$(MINIKUBE_PROFILE)" scripts/verify-netpol.sh

deploy-locked: no-rotate
	$(REQUIRE_LOCK)
	@$(SUBMAKE) secrets
	@set -eu; \
	if [ -z "$(strip $(DEPLOY_RELEASES))" ]; then echo "==> deploy: no releases in DEPLOY_RELEASES yet"; fi; \
	for pair in $(DEPLOY_RELEASES); do $(SPLIT_PAIR); done; \
	for pair in $(DEPLOY_RELEASES); do \
	  $(SPLIT_PAIR); \
	  echo "==> deploy: $$rel -> lh-$$ns"; \
	  for v in $(RELEASE_VOLUMES); do \
	    if [ "$${v%%=*}" = "$$rel" ]; then \
	      echo "==> deploy: waiting for released volumes in lh-$$ns to be gone"; \
	      KUBECTL="$(KUBECTL)" VOLUME_WAIT_TIMEOUT="$(VOLUME_WAIT_TIMEOUT)" $(WAIT_VOLUMES) "$$ns"; \
	    fi; \
	  done; \
	  if [ -f "charts/$$rel/Chart.yaml" ]; then HELM="$(HELM)" scripts/helm-repos.sh "charts/$$rel"; fi; \
	  $(HELM) dependency build --skip-refresh "charts/$$rel"; \
	  $(HELM) upgrade --install "$$rel" "charts/$$rel" -n "lh-$$ns" --reset-values --wait --timeout 10m; \
	  for w in $(DEPLOY_READY); do \
	    if [ "$${w%%=*}" = "$$rel" ]; then \
	      echo "==> deploy: waiting for $${w#*=} Ready in lh-$$ns"; \
	      $(KUBECTL) -n "lh-$$ns" wait --for=condition=Ready "$${w#*=}" --timeout 10m; \
	    fi; \
	  done; \
	done
	@$(SUBMAKE) bootstrap

undeploy-locked: no-rotate
	$(REQUIRE_LOCK)
	@set -eu; \
	if [ -z "$(strip $(DEPLOY_RELEASES))" ]; then echo "==> undeploy: no releases in DEPLOY_RELEASES yet"; fi; \
	for pair in $(BOOTSTRAP_RELEASE) $(DEPLOY_RELEASES); do $(SPLIT_PAIR); done; \
	for t in $(UNDEPLOY_TEST_PODS); do \
	  $(SPLIT_TEST_POD); \
	  case "$$t" in *=*/*) ok=1 ;; *) ok=0 ;; esac; \
	  case "$$trel" in '') ok=0 ;; esac; \
	  case "$$tns" in ''|*[![:lower:]]*) ok=0 ;; esac; \
	  case "$$pod" in ''|*/*) ok=0 ;; esac; \
	  if [ "$$ok" -ne 1 ]; then echo "ERROR: bad UNDEPLOY_TEST_PODS entry '$$t' (want <release>=<ns>/<pod>: release non-empty, ns in [a-z]+, pod non-empty without '/')" >&2; exit 1; fi; \
	  known=0; for pair in $(BOOTSTRAP_RELEASE) $(DEPLOY_RELEASES); do if [ "$${pair%%:*}" = "$$trel" ]; then known=1; fi; done; \
	  if [ "$$known" -ne 1 ]; then echo "ERROR: bad UNDEPLOY_TEST_PODS entry '$$t' (unknown release '$$trel': not in BOOTSTRAP_RELEASE or DEPLOY_RELEASES)" >&2; exit 1; fi; \
	done; \
	for pair in $(BOOTSTRAP_RELEASE) $(strip $(call reverse,$(DEPLOY_RELEASES))); do \
	  $(SPLIT_PAIR); \
	  echo "==> undeploy: $$rel from lh-$$ns"; \
	  $(HELM) uninstall "$$rel" -n "lh-$$ns" --ignore-not-found --wait; \
	  for t in $(UNDEPLOY_TEST_PODS); do \
	    $(SPLIT_TEST_POD); \
	    if [ "$$trel" = "$$rel" ]; then \
	      echo "==> undeploy: test pod $$pod from lh-$$tns"; \
	      $(KUBECTL) -n "lh-$$tns" delete pod "$$pod" --ignore-not-found --wait; \
	    fi; \
	  done; \
	  for v in $(RELEASE_VOLUMES); do \
	    if [ "$${v%%=*}" = "$$rel" ]; then \
	      echo "==> undeploy: waiting for the volumes of $$rel in lh-$$ns to be gone"; \
	      KUBECTL="$(KUBECTL)" VOLUME_WAIT_TIMEOUT="$(VOLUME_WAIT_TIMEOUT)" $(WAIT_VOLUMES) "$$ns" "$${v#*=}"; \
	    fi; \
	  done; \
	done

secrets-locked: rotate-s3-only
	$(REQUIRE_LOCK)
	@$(SECRETS_ENV) ROTATE="$(strip $(ROTATE))" $(SECRETS_SCRIPT) apply

secrets-verify-locked: no-rotate
	$(REQUIRE_LOCK)
	@$(SECRETS_ENV) $(SECRETS_SCRIPT) verify

# The Job name comes from the release revision (`helm history -o json`, read
# with the pinned jq that check-jq installed, #66). The wait
# polls the Job's conditions instead of `kubectl wait`, which can wait for
# only one of Complete and Failed. The logs are printed in every case; with
# no pod to read (for example an image pull error) the Job's pods are listed.
# BOOTSTRAP_RELEASE= (empty) makes bootstrap a no-op, for tests with stubs.
bootstrap-locked: no-rotate
	$(REQUIRE_LOCK)
	@set -eu; pair="$(strip $(BOOTSTRAP_RELEASE))"; \
	if [ -z "$$pair" ]; then echo "==> bootstrap: BOOTSTRAP_RELEASE is empty, nothing to do"; exit 0; fi; \
	$(SPLIT_PAIR); \
	echo "==> bootstrap: $$rel -> lh-$$ns"; \
	$(HELM) upgrade --install "$$rel" "charts/$$rel" -n "lh-$$ns" --reset-values --timeout 2m; \
	jq="$$($(ENSURE_TOOL) jq)"; \
	rev="$$($(HELM) history "$$rel" -n "lh-$$ns" --max 1 -o json | "$$jq" -r '.[-1].revision // empty')"; \
	case "$$rev" in ''|*[!0-9]*) echo "ERROR: bootstrap: no revision for release $$rel" >&2; exit 1 ;; esac; \
	job="$$rel-$$rev"; \
	echo "==> bootstrap: waiting for job/$$job in lh-$$ns (up to $(BOOTSTRAP_TIMEOUT)s)"; \
	state=""; t=0; \
	while [ "$$t" -lt $(BOOTSTRAP_TIMEOUT) ]; do \
	  conds="$$($(KUBECTL) -n "lh-$$ns" get job "$$job" -o jsonpath='{.status.conditions[?(@.status=="True")].type}' 2>/dev/null || true)"; \
	  case " $$conds " in \
	    *" Complete "*) state=Complete; break ;; \
	    *" Failed "*) state=Failed; break ;; \
	  esac; \
	  sleep 2; t=$$((t + 2)); \
	done; \
	echo "==> bootstrap: job/$$job logs"; \
	$(KUBECTL) -n "lh-$$ns" logs "job/$$job" --all-containers || \
	  $(KUBECTL) -n "lh-$$ns" get pods -l "batch.kubernetes.io/job-name=$$job" -o wide || true; \
	case "$$state" in \
	  Complete) echo "==> bootstrap: job/$$job Complete" ;; \
	  Failed) echo "ERROR: bootstrap: job/$$job Failed" >&2; exit 1 ;; \
	  *) echo "ERROR: bootstrap: job/$$job did not finish within $(BOOTSTRAP_TIMEOUT)s" >&2; exit 1 ;; \
	esac

## storage-check: helm test the S3 object store (SigV4 ListBuckets, prints names only).
storage-check: no-rotate
	@$(CLUSTER_LOCK) with storage-check -- $(SUBMAKE) storage-check-locked

storage-check-locked: no-rotate
	$(REQUIRE_LOCK)
	@echo "==> storage-check: helm test seaweedfs -n lh-storage"
	@$(HELM) test seaweedfs -n lh-storage --logs --timeout 3m

postgres-check-locked: no-rotate
	$(REQUIRE_LOCK)
	@# helm test --logs only looks in the release namespace, so the log of the
	@# lh-catalog Pod is read with kubectl, also when the test fails. The Pod
	@# stays until the next run (hook-delete-policy before-hook-creation) or
	@# `make undeploy` (UNDEPLOY_TEST_PODS, #47); it holds no quota.
	@echo "==> postgres-check: helm test postgres -n lh-storage"
	@rc=0; \
	$(HELM) test postgres -n lh-storage --timeout 3m || rc=$$?; \
	$(KUBECTL) -n lh-catalog logs pod/postgres-check || { [ "$$rc" -ne 0 ] || rc=1; }; \
	exit $$rc
