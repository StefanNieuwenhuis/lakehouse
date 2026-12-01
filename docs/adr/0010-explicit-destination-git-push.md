# 0010. Require an explicit remote and destination on every `git push`

Date: 2026-12-01

## Status

Accepted. Approved by the user on 2026-12-01. It replaces the design of #88 (check a bare `git push` in the directory it runs in), which was closed as not planned, together with its unmerged PR #102. It is implemented in wave 8 by three test-engineer issues, in this order: an empty quoted word read as a separator (#112), `<(` splitting a command (#113), and the push rule itself (#114). The docs change (#111: this ADR, CLAUDE.md, `.claude/commands/implement.md`) lands before all three. #89 (ADR-0009) lands after them.

## Context

- CLAUDE.md ("Guardrails") promises that the PreToolUse guard (`.claude/hooks/block_destructive.py`) blocks pushes to `main`: an explicit refspec to `main`, `--mirror`, `--all`, and "a bare `git push` while on `main`".
- The bare-push check reads the current branch in the hook input's `cwd`. A `cd` earlier in the line or `git -C <path>` changes the directory the push really runs in. #88 reproduced both a false positive and two false negatives.
- PR #102 tried to work out the effective directory and branch. It went through four review rounds, all REQUEST CHANGES, and each round found another way to fail open:
  1. a `cd` inside a child process;
  2. zsh commands that redefine `cd`;
  3. a branch change earlier in the same line;
  4. options of "safe" git subcommands that write files or run programs (`log --output`, `fetch --upload-pack`, `GIT_EXTERNAL_DIFF`).
  The guard diff grew to about 1,200 lines. Its correctness depends on tracking every way a shell line can change the directory, the checked-out branch or the git config before the push runs.
- What a push without an explicit destination updates depends on state the guard can't see from the command text: the current branch, `push.default`, upstream tracking, and `remote.<name>.push`. The last one applies even when a source is named. The user checked this on 2026-12-01 in temporary repositories: with `remote.origin.push=refs/heads/feat:refs/heads/main`, `git push origin feat` updated `refs/heads/main` on the remote. A refspec that names only a source is therefore not safe either.
- Branch protection on `main` (PR required, `enforce_admins` true) is the real backstop. The guard is an early, local warning, not a sandbox.
- The fix for round 1 of #102 also exposed two parser bugs that are on `main` today and are unrelated to pushes: an empty quoted word (`''`) is read as a command separator, so `rm -rf '' /` is allowed, and `<(` splits its command, so `rm -rf <(true) /` is allowed.

## Decision

### The rule

For every caller (the main session and every subagent), every `git push` the guard finds in a line (each command of a chain, command substitutions, and the scripts of `sh -c`, `bash -c` and `eval`, as today) must have this shape:

`git [global options] push [options] <remote> <src>:<dst> [<src>:<dst> ...]`

- **Remote:** exactly one positional word before the refspecs. Any remote name is accepted, because the destination check is what protects `main`.
- **Refspecs:** at least one. Each refspec has an optional leading `+`, then exactly one `:`, and a non-empty `<dst>`. `<src>` may be empty (`:<dst>` deletes a remote branch).
- **Blocked destinations:** `<dst>` is blocked when it:
  - is `main`, `HEAD` or `@`;
  - ends in `/main` (covers `refs/heads/main` and `heads/main`, and also blocks a branch such as `feat/main`, which is an accepted cost);
  - contains `*`;
  - starts with `refs/` but not with `refs/heads/` or `refs/tags/`.
- **Blocked sources:** `<src>` is blocked when it contains `*`.
- **Options:** only these may appear, before or after the positionals:
  - `-u`, `--set-upstream`;
  - `--force-with-lease`, `--force-with-lease=<value>`, `--force-if-includes`;
  - `-f`, `--force`;
  - `-n`, `--dry-run`;
  - `--no-verify`.

  Any other option word blocks the push. That includes `--all`, `--branches`, `--mirror`, `--tags`, `--follow-tags`, `--delete`, `--prune`, `--repo`, `--receive-pack`, `--exec`, `-o`/`--push-option`, combined short options such as `-uf`, and `--`.
- **Global options:** a `git push` with the global option `-c` or `--config-env` is blocked, so the push line itself can't inject config. `-C <path>` is allowed: the directory no longer matters.
- **Everything else is blocked.** That includes a push with no remote, a push with a remote and no refspec, a refspec without `:`, and any push the guard can't parse (fail closed). The block message shows the allowed form, for example `git push -u origin HEAD:<branch>` and `git push --force-with-lease origin HEAD:<branch>`.

