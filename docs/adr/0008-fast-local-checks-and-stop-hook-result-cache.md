# 0008. Fast local checks: parallel make and pytest, GNU make 4, and a Stop-hook result cache

Date: 2026-11-30

## Status

Accepted (issue #86, wave 7). Implemented by #81 (pytest-xdist), #82 (parallel `make lint` and `make test`, GNU make 4) and #83 (Stop-hook cache).

## Context

- The Stop and SubagentStop hook (`.claude/hooks/stop_checks.py`) runs `make lint` and then `make test` before every stop. One run takes about 125 s. Measured: `test-python` (serial pytest) 81 s, `test-fixtures` 18 s, `lint-charts` 14 s, `test-charts` 7 s, the other lint targets about 5 s in total.
- The suite has 264 tests and 2018 subtests. Most start shell subprocesses, so they spend their time waiting, not computing. The host has 14 cores.
- An agent often stops several times without changing a file in between. Each such stop reruns the whole suite and produces the same result.
- The sub-targets of `make lint` and `make test` are independent, but make runs them one after the other.
- `make -j` needs `--output-sync` to keep the output of parallel targets readable. That flag was added in GNU make 4.0. macOS ships `/usr/bin/make` 3.81, which does not support it.
- Cluster targets (`deploy`, `undeploy`, `bootstrap`, `secrets`, `smoke-phase*`) must stay serial and take the cluster lock. Parallelism must not reach them.
- `tests/charts/ensure_tool.sh` installs a downloaded tool straight into `.tools/bin` with `install`. Two parallel first-time fetches of the same tool can race on the same file.
- CLAUDE.md says never to weaken a check to make it pass. Skipping a check based on a stamp file is a trust question. An agent can write files, so it could forge a stamp.

## Decision

### Parallel pytest

- Add `pytest-xdist` as a pinned dev dependency in `pyproject.toml` and `uv.lock` (ADR-0003 already covers pinned Python tools).
- `make test-python` runs `pytest -n auto`.
- Tests that share state on disk use per-test paths (`tmp_path`). The cluster-lock and `ensure_tool` tests already do this. A test that cannot be isolated is grouped onto one worker with `xdist_group`, with a comment that says why. It is never deleted.

### Parallel make, GNU make 4 or later

- The repository requires GNU make 4.0 or later. A check target fails on an older make with a clear message and an install hint (`brew install make`, then use `gmake` or put Homebrew's `gnubin` on `PATH`).
- `make lint` and `make test` run their sub-targets through `$(MAKE) -j --output-sync=target <sub-targets>`. Parallelism is scoped to these two targets. It is not set globally through `MAKEFLAGS`, so cluster targets stay serial.
- Tool downloads are safe under parallel runs. `ensure_tool.sh` installs to a temporary file in the target directory and then renames it into place (atomic `mv`). Or the parent target fetches every tool before the fan-out.
- CI uses the same make targets, so it needs GNU make 4 as well. The Ubuntu runners ship it.

### Stop-hook result cache

- The hook runs `make -j lint test` in one call, with the same GNU make 4 requirement.
- After both targets pass, the hook writes a stamp to the worktree's own git directory, at `$(git rev-parse --git-dir)/stop-checks.stamp`. The stamp is not in the working tree, and each worktree has its own.
- Only the hook writes or removes the stamp. Agents never create, copy, edit or delete it by hand; doing so counts as weakening a check. The fixed path lets a later PreToolUse guard block writes to it.
- The stamp key is a hash of:
  - `HEAD`;
  - the output of `git status --porcelain`;
  - a hash of the tracked diff, staged and unstaged, taken with `git diff --binary` so that edits to binary files change the key;
  - a hash of the contents of untracked files that are not ignored.
- On the next stop, the hook computes the key again. If it matches the stamp, the hook skips `make` and says so on stderr. On any mismatch, or if the key cannot be computed, it runs the full checks.
- A failed or timed-out run never writes a stamp. It also removes any old stamp.
- `STOP_CHECKS_NO_CACHE=1` forces a full run.
- CI runs the full checks on every PR. It is the backstop, and it never uses the cache.
- The backstop holds only if the CI `test` and `hook-test` jobs are required status checks on `main`. Today branch protection on `main` requires only `lint` and `helm-template`. Making `test` and `hook-test` required is a precondition for #83 landing. The user sets it.

## Consequences

- A Stop hook run on an unchanged tree takes seconds, not about 125 s. A full run should drop well below the current time. The new run time is measured in #81 and #82.
- Contributors need GNU make 4 or later locally. On macOS that is an extra install, and the error message says how.
- Parallel output is grouped per target, so a failure is still readable. The order of targets in the log can change from run to run.
- Residual risk: the key leaves out ignored files (`.tools/`, `.env*`, caches), tool versions outside the repo and the environment. A change to only those does not trigger a rerun. `STOP_CHECKS_NO_CACHE=1` and CI cover this.
- Residual risk: an agent could write a matching stamp to skip the hook. This does not change what CI enforces before merge. A stamp in the git dir also makes it less likely that a stamp is written or committed by accident.
- A flaky test that fails only under `-n auto` must be isolated or grouped. It must not be removed.

## Alternatives considered

- **No cache, parallelism only:** keeps the hook simple, but every stop on an unchanged tree still costs a full run. Rejected because repeated stops are common.
- **A key based only on `HEAD`:** misses uncommitted edits, so the hook would skip checks on changed code. Rejected.
- **Stamp in the working tree or in `~/.cache`:** the working tree risks a commit by accident. A shared cache directory mixes worktrees. Rejected in favour of the per-worktree git dir.
- **Signed stamps (HMAC with a key the agent cannot read):** stronger against forgery, but the key would have to live somewhere the agent cannot read, which adds secret handling to a local speed-up. CI already enforces the checks. Rejected for now.
- **Global `MAKEFLAGS += -j`:** simpler, but it would also parallelise the cluster targets. Rejected.
- **Plain `-j` without `--output-sync`, supporting make 3.81:** mixes the output of parallel targets and makes failures hard to read. Rejected.
- **Only run the tests affected by the change (e.g. pytest-testmon):** more moving parts and harder to trust. It can be considered later if full runs are still slow.
