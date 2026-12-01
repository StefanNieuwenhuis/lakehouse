# 0009. Enforce per-agent Bash limits in the PreToolUse guard

Date: 2026-12-01

## Status

Accepted. Approved by the user on 2026-12-01. Implementation: #89 (wave 8). It lands last in wave 8, in this order: #87 (bracket ranges on Python 3.9, merged); #111 (ADR-0010 and the explicit push commands in CLAUDE.md and `/implement`); the two guard parser fixes, #112 (empty quoted word) and #113 (process substitution); #114 (the explicit-destination push rule of ADR-0010); then #89. ADR-0010 replaces #88 (`git push` directory), which was closed as not planned.

## Context

- The Bash limits of the agents are prose only:
  - `.claude/agents/orchestrator.md`: `gh issue create|list|view|edit|comment`, `tools/board.sh add` and read-only `git`.
  - `.claude/agents/reviewer.md`: `gh pr view|diff|checks|review`, `gh issue view` and read-only `git`.
  - `.claude/agents/data-engineer.md`: read-only `kubectl` (`get`, `describe`, `logs`, `port-forward`); never `kubectl apply|delete|edit|patch|scale`, `helm install|upgrade|uninstall` or the minikube lifecycle.
- Nothing enforces them. On 2026-12-01 the orchestrator ran `python3` and `cp` and nothing stopped it. A prompt is guidance, not a control.
- Claude Code (hooks and sub-agents reference, checked 2026-12-01):
  - the PreToolUse hook input includes `agent_id` and `agent_type` when the tool call comes from a subagent, and leaves them out for the main session;
  - subagent frontmatter supports a `hooks` field, so each agent could carry its own hook;
  - the frontmatter `tools` field takes tool names only. It can't express `Bash(gh issue:*)`-style patterns;
  - `permissions.deny` Bash rules in `.claude/settings.json` apply to subagents too, but they are prefix matches on the raw command line, apply to every agent alike, and are easy to sidestep with chaining, `sh -c` or wrappers.
- The project already has one PreToolUse guard, `.claude/hooks/block_destructive.py` (test-engineer). It splits chained lines, inspects `sh -c`, `bash -c` and `eval` scripts, fails closed, and has unit tests run on Python 3.9 and 3.12 (`hook-test` in CI).
- `orchestrator.md` and `reviewer.md` may only be changed by Stefan.

## Decision

### Where the check lives

- The per-agent limits are enforced in the existing project PreToolUse guard (`.claude/hooks/block_destructive.py`, or a module it imports from `.claude/hooks/`), keyed on the hook input's `agent_type`.
- No per-agent frontmatter hooks. Policy stays in one place, with one owner (test-engineer) and one test suite.
- The per-agent check runs **in addition to** the existing rules. It never relaxes them: a command the guard blocks today stays blocked for every agent.

### Policy file

- The policy is data, in one file: `.claude/hooks/agent_policy.json` (JSON, so the Python 3.9 stdlib reads it with no new dependency).
- Changing what an agent may run is a change to that file, in its own PR under `.claude/hooks/`, labelled `needs-human-read` (CLAUDE.md, "Guardrails").
- Each entry names an agent (`agent_type`) and a mode, `allow` or `deny`, with a list of rules. A rule is a token prefix of the parsed command (argv after `shlex` splitting), never a substring or regex of the raw line. Example: the rule `["gh", "issue", "view"]` matches `gh issue view 52 --json title`, not `gh issue delete`.

### Command parsing for governed tools

The governed tools are `git`, `gh`, `kubectl`, `helm`, `minikube`, `make`, `tools/board.sh` and `graphify`. For each of them the guard MUST:

- **Name the tool by its basename.** `make` and `gmake` are the same tool, and a path to either (`/opt/homebrew/bin/gmake`, `./make`) is treated like the bare name. The same holds for the other governed tools (`/usr/local/bin/kubectl` is `kubectl`).
- **Skip leading global options and their values** before it finds the subcommand, verb or target, for every governed tool. This is the only option-skipping rule. The guard knows which options take a value, in both the `--opt value` and `--opt=value` forms. A skipped option must never be able to change which program runs; an option that can is blocked, not skipped. Examples:
  - `git -C <path> log` and `git --no-pager log` match `["git", "log"]`. For the orchestrator and reviewer, the `git` global options `-c`, `--config-env` and `--exec-path` are blocked in every form (`-c <k=v>`, `-c<k=v>`, `--config-env <k=env>`, `--config-env=<k=env>`, `--exec-path`, `--exec-path=<dir>`), because they can name a program to run (`git -c core.pager=<cmd> log`, `git -c core.fsmonitor=<cmd> status`). `-C <dir>` stays allowed;
  - `make -j4 lint test` has the targets `lint` and `test`. For the data-engineer, `make` options other than `-j`/`--jobs[=N]`, `-k`, `-s` and `--output-sync[=...]` are blocked, not skipped (see the `make` rule below);
  - `kubectl -n lh-ops apply ...` and `kubectl --context x delete ...` have the verbs `apply` and `delete`;
  - `helm -n lh-x upgrade ...` has the verb `upgrade`;
  - `minikube -p dev stop` has the verb `stop`.
