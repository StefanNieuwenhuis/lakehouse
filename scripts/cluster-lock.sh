#!/usr/bin/env bash
# scripts/cluster-lock.sh - owner: platform-engineer (ADR-0006, #18).
#
# Host-wide, cross-worktree, re-entrant lock for every make target that
# changes or exercises cluster state (secrets, deploy, undeploy, bootstrap,
# smoke-phase*). Read-only targets (lint, test, helm-template) never take it.
#
# Lock path
#   ${CLUSTER_LOCK_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/lakehouse/cluster.lock}
#   A fixed path in the user's cache directory, outside any checkout, so every
#   worktree of this repo on the host contends for the same lock (ADR-0006).
#   CLUSTER_LOCK_DIR overrides it (the tests use a temp dir). The path must be
#   absolute and end in ".lock". The lock is a directory created with
#   `mkdir`, which is atomic on every POSIX filesystem; flock(1) is not on
#   macOS by default. The directory holds one file, `owner`, with key=value
#   lines: holder, host, target, worktree, pid, started, started_iso, token.
#
# Usage
#   cluster-lock.sh with <target> -- <cmd> [args...]
#       Preferred form, used by mk/deploy.mk. Acquires the lock (or reuses it,
#       see re-entrancy), exports CLUSTER_LOCK_HELD, runs <cmd>, and releases
#       the lock from a trap on EXIT, INT and TERM, so it is released when
#       <cmd> fails or the run is interrupted. Exits with <cmd>'s status.
#   cluster-lock.sh acquire <target>
#       Acquires the lock for the process CLUSTER_LOCK_PID (default: the
#       caller, $PPID) and prints the token on stdout. Prints nothing when the
#       lock is already held by this run (re-entrant). The caller must export
#       CLUSTER_LOCK_HELD=<token> for nested calls and release on exit:
#           tok="$(scripts/cluster-lock.sh acquire deploy)" || exit 1
#           trap 'scripts/cluster-lock.sh release "$tok"' EXIT
#           export CLUSTER_LOCK_HELD="${tok:-$CLUSTER_LOCK_HELD}"
#   cluster-lock.sh release [<token>]
#       Releases the lock if <token> (default: $CLUSTER_LOCK_HELD) matches
#       the holder's token. An empty token is a no-op, so a nested caller that
#       got an empty token from `acquire` never releases its parent's lock.
#   cluster-lock.sh held
#       Exits 0 if $CLUSTER_LOCK_HELD is the current lock's token, else 1.
#   cluster-lock.sh status
#       Prints the current holder, or "free".
#
# Re-entrancy
#   The outermost holder exports CLUSTER_LOCK_HELD=<token>. A nested call
#   (for example `make deploy` running `make secrets` and `make bootstrap`)
#   that sees a marker equal to the lock's token runs without re-acquiring and
#   leaves the release to the outer holder. A marker that does not match the
#   current lock (left over in an environment) is ignored.
#
# Stale locks
#   A lock is taken over, with a warning, when its holder PID is no longer
#   running, when it is older than CLUSTER_LOCK_STALE_MIN minutes (default
#   30), or when it has had no `owner` file for CLUSTER_LOCK_INCOMPLETE_SEC
#   seconds (default 10; the holder died between mkdir and writing it).
#   Takeover is serialised by a second `mkdir` guard (<lock>.takeover), and
#   the holder is re-checked under the guard, so two waiters can't both take
#   over, or remove a lock that was just acquired.
#
# Waiting
#   acquire polls every CLUSTER_LOCK_POLL seconds (default 2; fractions are
#   fine) for up to CLUSTER_LOCK_TIMEOUT seconds (default 900), then fails
#   with exit code 75 and a message that names the holder.
#
# Portable bash: macOS bash 3.2 and Linux. shellcheck-clean.
set -euo pipefail

PROG="cluster-lock"
LOCK="${CLUSTER_LOCK_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/lakehouse/cluster.lock}"
GUARD="$LOCK.takeover"
OWNER_FILE="$LOCK/owner"
STALE_MIN="${CLUSTER_LOCK_STALE_MIN:-30}"
TIMEOUT="${CLUSTER_LOCK_TIMEOUT:-900}"
POLL="${CLUSTER_LOCK_POLL:-2}"
INCOMPLETE_SEC="${CLUSTER_LOCK_INCOMPLETE_SEC:-10}"
GUARD_STALE_SEC=30
EX_TIMEOUT=75

