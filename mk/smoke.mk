# mk/smoke.mk - owner: test-engineer (ADR-0006).
# Targets: smoke-phase1, smoke-phase1-render, secrets-log-scan
# (later smoke-phaseN). Suites live in tests/smoke/.
#
#   smoke-phase1         Phase 1 gate (issue #12). Takes the cluster lock,
#                        builds the smoke image in minikube if its content
#                        hash tag is missing, deletes any earlier smoke Job,
#                        applies the Job in lh-ops, waits for Complete or
#                        Failed, always prints the Job logs, then runs
#                        secrets-log-scan. Exits non-zero if the Job fails,
#                        times out, or the scan fails. Never retries.
#   smoke-phase1-render  print the rendered Job manifest. No cluster, no lock.
#   secrets-log-scan     take the cluster lock and search the logs of every
#                        pod (and completed Job) in lh-storage, lh-catalog and
#                        lh-ops for the decrypted credential values. Prints
#                        only per-pod PASS/FAIL and matching key names
#                        (tests/smoke/secrets_log_scan.sh, ADR-0005).
#
# Overrides, command line only (an environment variable of the same name is
# ignored, so a stray shell export can't change a gate run):
#   PYICEBERG_MAX_WORKERS  default 1 (ADR-0005 and ADR-0006 amendments). Any
#                          other value exists only for the ADR-0005 lift test:
#                          make smoke-phase1 PYICEBERG_MAX_WORKERS=8
#                          Every gate run uses 1.
#   SMOKE_WAREHOUSE        default lakehouse; e.g. a wrong name to show the
#                          gate failing.
# Both reach the recipes only through the environment and are validated
# there (positive integer; [a-z0-9-]), so they can't inject shell or sed.
#
# Uses CLUSTER_LOCK, SUBMAKE, REQUIRE_LOCK and KUBECTL from mk/deploy.mk,
# TOOLS_DIR from mk/helm.mk, and MINIKUBE_PROFILE and SOPS_VERSION from
# infra/minikube/versions.mk.

SMOKE_DIR         := tests/smoke/phase1
SMOKE_NS          := lh-ops
SMOKE_JOB         := smoke-phase1
SMOKE_CATALOG_URI := http://lakekeeper.lh-catalog.svc.cluster.local:8181/catalog
# The Job's activeDeadlineSeconds is 600 (5 round trips with headroom); the
# wait allows a minute more, so the Job normally fails itself first.
SMOKE_TIMEOUT     := 660
SMOKE_KUBECTL      = $(KUBECTL) --context $(MINIKUBE_PROFILE)
MINIKUBE          ?= minikube

ifneq ($(origin PYICEBERG_MAX_WORKERS),command line)
PYICEBERG_MAX_WORKERS := 1
endif
ifneq ($(origin SMOKE_WAREHOUSE),command line)
SMOKE_WAREHOUSE := lakehouse
endif
# Raw text, never expanded by make (see TITLE in mk/lint.mk).
override PYICEBERG_MAX_WORKERS := $(value PYICEBERG_MAX_WORKERS)
override SMOKE_WAREHOUSE       := $(value SMOKE_WAREHOUSE)
export PYICEBERG_MAX_WORKERS SMOKE_WAREHOUSE

# Image tag: a hash of every file the image is built from, with their names.
SMOKE_IMAGE_FILES := $(addprefix $(SMOKE_DIR)/,Dockerfile pyproject.toml uv.lock phase1_roundtrip.py phase1_smoke.py)
SMOKE_SHA256      := $(shell command -v sha256sum >/dev/null 2>&1 && echo sha256sum || echo 'shasum -a 256')
SMOKE_IMAGE_HASH  := $(shell for f in $(SMOKE_IMAGE_FILES); do echo "$$f"; cat "$$f"; done | $(SMOKE_SHA256) | cut -c1-16)
SMOKE_IMAGE       := lakehouse/smoke-phase1:$(SMOKE_IMAGE_HASH)

# SCAN_EXTRA_VALUES_FILE (optional, planted dummy values only, keys
# PLANTED_*): proves the scan detects a planted value. See the script header.
export SCAN_EXTRA_VALUES_FILE

LOG_SCAN_ENV = SOPS_VERSION="$(SOPS_VERSION)" KUBE_CONTEXT="$(MINIKUBE_PROFILE)" \
               CLUSTER_LOCK="$(CLUSTER_LOCK)" PATH="$(TOOLS_DIR):$$PATH"

# Shell snippet: validate the overrides, then print the rendered Job.
define SMOKE_RENDER
case "$$PYICEBERG_MAX_WORKERS" in \
  ''|0*|*[!0-9]*) echo "ERROR: PYICEBERG_MAX_WORKERS must be a positive integer" >&2; exit 2 ;; esac; \
case "$$SMOKE_WAREHOUSE" in \
  ''|-*|*[!a-z0-9-]*) echo "ERROR: SMOKE_WAREHOUSE must match [a-z0-9][a-z0-9-]*" >&2; exit 2 ;; esac; \