- **Check every `make` argument on the line**, not only the first target. For the data-engineer, `make` and `gmake` run only when every target is in the allowed list (below), so `make lint deploy` is blocked because `deploy` is not in it. A `VAR=value` argument anywhere on the line is blocked, not skipped, as is every option other than `-j`/`--jobs[=N]`, `-k`, `-s` and `--output-sync[=...]`: `-f`, `-E`/`--eval`, `-C`, or a `SHELL=` or `KUBECTL=` override could run arbitrary code.
- **Fail closed** when it can't work out the subcommand, verb or target: an unknown global option, an option whose value is missing, or no verb or target left after skipping options. For an agent with an entry such a command is blocked, in both `allow` and `deny` mode. A bare `make` with no target runs the default goal and is blocked for the data-engineer, because the guard can't tell what it runs.

### Modes

- **`allow` (orchestrator, reviewer):** every simple command in the line must match a rule. That covers each command of a chain (`&&`, `||`, `;`, `|`, newlines), command substitutions, and the scripts of `sh -c`, `bash -c` and `eval`. Anything else is blocked. #89 reuses the message-as-data parsing from #97: a single-line quoted `-m`, `--title` or `--body` value is data, so quoted text is not misread as a command in allow mode. In addition, for these agents:
  - output redirection to a file (`>`, `>>`, `tee`) is blocked, except to `/dev/null`. File writes go through Write and Edit;
  - a leading environment assignment (`FOO=bar cmd`) is blocked;
  - `cd`, `pushd` and `popd` are allowed, because they change nothing on disk.
- **`deny` (data-engineer):** a command is blocked when it matches a deny rule; everything else falls through to today's rules. For `kubectl`, `helm` and `minikube` the data-engineer entry lists the allowed read verbs, and every other verb of those three tools is denied. That matches "read-only kubectl only" in CLAUDE.md, and a new write verb is blocked by default. For `make` and `gmake` the entry is an allowlist of targets instead (see the `make` rule above and the table below), so a new cluster target is blocked by default as well. Common wrappers (`env`, `command`, `exec`, `nohup`, `timeout`, `xargs`, `sudo`, `watch`) are unwrapped. A wrapper the guard can't unwrap is blocked when it names a denied tool.
- **No entry:** agents without an entry (platform-engineer, test-engineer, future agents) keep today's rules unchanged.
- **Main session:** calls without `agent_type` keep today's rules unchanged.

### Fail closed

- If `agent_type` is set and the policy file is missing, unreadable, not valid JSON, or has an unknown version, mode or rule shape, every Bash call from a subagent is blocked, with a message naming the policy file.
- A command the guard can't parse is blocked for an agent with an entry, as for the guard's other rules.

### What each agent may run

| Agent | Mode | Rules |
|---|---|---|
| orchestrator | allow | `gh issue create`, `gh issue list`, `gh issue view`, `gh issue edit`, `gh issue comment`; `tools/board.sh add`, `tools/board.sh move`; read-only `git` (below); `graphify query`, `graphify explain`, `graphify path`, `graphify section`; `cd`, `pushd`, `popd` |
| reviewer | allow | `gh pr view`, `gh pr diff`, `gh pr checks`, `gh pr review --comment` (below); `gh issue view`; read-only `git`; `graphify query`, `graphify explain`, `graphify path`, `graphify section`; `cd`, `pushd`, `popd` |
| data-engineer | deny | `kubectl` other than `get`, `describe`, `logs`, `port-forward`, `top`, `explain`, `api-resources`, `api-versions`, `version`, `auth can-i`; `helm` other than `list`, `status`, `history`, `show`, `template`, `lint`, `version`; `minikube` other than `status`, `ip`, `profile list`, `version`; `make` or `gmake` (or a path to either) with any target outside `lint`, `test`, `lint-yaml`, `lint-python`, `lint-sql`, `lint-shell`, `lint-markdown`, `lint-links`, `lint-workflows`, `lint-lockfile`, `lint-charts`, `test-python`, `test-fixtures`, `test-charts`, `helm-template`, with no target, with a `VAR=value` argument, or with an option other than `-j`/`--jobs[=N]`, `-k`, `-s`, `--output-sync[=...]`. This blocks every `*-locked`, `*-check` (`postgres-check` and `storage-check` run helm test pods in the cluster), `smoke-*`, `secrets*`, `deploy`, `undeploy`, `bootstrap`, `cluster-*` and install target |

