#!/usr/bin/env python3
"""Stop / SubagentStop hook: run `make -j lint test` before Claude finishes.

Both targets run in one `make` call, in parallel. If either target fails, the hook
exits 2, so Claude (or the subagent) has to keep working and fix the failure. To
avoid an endless loop, a second consecutive block (stop_hook_active=true) lets it
stop, but shows a visible warning so it can't quietly claim the work is done.
The checks run in the session's cwd, so a git worktree gets checked rather than
the main checkout.

This hook fails open, loudly: an internal error (malformed input, a crash, `make`
missing) prints a warning naming the hook on stderr and exits 1, which does not
block. A real `make lint` or `make test` failure, a timeout included, still exits 2.

The repository needs GNU make 4 or later (ADR-0008). On make 3.81 the `check-make`
prerequisite of `lint` and `test` fails with an install hint (#82), and the hook
passes that message on as a normal failure (exit 2).

Result cache (ADR-0008, #83): after a passing run the hook writes a stamp to the
worktree's own git dir, `$(git rev-parse --git-dir)/stop-checks.stamp`. Its key is
a SHA-256 over HEAD, `git status --porcelain`, the staged and the unstaged diff
(`git diff --binary`, so binary edits change the key) and the paths and contents
of untracked files that are not ignored. If the next stop computes the same key,
the hook skips `make` and says so on stderr. On a mismatch, or if the key cannot
be computed, it runs the full checks. Every run removes the stamp before `make`
starts, so a failed, timed-out or crashed run leaves no stamp. If the stamp
cannot be removed, the hook warns and still runs the checks. After a pass it
computes the key again and writes the stamp only if the key did not change during
the run. A stamp that cannot be written gives a warning; the checks still passed.
`STOP_CHECKS_NO_CACHE=1` forces a full run. Ignored files, tools outside the repo
and the environment are not in the key; CI runs the full checks on every PR and
never uses this cache.

Only this hook writes or removes the stamp. Creating, copying, editing or
deleting it by hand counts as weakening a check (ADR-0008).

Runtime: the system python3 (3.9 on macOS), standard library only.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile

HOOK = ".claude/hooks/stop_checks.py (Stop/SubagentStop)"
MAKE_CMD = ("make", "-j", "lint", "test")
MAKE_TIMEOUT = 600
GIT_TIMEOUT = 60
STAMP_NAME = "stop-checks.stamp"
# Bump when the key's inputs change, so an older stamp can never match.
KEY_VERSION = b"stop-checks-key-v1"
NO_CACHE_ENV = "STOP_CHECKS_NO_CACHE"
GIT_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def warn(message):
    print(f"{HOOK}: warning: {message}", file=sys.stderr)


def project_root(cwd):
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"git rev-parse failed ({exc}); using {cwd} as the project root")
        return cwd
    return top or cwd


def run_checks(root):
    """Run `make -j lint test` once. Return None if it passes, else a failure report."""
    label = " ".join(MAKE_CMD)
    try:
        proc = subprocess.run(
            list(MAKE_CMD),
            cwd=root,
            capture_output=True,
            text=True,
            timeout=MAKE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return f"## {label} (timed out after {exc.timeout}s)"
    if proc.returncode == 0:
        return None
    out = (proc.stdout + proc.stderr).strip()[-3000:]
    return f"## {label} (exit {proc.returncode})\n{out}"


def git(root, *args):
    """Run a read-only git command in `root`; return its stdout as bytes."""
    # No optional locks: `git status` must not take index.lock from under the user.
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        ["git", "-C", root, *args],
        capture_output=True,
        timeout=GIT_TIMEOUT,
        check=True,
        env=env,
    ).stdout


def stamp_path(root):
    """The stamp in this worktree's own git dir (each worktree has its own)."""
    git_dir = git(root, "rev-parse", "--absolute-git-dir").decode().strip()
    if not git_dir:
        raise ValueError("git rev-parse --absolute-git-dir printed nothing")
    return os.path.join(git_dir, STAMP_NAME)


def untracked_entry(root, rel):
    """Hash one untracked path: a file's contents, a symlink's target, or a dir."""
    path = os.path.join(root, os.fsdecode(rel))
    if os.path.islink(path):
        return b"link\0" + os.fsencode(os.readlink(path))
    if os.path.isdir(path):  # a nested repository, listed as `dir/`
        return b"dir"
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return b"file\0" + digest.hexdigest().encode()


