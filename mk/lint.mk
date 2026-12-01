# mk/lint.mk - owner: test-engineer (ADR-0006).
# Targets: lint, test, check-make, test-fixtures, check-conventions (check-title,
# check-branch), node-deps, check-lychee, check-jq, check-sops, check-age,
# secrets-scan (check-gitleaks, install-gitleaks).
#
# Every Python tool runs through `uv run --locked`, with the exact versions
# pinned in pyproject.toml and uv.lock (ADR-0003), so CI and local runs match.
# `--locked` fails if uv.lock is out of date with pyproject.toml instead of
# silently re-locking.

UV     ?= uv
UV_RUN := $(UV) run --locked

.PHONY: lint test check-make check-uv lint-yaml lint-python lint-sql lint-shell test-python \
        lint-markdown lint-links lint-links-external check-lychee \
        check-jq check-sops check-age check-conventions node-deps lint-workflows \
        check-title check-branch check-link-file test-fixtures lint-lockfile check-lockfile \
        secrets-scan check-gitleaks install-gitleaks

check-uv:
	@command -v $(UV) >/dev/null 2>&1 || { \
	  echo "ERROR: uv not found. Install the version pinned in pyproject.toml ([tool.uv] required-version)." >&2; \
	  exit 1; }

# --- Parallel lint and test, GNU make 4.0 or later (ADR-0008, #82) -----------
# lint and test run their independent sub-targets in one sub-make with -j and
# --output-sync=target, so each sub-target's output is printed in one block
# when it finishes. --output-sync was added in GNU make 4.0, so both depend on
# check-make. -j is scoped to these two sub-makes and never set in MAKEFLAGS:
# cluster targets (deploy, undeploy, bootstrap, secrets, smoke-phase*) stay
# serial. A failing sub-target fails the sub-make, and so the parent target.
# check-make uses only make 3.81 syntax, so an old make reaches its message.
# Shared prerequisites (check-uv, check-lychee, check-helm, ...) are built once
# per sub-make; ensure_tool.sh renames each download into place, so separate
# make runs fetching the same tool cannot race either.
MAKE_MIN_MAJOR := 4
LINT_TARGETS   := lint-yaml lint-python lint-sql lint-shell lint-markdown lint-links \
                  lint-workflows lint-lockfile lint-charts
TEST_TARGETS   := test-python test-fixtures test-charts
PARALLEL_MAKE   = $(MAKE) --no-print-directory -j --output-sync=target

check-make:
	@v='$(MAKE_VERSION)'; major="$${v%%.*}"; \
	case "$$major" in ''|*[!0-9]*) major=0 ;; esac; \
	if [ "$$major" -lt $(MAKE_MIN_MAJOR) ]; then \
	  echo "ERROR: GNU make $(MAKE_MIN_MAJOR).0 or later is required, found: $${v:-unknown version} ($(MAKE))." >&2; \
	  echo "make lint and make test run their checks in parallel with --output-sync, which GNU make 3.81 (the macOS default) does not have (ADR-0008)." >&2; \
	  echo "Install it with 'brew install make', then run 'gmake lint' and 'gmake test', or put Homebrew's gnubin first on PATH:" >&2; \
	  echo '  export PATH="$$(brew --prefix)/opt/make/libexec/gnubin:$$PATH"' >&2; \
	  exit 1; fi

## lint: every linter, in parallel; fails if any of them reports a problem.
lint: check-make
	@$(PARALLEL_MAKE) $(LINT_TARGETS)
	@echo "==> lint: all checks passed"

lint-yaml: check-uv
	@echo "==> yamllint (strict, repo .yamllint)"
	@$(UV_RUN) yamllint -s .

lint-python: check-uv
	@echo "==> ruff check"
	@$(UV_RUN) ruff check .
	@echo "==> ruff format --check"
	@$(UV_RUN) ruff format --check .

lint-sql: check-uv
	@echo "==> sqlfluff lint (root .sqlfluff, dialect trino)"
	@$(UV_RUN) sqlfluff lint .