### Text only

- The push check reads only the command text. It runs no `git` command and no subprocess, reads no config, and ignores `cwd`, `cd`, `pushd` and `git -C`. The directory tracking that #88 asked for is not built.
- An explicit `<src>:<dst>` is not mapped through `remote.<name>.push`, so the config shown in Context can't redirect it.

### Tags

`--tags` and `--follow-tags` are blocked because they push refs that the command line doesn't name, which goes against the "explicit destination" principle. A tag can still be pushed by name: `git push origin refs/tags/v1:refs/tags/v1`. Today no workflow pushes tags.

### `--delete`

`--delete` takes plain ref names without `:`, so it can't meet the refspec rule. To delete a remote branch, use `git push origin :<branch>`.

### Workflow

- The documented push commands become explicit:
  - first push: `git push -u origin HEAD:<branch>`;
  - after a rebase: `git push --force-with-lease origin HEAD:<branch>`.
- CLAUDE.md ("Workflow" and "Guardrails") and `.claude/commands/implement.md` change in a docs PR that merges **before** the hook change. The explicit form already passes the current guard, so `/implement` is never blocked by its own instructions.

### Size

The push rule should stay small. The soft target is about 200 changed lines in `block_destructive.py`, tests excluded. A review that finds the change growing well past that is a signal to stop and come back to the plan, not to keep patching.

### Related parser fixes

The two parser bugs ship as separate small `needs-human-read` PRs under `.claude/hooks/`, before the push rule:

- the empty quoted word fix (commit `cf9fe8b` from PR #102 may be cherry-picked);
- the `<(` fix, re-implemented on its own.

### Residual risks (accepted)

- A git alias that runs `push` (configured beforehand, or through `-c` on a different command), a pre-push hook, a script or Makefile target that pushes, or an environment variable that runs a program (`GIT_SSH_COMMAND` and the like). The guard doesn't see through any of these.
- `--upload-pack`, `--receive-pack`, `--ext-diff` and `--textconv` on other git subcommands can run a program the guard never parses. That is the same class as running `bash ./script.sh`. For the orchestrator and reviewer, ADR-0009 blocks them. For other callers it stays a known gap, and no general block is added.
- Config set earlier in the repository (for example `remote.<name>.mirror`) is not inspected. The implementation issue includes a test in a temporary repository showing that an explicit `<src>:<dst>` push is not widened by `remote.origin.mirror=true`. If it is widened, the user is asked before the rule is changed.
- For all of these, branch protection on `main` is the backstop.

## Consequences

- The guard's push check becomes a short, purely syntactic rule, with no false negatives caused by directory or branch state, and no subprocess calls.
- Every push costs a little more typing: the remote and `HEAD:<branch>`. A blocked push is fixed by adding the destination.
- The CLAUDE.md promise changes from "a bare `git push` while on `main` is blocked" to "every `git push` must name a remote and an explicit `<src>:<dst>` destination, and `main` is never a destination". The docs PR makes this change.
- Pushing all tags, mirroring, and `--delete` are no longer possible from Claude sessions. They are done outside Claude, or this ADR is amended.
- Issue #88 and PR #102 are closed. #102's tests serve as reference only.
- #89 (ADR-0009) is rebased on top of the new rule. ADR-0009's read-only git list does not include `push`, so its allowlists are unaffected.

## Alternatives considered

- **Resolve the effective directory and branch (#88, PR #102).** Rejected: four review rounds each found a new fail-open class, and the diff reached about 1,200 lines. The approach has to model everything that can change the directory, the branch or the config before the push runs.
- **Allow a refspec that names only a source, for example `git push -u origin feat/x`.** Rejected: `remote.<name>.push` maps the destination, and the user showed `git push origin feat` updating `refs/heads/main`. Safe only with config lookups, which brings back state checks.
- **Allow `git push origin HEAD`.** Rejected: where it goes depends on the current branch, which is the original #88 problem.
- **Rely on branch protection only and drop the bare-push check.** Rejected: CLAUDE.md promises a local guard, and an early local block is cheaper than a rejected push.
- **A git pre-push hook instead of the PreToolUse guard.** Not chosen: it sees the real refs, but it is per-clone local config that a fresh clone or worktree may lack, and `--no-verify` skips it. It may be added later as a second layer.
