# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

A local data lakehouse that runs on minikube (profile `dev`). An S3 object store ([SeaweedFS](docs/adr/0002-object-store.md)) holds the data, Apache Iceberg is the table format, and Lakekeeper is the Iceberg REST catalog, backed by Postgres (CNPG). Trino is the query engine, dbt handles transformations, and Dagster does orchestration. Work is delivered in phases, and each phase ends with a smoke-test gate (`docs/architecture.md`):

1. Platform: S3 object store, Postgres, Lakekeeper. 2. Trino. 3. Ingestion and dbt. 4. Dagster. 5. Cube, LangGraph chatbots, Langfuse. 6. Optional extras (Spark, Superset, monitoring).

## Commands

The Makefile is the single entry point. The hooks, CI and slash commands all call it, so add new checks there rather than in those places. It requires GNU make 4.0 or later ([ADR-0008](docs/adr/0008-fast-local-checks-and-stop-hook-result-cache.md), #82). macOS ships make 3.81, so install it with `brew install make` and run `gmake`, or put Homebrew's `gnubin` on `PATH`.

- `make lint`: all linters. Run by CI, the Stop hook and `/implement`.
- `make test`: unit and data tests. Run by the Stop hook and `/implement`.
- `make smoke-phaseN`: smoke suite for phase N's gate, run against the live cluster. Lives in `tests/smoke/`.

The per-file linters, which the PostToolUse hook runs after every edit: `yamllint -s <file>`, `ruff check <file>`, `sqlfluff lint <file>` (run from the file's directory, so it picks up the nearest `.sqlfluff`), and `helm lint charts/<chart>`.

To render a chart the way CI does: `helm template ci charts/<chart> [-f charts/<chart>/values-<env>.yaml]`.

## Layout and ownership

Each listed path has exactly one owning agent, defined in `.claude/agents/`. Unlisted paths are owned by Stefan. Stay inside the owner's area. If a change crosses areas, hand it off.

| Path | Owner |
|---|---|
| `infra/minikube/`, `charts/`, `mk/cluster.mk`, `mk/deploy.mk`, `scripts/` | platform-engineer: cluster, Helm, networking, storage, catalog, cluster lock |
| `pipelines/dagster/`, `pipelines/dbt/` | data-engineer: ingestion, assets, dbt models. Read-only kubectl only. |
| `tests/`, `Makefile`, `mk/lint.mk`, `mk/helm.mk`, `mk/smoke.mk`, `.github/workflows/ci.yml`, `.claude/hooks/`, `.claude/settings.json`, `pyproject.toml`, `uv.lock` | test-engineer |
| `tools/` | test-engineer |
| `graphify-out/`, `.gitattributes` | test-engineer |
| `docs/adr/`, `docs/architecture.md`, `docs/conventions.yaml`, `CLAUDE.md`, `README.md`, `.claude/agents/` (except `orchestrator.md` and `reviewer.md`, which only Stefan changes) | orchestrator: plans, ADRs, issues and process docs; never code, no git writes |
| `.claude/commands/` | orchestrator |
| PR reviews | reviewer: read-only; posts a `Verdict:` and a 5-line summary |

Namespaces: one per layer, all prefixed `lh-` (`lh-storage`, `lh-catalog`, `lh-ops`, later `lh-compute`, `lh-orchestration`, `lh-ai`; [ADR-0006](docs/adr/0006-namespace-minikube-sizing-and-smoke-job.md)). Cross-namespace addresses always use the full DNS name `<svc>.<ns>.svc.cluster.local`. `dev` is only the minikube profile name, not a namespace.

## Workflow

`/plan <goal>` → `/implement <issue>` → `/review <pr>` → `/gate <phase>`. Use `/status` for an overview.

- Every piece of work starts from a GitHub issue with acceptance criteria and two labels: `agent:<owner>` (`platform-engineer`, `data-engineer`, `test-engineer` or `orchestrator`) and `phase:N`. Without acceptance criteria, go back to `/plan`.
- Implementation happens in a worktree at `../lakehouse-wt/<n>-<slug>`, on branch `<prefix>/<n>-<slug>`. The prefix comes from the issue title's type (see Naming below). Commits reference `#<n>`. The PR title is the issue title. The PR body contains `Closes #<n>`, the acceptance-criteria checklist and the verify output. For `agent:orchestrator` issues, the orchestrator edits and the main session commits, pushes and opens the PR.
- At most three agents work at the same time.
- Architectural choices need an ADR (`docs/adr/NNNN-short-title.md`). If no ADR covers a decision, ask; don't decide on your own.
- Any PR touching `.claude/` or `CLAUDE.md` gets the label `needs-human-read`, and the user reads it in full.
- Changes to `.claude/settings.json` or `.claude/hooks/` always ship alone, in their own small PR labelled `needs-human-read`. An agent never makes them in a PR that benefits from the change.
- Rebase before every push: the main session and `/implement` start every push with `git fetch && git rebase origin/main`, and resolve any conflicts before pushing. Push with an explicit remote and destination ([ADR-0010](docs/adr/0010-explicit-destination-git-push.md)): the first push is `git push -u origin HEAD:<branch>`, and if the branch is already pushed, push with `git push --force-with-lease origin HEAD:<branch>`. This keeps PRs from conflicting with `main` and causing extra review rounds.
- Never push to `main`, and never merge PRs. The user decides.

## Board

The project board is GitHub project 5: <https://github.com/users/StefanNieuwenhuis/projects/5>.

Status flow: `Todo → Ready → In progress → In review → Done`, plus `Blocked`.

- `/plan`: the orchestrator adds each new issue with `tools/board.sh add <n> --wave <W> --agent <A>`.
- `/implement`: moves the issue to `In progress` at the start, to `In review` once the PR is open, and to `Blocked` (with an issue comment saying why) when stuck.
- `Done` is set by the built-in project workflows (item closed, PR merged), never by agents.

Agents change the board only through tools/board.sh. One-time board setup is done by Stefan.

## Tooling: graphify

graphify builds a knowledge graph of the repository: nodes, edges and communities across files. Agents use it to find where things live without grepping raw files.

- **Output:** `graphify-out/`. Only `graphify-out/GRAPH_REPORT.md`, `graphify-out/graph.html` and `graphify-out/graph.json` are committed; `.gitignore` ignores everything else in `graphify-out/` (#28).
- **When to use it:** when `graphify-out/graph.json` exists, run `graphify query "<question>"` before your first grep, search or source-file read for a codebase question. Read raw files only for lines the graph or an earlier read has already located.
- **Regenerate:** run `graphify update .` after code changes (AST only, no API cost; used in #28 and #30). It rewrites `graph.json` whole, so a large `graph.json` diff in a PR is expected and is not churn.
- **Merge driver:** `.gitattributes` declares `graphify-out/graph.json merge=graphify` (#28). The driver itself is not in any committed file. It is set in the local `.git/config` of the main clone (not in the global or system config), so all worktrees share it: `merge.graphify.name` is `graphify graph.json union merge`, and `merge.graphify.driver` runs graphify's Python from its `uv tool` install with `-m graphify merge-driver %O %A %B`. A fresh clone has no driver until those two keys are set, and git then falls back to a normal text merge of `graph.json`. Rerun `graphify update .` after any such merge.

## Guardrails (`.claude/settings.json`, `.claude/hooks/`)

- **PreToolUse on Bash** (`.claude/hooks/block_destructive.py`) blocks `kubectl delete ns`, pushes to `main` (also `--mirror`, `--all` and a bare `git push` while on `main`), and `rm -rf` outside the repo or worktree or on its root. It allows `helm uninstall` only when every `-n`/`--namespace` value fully matches `^lh-[a-z]+$`; an uninstall without a namespace flag is blocked. It allows `minikube delete` only for profile `spike` (`-p spike`); `--all` and `--purge` are always blocked. It checks every command in a chained line, and the script of `sh -c`, `bash -c` and `eval`. It fails closed: on malformed input or any internal error it blocks the command. If it blocks something you really need, ask the user to run it. Don't try to work around the hook.
- **Explicit-destination `git push` ([ADR-0010](docs/adr/0010-explicit-destination-git-push.md)):** every `git push`, from the main session and every subagent, must name one remote and at least one explicit `<src>:<dst>` refspec: `git push [options] <remote> <src>:<dst>`, for example `git push -u origin HEAD:<branch>`. A destination is blocked when it is `main`, `HEAD` or `@`, ends in `/main`, contains `*`, or is under `refs/` but not under `refs/heads/` or `refs/tags/`. Only `-u`/`--set-upstream`, `--force-with-lease[=...]`, `--force-if-includes`, `-f`/`--force`, `-n`/`--dry-run` and `--no-verify` are allowed; every other option (including `--all`, `--mirror`, `--tags`, `--follow-tags` and `--delete`), the global `-c` or `--config-env`, a push with no remote or no refspec, and an unparsable push are blocked. The check reads only the command text: no git calls, no config lookups, and `cwd`, `cd` and `git -C` are ignored. The rule is enforced once the push-rule issue (#114) lands. Until then the guard applies the current rule: a bare push while on `main` is blocked, judged by the branch in the hook input's `cwd`.
- **Secret-leak guards (#15):** agents never read or print Secrets, `.env*` files or key files (`~/.config/sops/`, `~/.config/lakehouse/`, `~/.minikube/files/`). The hook is the primary guard. It blocks `kubectl get`, `describe` and `edit` on Secrets (with or without `-o`), `kubectl get --raw` on `/secrets` paths, `kubectl create secret`, `kubectl get all` with `-o yaml`, `json`, `jsonpath`, `go-template` or `custom-columns`, `kubectl exec ... -- env` or `printenv`, `/proc/*/environ`, `helm get values|all|manifest`, `sops` (except `--version` and `--help`) and `age -d`. It also blocks any argument or redirection that names a `.env*` file or one of those key paths; only `ls`, `test`, `[`, `stat` and `git check-ignore` may name them. A heredoc or quoted message that names them is blocked too, so write such text to a file and pass it with `-F` or `--body-file`. `permissions.deny` in `.claude/settings.json` is a prefix-match backstop: it denies Read on those paths, and `kubectl get secret*`, `kubectl describe secret*` and `sops -d*`. The hook does not inspect `make` targets, and agents never run `sops` directly. Only two make paths decrypt `.env.dev.sops`, both in memory inside the make recipe, never writing plaintext to disk or printing a value: `make secrets` (`scripts/secrets.sh`) applies the Secrets, and `make secrets-verify` uses the same script to print digests only (#6); `make secrets-log-scan` (`tests/smoke/secrets_log_scan.sh`, #12, also run by `make smoke-phase1`) is read-only and prints only per-pod PASS/FAIL and the names of matching keys. gitleaks runs in CI on pull requests (`make secrets-scan`, #16). Residual risks: [ADR-0005](docs/adr/0005-secrets-catalog-auth-and-storage-credentials.md).
- **Cluster lock, planned, not yet enforced (#18):** `secrets`, `deploy`, `undeploy`, `bootstrap` and `smoke-phase*` take `scripts/cluster-lock.sh`, a host-wide lock shared by all worktrees.
- **PostToolUse on Edit and Write** lints the edited file. Fix what it reports before moving on.
- **Stop and SubagentStop** run `make lint` and `make test`. You can't finish with failing checks, so fix them or explain why they can't pass.
- CI (`.github/workflows/ci.yml`) runs the `lint` and `helm-template` checks. `main` is meant to be protected with both as required checks.

## Conventions

- Pin every chart and image version. Never use `latest`. Helm is v4.x, pinned in CI; keep it in sync with the local version.
- Secrets: one source, `.env.dev.sops` (SOPS + age encrypted, gitignored). etcd encrypts Secrets at rest. Each Secret is placed only in the namespaces that consume it. Pods get credentials through `secretKeyRef` (or a mounted Secret via `existingSecret`), never as literal values in values files, manifests or the Makefile.
- Everything must be reproducible from a clean cluster through `make` targets.
- dbt models are layered as sources → staging → marts. Every model has a description and unique/not_null tests on its keys. Ingestion is idempotent per partition.
- Never weaken or delete a check just to make a gate pass.

### Naming

Issue titles, PR titles, squash commits and branch commits use [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/): `type(scope): summary`, imperative, starting lowercase, no trailing period. Breaking changes use `!` after the type or scope, or a `BREAKING CHANGE:` footer. Branches use [Conventional Branch](https://conventionalbranch.org/): `<prefix>/<n>-<slug>`, lowercase and hyphen-separated, with only `feat/`, `fix/` or `chore/`. The allowed types, scopes and the type → prefix map live only in [`docs/conventions.yaml`](docs/conventions.yaml). The rationale is in [ADR-0007](docs/adr/0007-conventional-commits-and-branches.md).

Valid titles:

- `feat(storage): add SeaweedFS wrapper chart deployed by make deploy`
- `fix(hooks): fail closed when the guard cannot parse a command`
- `docs(adr): record the Trino catalog decision`

Valid branches:

- `feat/7-seaweedfs-chart`
- `fix/13-hook-fail-closed`
- `chore/25-conventional-commits-and-branches`