sed -e "s|__SMOKE_IMAGE__|$(SMOKE_IMAGE)|" \
    -e "s|__PYICEBERG_MAX_WORKERS__|$$PYICEBERG_MAX_WORKERS|" \
    -e "s|__SMOKE_CATALOG_URI__|$(SMOKE_CATALOG_URI)|" \
    -e "s|__SMOKE_WAREHOUSE__|$$SMOKE_WAREHOUSE|" \
    $(SMOKE_DIR)/job.yaml
endef

.PHONY: smoke-phase1 smoke-phase1-locked smoke-phase1-render smoke-phase1-image \
        secrets-log-scan secrets-log-scan-locked

## smoke-phase1: Phase 1 gate: 5 PyIceberg round trips in lh-ops, then secrets-log-scan.
smoke-phase1:
	@$(CLUSTER_LOCK) with smoke-phase1 -- $(SUBMAKE) smoke-phase1-locked

## smoke-phase1-render: print the smoke Job manifest (no cluster).
smoke-phase1-render:
	@$(SMOKE_RENDER)

## secrets-log-scan: search lh-storage, lh-catalog and lh-ops logs for credential values.
secrets-log-scan:
	@$(CLUSTER_LOCK) with secrets-log-scan -- $(SUBMAKE) secrets-log-scan-locked

secrets-log-scan-locked:
	$(REQUIRE_LOCK)
	@$(LOG_SCAN_ENV) tests/smoke/secrets_log_scan.sh

smoke-phase1-image:
	$(REQUIRE_LOCK)
	@if $(MINIKUBE) -p $(MINIKUBE_PROFILE) image ls 2>/dev/null | grep -qx "docker.io/$(SMOKE_IMAGE)"; then \
	  echo "==> smoke-phase1: image $(SMOKE_IMAGE) already in minikube"; \
	else \
	  echo "==> smoke-phase1: minikube image build -t $(SMOKE_IMAGE) $(SMOKE_DIR)"; \
	  $(MINIKUBE) -p $(MINIKUBE_PROFILE) image build -t $(SMOKE_IMAGE) $(SMOKE_DIR); \
	fi

smoke-phase1-locked:
	$(REQUIRE_LOCK)
	@$(SMOKE_RENDER) >/dev/null
	@echo "==> smoke-phase1: PYICEBERG_MAX_WORKERS=$$PYICEBERG_MAX_WORKERS warehouse=$$SMOKE_WAREHOUSE image=$(SMOKE_IMAGE)"
	@$(SUBMAKE) smoke-phase1-image
	@echo "==> smoke-phase1: deleting any earlier Job $(SMOKE_NS)/$(SMOKE_JOB)"
	@$(SMOKE_KUBECTL) -n $(SMOKE_NS) delete job $(SMOKE_JOB) --ignore-not-found --cascade=foreground --wait=true
	@echo "==> smoke-phase1: applying Job $(SMOKE_NS)/$(SMOKE_JOB)"
	@($(SMOKE_RENDER)) | $(SMOKE_KUBECTL) apply -f -
	@set -u; status=timeout; deadline=$$(( $$(date +%s) + $(SMOKE_TIMEOUT) )); \
	echo "==> smoke-phase1: waiting up to $(SMOKE_TIMEOUT)s for Complete or Failed"; \
	while :; do \
	  conds="$$($(SMOKE_KUBECTL) -n $(SMOKE_NS) get job $(SMOKE_JOB) -o jsonpath='{.status.conditions[?(@.status=="True")].type}' 2>/dev/null || true)"; \
	  case " $$conds " in \
	    *" Complete "*) status=complete; break ;; \
	    *" Failed "*) status=failed; break ;; \
	  esac; \
	  [ "$$(date +%s)" -lt "$$deadline" ] || break; \
	  sleep 5; \
	done; \
	echo "==> smoke-phase1: Job $(SMOKE_JOB) $$status; logs:"; \
	$(SMOKE_KUBECTL) -n $(SMOKE_NS) logs job/$(SMOKE_JOB) --all-containers=true 2>&1 || { \
	  echo "==> smoke-phase1: no Job logs; pod status and events:"; \
	  $(SMOKE_KUBECTL) -n $(SMOKE_NS) get pods -l job-name=$(SMOKE_JOB) -o wide 2>&1 || true; \
	  $(SMOKE_KUBECTL) -n $(SMOKE_NS) get events --field-selector involvedObject.name=$(SMOKE_JOB) 2>&1 || true; }; \
	rc=0; scan=0; \
	echo "==> smoke-phase1: credential log scan"; \
	$(SUBMAKE) secrets-log-scan || scan=1; \
	case "$$status" in \
	  complete) ;; \
	  failed) echo "smoke-phase1: FAIL, Job $(SMOKE_JOB) failed (logs above)" >&2; rc=1 ;; \
	  *) echo "smoke-phase1: FAIL, Job $(SMOKE_JOB) neither completed nor failed within $(SMOKE_TIMEOUT)s" >&2; rc=1 ;; \
	esac; \
	if [ "$$scan" -ne 0 ]; then echo "smoke-phase1: FAIL, secrets-log-scan failed" >&2; rc=1; fi; \
	if [ "$$rc" -eq 0 ]; then echo "==> smoke-phase1: PASS (Job complete, PYICEBERG_MAX_WORKERS=$$PYICEBERG_MAX_WORKERS, log scan clean)"; fi; \
	exit $$rc