- **Read-only `git`:** `status`, `log`, `show`, `diff`, `blame`, `ls-files`, `ls-tree`, `ls-remote`, `rev-parse`, `rev-list`, `cat-file`, `merge-base`, `describe`, `shortlog`, `grep`, `branch --show-current`, `branch --list`, `remote -v`, `worktree list`, and `fetch` without a refspec that contains `:` (it updates only remote-tracking refs).
  - `diff`, `log` and `show` are blocked with `--output` or `--output=<file>`, because those write a file.
  - `diff`, `log` and `show` are blocked with `--ext-diff` or `--textconv`, because those run a configured external program.
  - `fetch` and `ls-remote` are blocked with `--upload-pack`, `--upload-pack=<cmd>` or `-u <cmd>`, and any `git` command is blocked with `--receive-pack` or `--receive-pack=<cmd>`, because those name a program to run.
  - The `git` global options `-c`, `--config-env` and `--exec-path` are blocked (see "Command parsing for governed tools").
  - `grep` is blocked with `-O`, `-O<pager>` or `--open-files-in-pager[=<pager>]`, because those start another program.
- **`gh pr review`:** the reviewer may run it only with `--comment` (`-c`). `--approve` (`-a`) and `--request-changes` (`-r`) are blocked, as is `gh pr review` with none of the three. The reviewer posts a verdict as a comment; approving or requesting changes stays with the user.
- **Read helpers:** the graphify read commands are allowed because the project rules tell every agent to query the graph before reading files. `graphify update` writes `graphify-out/` and is not allowed for these two agents.
- **`tools/board.sh`:** `add` and `move` are allowed for the orchestrator. `/plan` uses `add`. `move` lets it fix a board status it set wrongly. `tools/board.sh` itself only touches the board.
- **Not allowed for the orchestrator and reviewer:** `ls`, `cat`, `grep`, `find`, `python3`, `cp`, `mv`, `rm`, `make`, `kubectl`, `helm` and any `gh` subcommand not listed (for example `gh pr merge`, `gh pr create`, `gh api`). Reading files goes through the Read tool and graphify.

### Follow-ups

- **Stefan:** bring the Bash prose in `.claude/agents/orchestrator.md` and `.claude/agents/reviewer.md` in line with the table above (graphify read commands, `tools/board.sh move`, the exact read-only `git` list). Only Stefan changes those two files.
- **Orchestrator:** bring `.claude/agents/data-engineer.md` in line with the data-engineer row, in its own `agent:orchestrator` PR once the implementation issue is merged.
- **Later ADR, if wanted:** enforce Write and Edit path ownership (CLAUDE.md, "Layout and ownership") per agent. Out of scope here.

## Consequences

- The agent Bash limits become a control, not a request. This session's `python3 -c` and `cp` by the orchestrator would be blocked.
- One file holds the policy. A change to it is visible in review, labelled `needs-human-read` and shipped alone.
- The guard grows: parsing of nested shells, wrappers and redirections now also decides allow-or-block per agent. More unit tests are needed, on Python 3.9 and 3.12.
- An agent that needs a new command is blocked until the policy changes. That friction is intended. The block message names `.claude/hooks/agent_policy.json` so the main session knows what to raise.
- The agent prompts and the policy file can drift. The follow-ups above close the current gap. Later changes to either should update both in the same review round.
- Residual risks:
  - the main session has no `agent_type` and is not covered by this ADR;
  - the data-engineer deny list does not stop cluster writes made through other routes: a Python client, `curl` to the API server, or a script under `scripts/` called directly. Its access to the cluster credentials, not the guard, is the real limit;
  - the guard trusts `agent_type` from the hook input. A future Claude Code change to that field could disable the check silently. A unit test pins the expected input shape, and the fail-closed rule covers a malformed policy, not a missing field;
  - Write and Edit are not covered.

## Alternatives considered

- **Per-agent `hooks` in each agent's frontmatter.** Rejected: it spreads policy over six files, two of which only Stefan can edit, and each hook would need its own tests. A shared script called from each frontmatter would still need the agent identity, which the input already carries.
- **`permissions.deny` Bash rules in `.claude/settings.json`.** Rejected as the main control: they apply to every agent and the main session alike, can't express an allowlist, and are prefix matches on the raw line that chaining and nested shells sidestep. They stay as a backstop for secrets (ADR-0005).
- **Restricting the frontmatter `tools` field.** Not enough on its own: it can only remove Bash entirely. The orchestrator and reviewer need some Bash (`gh`, `git`).
- **Deny lists for the orchestrator and reviewer as well.** Rejected: their allowed set is small and known, and a deny list can't keep up with every tool on the host (`python3`, `cp`, `perl` and so on).
- **An allowlist for the data-engineer.** Rejected for now: its work (dbt, Dagster, `uv`, `pytest`, Python) needs a large and still growing set of commands, so a full allowlist would block legitimate work often. The risky surface is cluster writes, which the scoped deny rules cover. `make` is the exception: the targets the data-engineer needs are few and known, while a deny list of targets missed the `*-locked`, `*-check` and `secrets-log-scan` targets, so `make` gets a target allowlist.
- **Keep prose only.** Rejected: this session showed prose limits are not followed reliably.