def tree_key(root):
    """The cache key of the worktree at `root`. Raises if it cannot be computed."""
    diff = ("diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv")
    parts = [
        (b"head", git(root, "rev-parse", "--verify", "HEAD")),
        (b"status", git(root, "status", "--porcelain")),
        (b"staged", git(root, *diff, "--cached")),
        (b"unstaged", git(root, *diff)),
    ]
    listing = git(root, "ls-files", "-z", "--others", "--exclude-standard")
    for rel in sorted(p for p in listing.split(b"\0") if p):
        parts.append((b"untracked\0" + rel, untracked_entry(root, rel)))
    key = hashlib.sha256(KEY_VERSION)
    for name, value in parts:
        # Length-prefix every field, so two different inputs never hash the same bytes.
        for field in (name, value):
            key.update(len(field).to_bytes(8, "big"))
            key.update(field)
    return key.hexdigest()


def read_stamp(path):
    try:
        with open(path, encoding="ascii") as fh:
            return fh.read().strip()
    except (OSError, ValueError):
        return None


def remove_stamp(path):
    """Remove the stamp. Return True if it is gone, False (with a warning) if not."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        # Never let this stop the checks: warn, and run them anyway.
        warn(f"cannot remove the result-cache stamp {path} ({exc})")
        return False
    return True


def write_stamp(path, key):
    """Write the stamp atomically: a temp file in the git dir, then a rename."""
    fd, tmp = tempfile.mkstemp(prefix=STAMP_NAME + ".", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(key + "\n")
        os.replace(tmp, path)
    except BaseException:
        remove_stamp(tmp)
        raise


def cache_disabled():
    return os.environ.get(NO_CACHE_ENV, "") not in ("", "0")


def save_stamp(root, path, key):
    """After a pass: stamp `key` only if the tree still has it, and never fail."""
    try:
        after = tree_key(root)
    except GIT_ERRORS as exc:
        warn(f"the checks passed; cannot recompute the key ({exc}), so no stamp")
        return
    if after != key:
        # Files changed while make ran: the pass may not cover the current tree.
        print(
            f"{HOOK}: the checks passed, but the tree changed during the run; "
            "no stamp written, so the next stop runs the full checks.",
            file=sys.stderr,
        )
        return
    try:
        write_stamp(path, key)
    except OSError as exc:
        warn(f"the checks passed, but the stamp {path} could not be written ({exc})")


def cache_state(root):
    """Return (stamp path, key). Either is None when the cache cannot be used."""
    try:
        path = stamp_path(root)
    except GIT_ERRORS as exc:
        warn(f"no git dir for the result cache ({exc}); running the full checks")
        return None, None
    if cache_disabled():
        print(
            f"{HOOK}: {NO_CACHE_ENV} is set; running the full checks.", file=sys.stderr
        )
    try:
        return path, tree_key(root)
    except GIT_ERRORS as exc:
        warn(f"cannot compute the result-cache key ({exc}); running the full checks")
        return path, None


def read_input(stream):
    data = json.loads(stream.read())
    if not isinstance(data, dict):
        raise TypeError("the hook input is not a JSON object")
    return data


def main():
    """Run the checks. Return the exit code: 0 to let Claude stop, 2 to block."""
    data = read_input(sys.stdin)
    cwd = data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    root = project_root(cwd)
    if not os.path.isfile(os.path.join(root, "Makefile")):
        return 0

    path, key = cache_state(root)
    if path and key and not cache_disabled() and read_stamp(path) == key:
        print(
            f"{HOOK}: the tree is unchanged since the last passing run "
            f"(stamp {path}); skipping `{' '.join(MAKE_CMD)}`. "
            f"Set {NO_CACHE_ENV}=1 to force a full run.",
            file=sys.stderr,
        )
        return 0
    if path:
        # Before make starts: a failed, timed-out or crashed run leaves no stamp.
        remove_stamp(path)

    report = run_checks(root)
    if report is None:
        if path and key:
            save_stamp(root, path, key)
        return 0

    if data.get("stop_hook_active"):
        message = "make lint/test are STILL FAILING. The work is not done:\n" + report
        print(json.dumps({"systemMessage": message}))
        return 0
    print(
        "You can't finish while checks are failing. "
        "Fix them, or explain why they can't pass:\n\n" + report,
        file=sys.stderr,
    )
    return 2


def entrypoint():
    """Run main(). Internal errors exit 1 (non-blocking) with a warning on stderr."""
    try:
        code = main()
    except Exception as exc:
        warn(
            f"internal error, make lint/test did not run ({type(exc).__name__}: "
            f"{exc}). The work is NOT verified; run `make lint` and `make test`."
        )
        raise SystemExit(1) from exc
    sys.exit(code)


if __name__ == "__main__":
    entrypoint()