log() { echo "$PROG: $*" >&2; }
warn() { echo "$PROG: WARNING: $*" >&2; }
die() {
  echo "$PROG: ERROR: $*" >&2
  exit "${2:-1}"
}
usage() {
  sed -n '/^# Usage/,/^# Re-entrancy/p' "$0" | sed '$d; s/^# \{0,1\}//' >&2
  exit 64
}

is_uint() { case "$1" in '' | *[!0-9]*) return 1 ;; *) return 0 ;; esac; }

validate_config() {
  case "$LOCK" in
    /*.lock) ;;
    *) die "lock path must be absolute and end in .lock: '$LOCK'" ;;
  esac
  is_uint "$STALE_MIN" || die "CLUSTER_LOCK_STALE_MIN must be a whole number of minutes: '$STALE_MIN'"
  is_uint "$TIMEOUT" || die "CLUSTER_LOCK_TIMEOUT must be a whole number of seconds: '$TIMEOUT'"
  is_uint "$INCOMPLETE_SEC" || die "CLUSTER_LOCK_INCOMPLETE_SEC must be a whole number of seconds: '$INCOMPLETE_SEC'"
  case "$POLL" in '' | *[!0-9.]*) die "CLUSTER_LOCK_POLL must be a number of seconds: '$POLL'" ;; esac
}

now() { date +%s; }

# Owner fields of the current lock, set by read_owner. Empty when absent.
o_holder="" o_host="" o_target="" o_worktree="" o_pid="" o_started="" o_started_iso="" o_token=""

read_owner() {
  o_holder="" o_host="" o_target="" o_worktree="" o_pid="" o_started="" o_started_iso="" o_token=""
  [ -f "$OWNER_FILE" ] || return 1
  local key value
  while IFS='=' read -r key value; do
    case "$key" in
      holder) o_holder="$value" ;;
      host) o_host="$value" ;;
      target) o_target="$value" ;;
      worktree) o_worktree="$value" ;;
      pid) o_pid="$value" ;;
      started) o_started="$value" ;;
      started_iso) o_started_iso="$value" ;;
      token) o_token="$value" ;;
    esac
  done <"$OWNER_FILE" || true
  [ -n "$o_token" ]
}

describe_owner() {
  echo "${o_holder:-unknown} on ${o_host:-unknown}, target '${o_target:-?}', worktree ${o_worktree:-?}, pid ${o_pid:-?}, since ${o_started_iso:-?}"
}

pid_alive() {
  is_uint "$1" || return 1
  ps -p "$1" >/dev/null 2>&1
}

# Prints the reason the current (read) owner is stale, or returns 1.
stale_reason() {
  if [ -n "$o_pid" ] && ! pid_alive "$o_pid"; then
    echo "holder pid $o_pid is not running"
    return 0
  fi
  if is_uint "$o_started"; then
    local age=$(($(now) - o_started))
    if [ "$age" -ge $((STALE_MIN * 60)) ]; then
      echo "lock is $((age / 60)) min old (CLUSTER_LOCK_STALE_MIN=$STALE_MIN)"
      return 0
    fi
  fi
  return 1
}

# Removes the lock if it still belongs to $1 (a token, or "" for a lock
# without an owner file). Serialised by the takeover guard.
take_over() {
  local expected="$1" reason="$2" at
  if ! mkdir "$GUARD" 2>/dev/null; then
    at="$(cat "$GUARD/at" 2>/dev/null || true)"
    if is_uint "$at" && [ $(($(now) - at)) -ge "$GUARD_STALE_SEC" ]; then
      warn "removing takeover guard left by a crashed waiter: $GUARD"
      rm -rf "$GUARD"
    fi
    return 0
  fi
  now >"$GUARD/at"
  if [ -d "$LOCK" ]; then
    local current=""
    if read_owner; then current="$o_token"; fi
    if [ "$current" = "$expected" ]; then
      if [ -n "$expected" ]; then
        warn "taking over stale lock ($reason): $(describe_owner)"
      else
        warn "taking over incomplete lock ($reason): $LOCK"
      fi
      rm -rf "$LOCK"
    fi
  fi
  rm -rf "$GUARD"
}

worktree() { git rev-parse --show-toplevel 2>/dev/null || pwd; }

write_owner() {
  local target="$1" pid="$2" token="$3" started
  started="$(now)"
  {
    echo "holder=${USER:-$(id -un)}"
    echo "host=$(hostname 2>/dev/null || echo unknown)"
    echo "target=$target"
    echo "worktree=$(worktree)"
    echo "pid=$pid"
    echo "started=$started"
    echo "started_iso=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "token=$token"
  } >"$OWNER_FILE.tmp"
  mv "$OWNER_FILE.tmp" "$OWNER_FILE"
}

# True when CLUSTER_LOCK_HELD names the current lock.
held_by_us() {
  [ -n "${CLUSTER_LOCK_HELD:-}" ] && read_owner && [ "$o_token" = "$CLUSTER_LOCK_HELD" ]
}

# acquire_lock <target> <pid>: sets ACQUIRED_TOKEN ("" when re-entrant).
ACQUIRED_TOKEN=""
acquire_lock() {
  local target="$1" pid="$2"
  ACQUIRED_TOKEN=""
  if held_by_us; then
    log "re-entrant: '$target' reuses the lock held for '$o_target'"
    return 0
  fi
  mkdir -p "$(dirname "$LOCK")"
  local token deadline reason incomplete_since="" waited=0
  token="$(hostname 2>/dev/null || echo host):$pid:$$:$(now):$RANDOM$RANDOM"
  deadline=$((SECONDS + TIMEOUT))
  while :; do
    if mkdir "$LOCK" 2>/dev/null; then
      write_owner "$target" "$pid" "$token"
      ACQUIRED_TOKEN="$token"
      log "acquired for '$target' (pid $pid): $LOCK"
      return 0
    fi
    if read_owner; then
      incomplete_since=""
      if reason="$(stale_reason)"; then
        take_over "$o_token" "$reason"
        continue
      fi
      if [ "$waited" -eq 0 ]; then
        log "waiting up to ${TIMEOUT}s for lock held by $(describe_owner)"
        waited=1
      fi
    elif [ -d "$LOCK" ]; then
      # Locked, but no owner file yet: the holder is between mkdir and
      # write_owner, or died there.
      [ -n "$incomplete_since" ] || incomplete_since="$(now)"
      if [ $(($(now) - incomplete_since)) -ge "$INCOMPLETE_SEC" ]; then
        take_over "" "no owner file for ${INCOMPLETE_SEC}s"
        incomplete_since=""
        continue
      fi
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      if read_owner; then
        die "timed out after ${TIMEOUT}s waiting for $LOCK, held by $(describe_owner)" "$EX_TIMEOUT"
      fi
      die "timed out after ${TIMEOUT}s waiting for $LOCK (holder unknown, no owner file)" "$EX_TIMEOUT"
    fi
    sleep "$POLL"
  done
}

# release_lock <token>: 0 when released or nothing to do, 1 on mismatch.
release_lock() {
  local token="$1"
  [ -n "$token" ] || return 0
  if ! read_owner; then
    [ -d "$LOCK" ] || return 0
    warn "not releasing $LOCK: it has no owner file"
    return 1
  fi
  if [ "$o_token" != "$token" ]; then
    warn "not releasing $LOCK: held by $(describe_owner)"
    return 1
  fi
  rm -rf "$LOCK"
  log "released for '$o_target'"
}

cmd_with() {
  [ "$#" -ge 3 ] && [ "$2" = "--" ] || usage
  local target="$1"
  shift 2
  acquire_lock "$target" "$$"
  if [ -z "$ACQUIRED_TOKEN" ]; then
    # Re-entrant: the outer holder releases.
    "$@"
    return
  fi
  WITH_TOKEN="$ACQUIRED_TOKEN"
  export CLUSTER_LOCK_HELD="$WITH_TOKEN"
  trap 'release_lock "$WITH_TOKEN" || true' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  local rc=0
  "$@" || rc=$?
  exit "$rc"
}

main() {
  [ "$#" -ge 1 ] || usage
  validate_config
  local cmd="$1"
  shift
  case "$cmd" in
    with) cmd_with "$@" ;;
    acquire)
      [ "$#" -eq 1 ] || usage
      local pid="${CLUSTER_LOCK_PID:-$PPID}"
      is_uint "$pid" || die "CLUSTER_LOCK_PID must be a pid: '$pid'"
      acquire_lock "$1" "$pid"
      [ -z "$ACQUIRED_TOKEN" ] || echo "$ACQUIRED_TOKEN"
      ;;
    release)
      [ "$#" -le 1 ] || usage
      if [ "$#" -eq 1 ]; then release_lock "$1"; else release_lock "${CLUSTER_LOCK_HELD:-}"; fi
      ;;
    held) held_by_us ;;
    status)
      if read_owner; then echo "held by $(describe_owner)"; elif [ -d "$LOCK" ]; then echo "held (no owner file yet)"; else echo "free"; fi
      ;;
    -h | --help | help) usage ;;
    *) usage ;;
  esac
}

main "$@"