# Every tracked or new (not ignored) *.sh file. shellcheck comes from the
# shellcheck-py pin in pyproject.toml, so CI and local runs use one version.
lint-shell: check-uv
	@echo "==> shellcheck (all *.sh files)"
	@files="$$(git ls-files --cached --others --exclude-standard -- '*.sh')"; \
	if [ -z "$$files" ]; then echo "shellcheck: no shell scripts"; exit 0; fi; \
	echo "$$files" | xargs $(UV_RUN) shellcheck

# --- GitHub workflows and issue forms ----------------------------------------
# actionlint (pinned through actionlint-py) checks the workflows, and runs the
# pinned shellcheck on their `run:` scripts. check-jsonschema validates the
# issue forms against the GitHub schemas it vendors (no network).
ISSUE_FORMS := $(filter-out .github/ISSUE_TEMPLATE/config.yml,$(wildcard .github/ISSUE_TEMPLATE/*.yml))
lint-workflows: check-uv
	@echo "==> actionlint (.github/workflows)"
	@$(UV_RUN) actionlint
	@echo "==> check-jsonschema (issue forms and issue template config)"
	@$(UV_RUN) check-jsonschema --builtin-schema vendor.github-issue-forms $(ISSUE_FORMS)
	@$(UV_RUN) check-jsonschema --builtin-schema vendor.github-issue-config .github/ISSUE_TEMPLATE/config.yml

# --- Markdown and links ------------------------------------------------------
# Markdown files: tracked or new (not ignored). graphify-out/ is left out:
# GRAPH_REPORT.md is generated and rewritten whole by `graphify update`, so a
# hand fix there would not survive the next rebuild.
MD_FILES = git ls-files --cached --others --exclude-standard -- '*.md' \
             | grep -v -e '^graphify-out/'
# The link check also skips tests/fixtures/: those files hold broken links on
# purpose, for the tests that prove lychee rejects them.
LINK_FILES = $(MD_FILES) | grep -v -e '^tests/fixtures/'

# pymarkdownlnt reads its config from [tool.pymarkdown] in pyproject.toml.
lint-markdown: check-uv
	@echo "==> pymarkdown scan (config: [tool.pymarkdown] in pyproject.toml)"
	@$(MD_FILES) | xargs $(UV_RUN) pymarkdown scan

# Internal links and anchors only: --offline skips every network URL, so this
# is deterministic and safe for the required `lint` job. External links are
# checked weekly by .github/workflows/links-external.yml.
lint-links: check-lychee
	@echo "==> lychee --offline (internal links and anchors in Markdown)"
	@$(LINK_FILES) | xargs $(LYCHEE) $(LYCHEE_FLAGS) --offline

# Network check of external links. Not part of `lint`: run by the scheduled
# links-external workflow, or by hand.
lint-links-external: check-lychee
	@echo "==> lychee (external links in Markdown)"
	@$(LINK_FILES) | xargs $(LYCHEE) $(LYCHEE_FLAGS) --max-retries 3 --timeout 30

# --- Pinned binaries: lychee, jq ---------------------------------------------
# Not Python, so not in uv.lock. tests/charts/ensure_tool.sh (shared with the
# chart tools in mk/helm.mk) uses the pinned version from TOOLS_DIR or PATH,
# or else downloads the release into .tools/bin and checks it against the
# SHA-256 below (copied from the releases' own checksum assets). Set
# TOOLS_DOWNLOAD=0 to fail with an install hint instead of downloading.
LYCHEE_VERSION := 0.24.2
LYCHEE_FLAGS   := --no-progress --include-fragments
LYCHEE_SHA256_linux_amd64  := 1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a
LYCHEE_SHA256_linux_arm64  := 91a7bd65685da41b90ccb9bc867a3d649a7818042dae04ff405e55a25bddee4c
LYCHEE_SHA256_darwin_amd64 := 887503a9cff667d322b8d0892b40bf49976eb9507af8483220a3706cdad55978
LYCHEE_SHA256_darwin_arm64 := c9d3740ea2d891854d37116c9fba840f37b6e7c89d330e7db84ac333631c4977

JQ_VERSION := 1.8.2
JQ_SHA256_linux_amd64  := b1c22172dd303f3be49e935aa56aa48a8b7a46e0bc838b4997d3bb451495870f
JQ_SHA256_linux_arm64  := 8b85c817833814ddca00a144c33705546355afccf0cf39b188f3cdb48b852309
JQ_SHA256_darwin_amd64 := e94b266e3c26690550006abe63152b782280f4e14374accdf04cbde844f00bc0
JQ_SHA256_darwin_arm64 := 2d75340ba57a4b4b4c8708a21c2dc8e958a48aaa8bba13b27f77f6e4c0eca07e

export LYCHEE_VERSION JQ_VERSION
export LYCHEE_SHA256_linux_amd64 LYCHEE_SHA256_linux_arm64 LYCHEE_SHA256_darwin_amd64 LYCHEE_SHA256_darwin_arm64
export JQ_SHA256_linux_amd64 JQ_SHA256_linux_arm64 JQ_SHA256_darwin_amd64 JQ_SHA256_darwin_arm64

# The pinned lychee's path, resolved (and fetched if needed) at run time.
LYCHEE = "$$($(ENSURE_TOOL) lychee)"

check-lychee:
	@p="$$($(ENSURE_TOOL) lychee)" && echo "==> lychee $(LYCHEE_VERSION): $$p"

# The board tests run with $(TOOLS_DIR) first on PATH (see test-python), so
# they use this jq, never the runner image's.
check-jq:
	@p="$$($(ENSURE_TOOL) jq)" && echo "==> jq $(JQ_VERSION): $$p"

# --- Pinned binaries: sops, age, age-keygen (ADR-0005, #50) -----------------
# The versions live only in infra/minikube/versions.mk (SOPS_VERSION,
# AGE_VERSION; included through mk/cluster.mk); only the digests are pinned
# here. ensure_tool.sh resolves them like lychee and jq above. sops ships a
# bare binary per platform; age ships one tarball holding age and age-keygen,
# so check-age installs both from a single verified download.
# Sources, each digest checked against a fresh download, verified 2026-11-30:
#   sops: https://github.com/getsops/sops/releases/download/v3.13.3/sops-v3.13.3.checksums.txt
#   age:  https://github.com/FiloSottile/age/releases/tag/v1.3.2 (asset digests)
# Update them together with the versions in infra/minikube/versions.mk.
SOPS_SHA256_darwin_arm64 := b97c0d434aab577dc40310e8d22ff9e45eef4c80638ab978daae9b4681c59286
SOPS_SHA256_darwin_amd64 := 42162d5cef10b74fcf80a045a70e658d7ce6e63d6ea1be6f347e44015714468d
SOPS_SHA256_linux_amd64  := e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b
SOPS_SHA256_linux_arm64  := 53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77
AGE_SHA256_darwin_arm64  := e2020b073c44f692685a24d6abc378817eb81ffaaf49fd0531ef8565f767f2f5
AGE_SHA256_darwin_amd64  := 1d1e4bc66e1427edad7739ae7616157de0e79db8b6d2a1497d7d9925fb06a539
AGE_SHA256_linux_amd64   := cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10
AGE_SHA256_linux_arm64   := 6b8dc4333c53a5a57c9e5834e3a48f92605d7154014cd07269ff3327db5d37f4

export SOPS_VERSION AGE_VERSION
export SOPS_SHA256_darwin_arm64 SOPS_SHA256_darwin_amd64 SOPS_SHA256_linux_amd64 SOPS_SHA256_linux_arm64
export AGE_SHA256_darwin_arm64 AGE_SHA256_darwin_amd64 AGE_SHA256_linux_amd64 AGE_SHA256_linux_arm64

check-sops:
	@p="$$($(ENSURE_TOOL) sops)" && echo "==> sops $(SOPS_VERSION): $$p"

# age first: it fetches the tarball and installs age-keygen with it, so the
# age-keygen check then finds it in $(TOOLS_DIR) without a second download.
check-age:
	@p="$$($(ENSURE_TOOL) age)" && echo "==> age $(AGE_VERSION): $$p"
	@p="$$($(ENSURE_TOOL) age-keygen)" && echo "==> age-keygen $(AGE_VERSION): $$p"

# --- Secret scanning: gitleaks (ADR-0005, #16) -------------------------------
# make secrets-scan runs the pinned gitleaks with the repo's .gitleaks.toml
# (default rules; allowlist only for tests/fixtures/) over:
#   1. the commits between the merge base with $(SECRETS_SCAN_BASE) and HEAD,
#      the PR diff. On main itself the range is empty, and this part is skipped;
#   2. the working tree: every modified or untracked (not ignored) file,
#      copied with its repo path into a temporary directory and scanned there.
# Findings are printed with --redact, so a secret value never reaches a log.
#
# Not part of `lint`: gitleaks is a Go binary, not in uv.lock, and `lint` (run
# by the Stop hook) must not need it installed. CI runs secrets-scan in its own
# job on pull requests, with full fetch depth so the merge base exists.
#
# check-gitleaks fails with a clear message if gitleaks is missing or is not
# exactly $(GITLEAKS_VERSION). It uses $(TOOLS_DIR)/gitleaks if present, else
# gitleaks on PATH. install-gitleaks downloads the pinned release into
# $(TOOLS_DIR) and checks it against the SHA-256 below, copied from the
# release's own gitleaks_<version>_checksums.txt asset.
GITLEAKS_VERSION := 8.30.1
GITLEAKS_SHA256_linux_amd64  := 551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
GITLEAKS_SHA256_linux_arm64  := e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080
GITLEAKS_SHA256_darwin_amd64 := dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709
GITLEAKS_SHA256_darwin_arm64 := b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5
GITLEAKS_SHA256  = $(GITLEAKS_SHA256_$(TOOLS_OS)_$(TOOLS_ARCH))
# Release assets say x64 where TOOLS_ARCH says amd64.
GITLEAKS_URL     = https://github.com/gitleaks/gitleaks/releases/download/v$(GITLEAKS_VERSION)/gitleaks_$(GITLEAKS_VERSION)_$(TOOLS_OS)_$(patsubst amd64,x64,$(TOOLS_ARCH)).tar.gz
GITLEAKS     ?= $(if $(wildcard $(TOOLS_DIR)/gitleaks),$(TOOLS_DIR)/gitleaks,gitleaks)
GITLEAKS_FLAGS := --config "$(CURDIR)/.gitleaks.toml" --redact --verbose --no-banner --no-color
SECRETS_SCAN_BASE ?= origin/main

check-gitleaks:
	@command -v "$(GITLEAKS)" >/dev/null 2>&1 || { \
	  echo "ERROR: gitleaks not found. gitleaks $(GITLEAKS_VERSION) is required (GITLEAKS_VERSION in mk/lint.mk). Run 'make install-gitleaks' or install gitleaks $(GITLEAKS_VERSION)." >&2; \
	  exit 1; }
	@have="$$("$(GITLEAKS)" version 2>/dev/null | head -n1 | sed 's/^v//')"; \
	if [ "$$have" != "$(GITLEAKS_VERSION)" ]; then \
	  echo "ERROR: gitleaks $(GITLEAKS_VERSION) is required (GITLEAKS_VERSION in mk/lint.mk), found: $${have:-unknown version} at $$(command -v "$(GITLEAKS)"). Run 'make install-gitleaks' or install gitleaks $(GITLEAKS_VERSION)." >&2; \
	  exit 1; fi; \
	echo "==> gitleaks $(GITLEAKS_VERSION): $$(command -v "$(GITLEAKS)")"

install-gitleaks:
	@if [ -z "$(GITLEAKS_SHA256)" ]; then \
	  echo "ERROR: no pinned gitleaks SHA-256 for $(TOOLS_OS)/$(TOOLS_ARCH) in mk/lint.mk; install gitleaks $(GITLEAKS_VERSION) by hand." >&2; exit 1; fi
	@echo "==> fetching gitleaks $(GITLEAKS_VERSION) into $(TOOLS_DIR): $(GITLEAKS_URL)"
	@set -e; tmp="$$(mktemp -d)"; trap 'rm -rf -- "$${tmp:?}"' EXIT; \
	curl -fsSL --retry 3 -o "$$tmp/gitleaks.tar.gz" "$(GITLEAKS_URL)"; \
	if command -v sha256sum >/dev/null 2>&1; then got="$$(sha256sum "$$tmp/gitleaks.tar.gz" | cut -d' ' -f1)"; \
	else got="$$(shasum -a 256 "$$tmp/gitleaks.tar.gz" | cut -d' ' -f1)"; fi; \
	if [ "$$got" != "$(GITLEAKS_SHA256)" ]; then \
	  echo "ERROR: gitleaks $(GITLEAKS_VERSION) checksum mismatch for $(GITLEAKS_URL): expected $(GITLEAKS_SHA256), got $$got." >&2; exit 1; fi; \
	tar -xzf "$$tmp/gitleaks.tar.gz" -C "$$tmp" gitleaks; \
	mkdir -p "$(TOOLS_DIR)"; install -m 0755 "$$tmp/gitleaks" "$(TOOLS_DIR)/gitleaks"; \
	echo "==> gitleaks $(GITLEAKS_VERSION) installed at $(TOOLS_DIR)/gitleaks (sha256 verified)"
	@$(MAKE) --no-print-directory check-gitleaks GITLEAKS="$(TOOLS_DIR)/gitleaks"

secrets-scan: check-gitleaks
	@set -e; rc=0; \
	base="$$(git merge-base "$(SECRETS_SCAN_BASE)" HEAD 2>/dev/null)" || { \
	  echo "ERROR: no merge base between $(SECRETS_SCAN_BASE) and HEAD. Fetch full history (CI: fetch-depth: 0) or set SECRETS_SCAN_BASE." >&2; exit 1; }; \
	if [ "$$base" = "$$(git rev-parse HEAD)" ]; then \
	  echo "==> gitleaks git: no commits between the merge base with $(SECRETS_SCAN_BASE) and HEAD, skipped"; \
	else \
	  echo "==> gitleaks git: commits $$base..HEAD (merge base with $(SECRETS_SCAN_BASE))"; \
	  "$(GITLEAKS)" git $(GITLEAKS_FLAGS) --log-opts="$$base..HEAD" . || { \
	    echo "ERROR: secrets-scan: gitleaks found a leak in the commits $$base..HEAD (see the findings above). Remove it and rewrite those commits; rotate the credential if it is real." >&2; rc=1; }; \
	fi; \
	files="$$( { git -c core.quotePath=false diff --name-only HEAD; git -c core.quotePath=false ls-files --others --exclude-standard; } | sort -u)"; \
	if [ -z "$$files" ]; then \
	  echo "==> gitleaks dir: no modified or untracked files in the working tree, skipped"; \
	else \
	  echo "==> gitleaks dir: $$(echo "$$files" | wc -l | tr -d ' ') modified or untracked file(s) in the working tree"; \
	  tmp="$$(mktemp -d)"; trap 'rm -rf -- "$${tmp:?}"' EXIT; \
	  echo "$$files" | while IFS= read -r f; do \
	    if [ -f "$$f" ]; then mkdir -p "$$tmp/$$(dirname "$$f")"; cp -P "$$f" "$$tmp/$$f"; fi; \
	  done; \
	  (cd "$$tmp" && "$(GITLEAKS)" dir $(GITLEAKS_FLAGS) .) || { \
	    echo "ERROR: secrets-scan: gitleaks found a leak in the working tree (see the findings above). Remove it before committing." >&2; rc=1; }; \
	fi; \
	if [ $$rc -ne 0 ]; then echo "secrets-scan: FAILED (config: .gitleaks.toml, ADR-0005)" >&2; exit 1; fi; \
	echo "==> secrets-scan: no leaks found"

# --- Naming conventions (ADR-0007) -------------------------------------------
# Validates a PR title and a branch name against docs/conventions.yaml, with
# two pinned OSS tools and no custom checker:
#   check-title   commitlint        ($(CONVENTIONS_DIR)/commitlint.config.mjs)
#   check-branch  branch-name-lint  ($(CONVENTIONS_DIR)/branch-name-lint.config.js)
# Both configs read the lists from docs/conventions.yaml at runtime.
#   make check-conventions TITLE='feat(storage): add x' [BRANCH=feat/7-x]
# BRANCH defaults to the current git branch. TITLE and BRANCH reach the tools
# only through the environment ("$$TITLE" in the recipe is a quoted shell
# variable, never make text), so a hostile title can't inject shell. CI passes
# them through `env:`.
#
# The npm packages are pinned in $(CONVENTIONS_DIR)/package.json and
# package-lock.json (npm verifies each package's integrity hash). Node and npm
# come from the nodejs-wheel pin in the uv dev group.
CONVENTIONS_DIR := tests/conventions
NODE_STAMP      := $(CONVENTIONS_DIR)/node_modules/.package-lock.json
NODE_BIN        := node_modules/.bin

node-deps: $(NODE_STAMP)
$(NODE_STAMP): $(CONVENTIONS_DIR)/package.json $(CONVENTIONS_DIR)/package-lock.json
	@$(MAKE) --no-print-directory check-uv
	@echo "==> npm ci ($(CONVENTIONS_DIR)/package-lock.json)"
	@cd $(CONVENTIONS_DIR) && $(UV_RUN) npm ci --ignore-scripts --no-audit --no-fund --loglevel=error
	@touch $@

# Make expands a recursive variable when it exports it, so a command-line
# TITLE='$(shell ...)' would run. $(value ...) takes the raw text, and := keeps
# it unexpanded; override applies it to command-line values too.
override TITLE  := $(value TITLE)
override BRANCH := $(value BRANCH)
export TITLE BRANCH

check-title: node-deps
	@if [ -z "$$TITLE" ]; then \
	  echo "ERROR: TITLE is not set. Usage: make check-conventions TITLE='type(scope): summary' [BRANCH=...]" >&2; exit 2; fi
	@echo "==> commitlint: $$TITLE"
	@cd $(CONVENTIONS_DIR) && printf '%s' "$$TITLE" \
	  | $(UV_RUN) $(NODE_BIN)/commitlint --config commitlint.config.mjs --color=false

check-branch: node-deps
	@echo "==> branch-name-lint: $${BRANCH:-$$(git rev-parse --abbrev-ref HEAD) (current git branch)}"
	@cd $(CONVENTIONS_DIR) && $(UV_RUN) $(NODE_BIN)/branch-name-lint branch-name-lint.config.js

# lockfile-lint (pinned in package.json): every package must come from the
# public npm registry over https, with an integrity hash and a URL that
# matches its name. A local npm config with another registry still works for
# `npm ci`: npm's default replace-registry-host=npmjs swaps the host at fetch
# time, and the integrity hash pins the bytes.
LOCKFILE_LINT_FLAGS := --type npm --allowed-hosts npm --validate-https \
                       --validate-integrity --validate-package-names
lint-lockfile: node-deps
	@echo "==> lockfile-lint ($(CONVENTIONS_DIR)/package-lock.json)"
	@LOCKFILE=$(CURDIR)/$(CONVENTIONS_DIR)/package-lock.json $(MAKE) --no-print-directory check-lockfile

# One lockfile-lint run; the path comes through the environment (LOCKFILE).
check-lockfile: node-deps
	@if [ -z "$$LOCKFILE" ]; then echo "ERROR: LOCKFILE is not set" >&2; exit 2; fi
	@cd $(CONVENTIONS_DIR) && $(UV_RUN) $(NODE_BIN)/lockfile-lint --path "$$LOCKFILE" $(LOCKFILE_LINT_FLAGS)

# Runs both checks, so one run reports every problem, and fails if either fails.
check-conventions: node-deps
	@rc=0; \
	$(MAKE) --no-print-directory check-title || rc=1; \
	$(MAKE) --no-print-directory check-branch || rc=1; \
	if [ $$rc -ne 0 ]; then \
	  echo "check-conventions: FAILED (rules: docs/adr/0007-conventional-commits-and-branches.md)" >&2; exit 1; fi; \
	echo "==> check-conventions: passed"

## test: unit and data tests, plus chart tests, in parallel.
test: check-make
	@$(PARALLEL_MAKE) $(TEST_TARGETS)
	@echo "==> test: all checks passed"

# tests/ includes tests/tools/ (the tools/board.sh tests, which stub gh on PATH
# and need the pinned jq: check-jq provides it, and $(TOOLS_DIR) goes first on
# PATH so it wins over any other jq). Prepare sops and age before pytest starts:
# deploy tests invoke make concurrently and share the default TOOLS_DIR.
# pytest exits 5 when it collects no tests. That is a pass here: the suite is
# allowed to be empty until the first tests land. Any other non-zero code fails.
# -n auto (pytest-xdist, ADR-0008) runs one worker per core; every test keeps
# its state in its own temp dir (tmp_path, or tempfile in the stdlib-only hook
# tests), so the tests do not share files and need no xdist_group.
test-python: check-uv check-jq check-sops check-age
	@echo "==> pytest -n auto (testpaths: tests, .claude/hooks/tests)"
	@PATH="$(TOOLS_DIR):$$PATH" $(UV_RUN) pytest -n auto; rc=$$?; \
	if [ $$rc -eq 5 ]; then echo "pytest: no tests collected, treating as pass"; exit 0; fi; \
	exit $$rc

# One lychee --offline run on one file, with the same flags as lint-links.
# The file comes through the environment (LINK_FILE), like TITLE and BRANCH.
check-link-file: check-lychee
	@if [ -z "$$LINK_FILE" ]; then echo "ERROR: LINK_FILE is not set" >&2; exit 2; fi
	@$(LYCHEE) $(LYCHEE_FLAGS) --offline "$$LINK_FILE"

# Fixture data files run through the real tools; each case must pass or fail
# as listed (tests/fixtures/expect.sh). Covers every title, branch and link
# case of #26, plus an alternative list file to prove the configs read the
# lists from the file they are given.
FIXTURES := tests/fixtures/conventions
# expect.sh runs "$MAKE"; pass this make so its sub-makes are the same GNU
# make (4.x) as the parent and understand the -j and --output-sync flags in
# MAKEFLAGS. A plain `make` may be macOS make 3.81 (#82).
EXPECT   := MAKE="$(MAKE)" tests/fixtures/expect.sh
ALT_CONV := CONVENTIONS_FILE=$(CURDIR)/$(FIXTURES)/alt/conventions.yaml
test-fixtures: node-deps check-lychee
	@echo "==> fixtures: titles (commitlint)"
	@$(EXPECT) title pass $(FIXTURES)/titles-valid.txt
	@$(EXPECT) title fail $(FIXTURES)/titles-invalid.txt
	@$(EXPECT) title-arg pass $(FIXTURES)/titles-make-args.txt
	@echo "==> fixtures: branches (branch-name-lint)"
	@$(EXPECT) branch pass $(FIXTURES)/branches-valid.txt
	@$(EXPECT) branch fail $(FIXTURES)/branches-invalid.txt
	@echo "==> fixtures: lists come only from the given list file"
	@$(ALT_CONV) $(EXPECT) title pass $(FIXTURES)/alt/titles-valid.txt
	@$(ALT_CONV) $(EXPECT) title fail $(FIXTURES)/alt/titles-invalid.txt
	@$(ALT_CONV) $(EXPECT) branch pass $(FIXTURES)/alt/branches-valid.txt
	@$(ALT_CONV) $(EXPECT) branch fail $(FIXTURES)/alt/branches-invalid.txt
	@echo "==> fixtures: internal links (lychee --offline)"
	@$(EXPECT) link pass $(FIXTURES)/links-valid.txt
	@$(EXPECT) link fail $(FIXTURES)/links-invalid.txt
	@echo "==> fixtures: npm lockfiles (lockfile-lint)"
	@$(EXPECT) lockfile pass $(FIXTURES)/lockfiles-valid.txt
	@$(EXPECT) lockfile fail $(FIXTURES)/lockfiles-invalid.txt
