#!/usr/bin/env python3
"""PreToolUse hook for Bash: block destructive and secret-leaking commands.

It blocks these destructive commands (exit 2, with the reason on stderr):
  - kubectl delete ns/namespace/namespaces
  - helm uninstall/delete/del/un, unless every namespace flag (-n, -n=, --namespace,
    --namespace=) fully matches ^lh-[a-z]+$ (ADR-0006); a missing namespace is blocked
  - minikube delete, unless the profile (-p, -p=, --profile, --profile=) is `spike`;
    --all and --purge are always blocked, because they reach beyond one profile
  - git push to main (origin main, HEAD:main, refs/heads/main, --mirror, or a bare push
    while on main). A bare push is checked in the directory it runs in (issue #88):
    the hook input's cwd, then each preceding cd, chdir or pushd in the same line,
    then each `git -C <path>` in order. When that directory cannot be resolved (cd -,
    cd with no argument, popd, a variable, a substitution, a missing path, a cd inside
    a shell keyword such as if or while, source, --git-dir or --work-tree), a bare
    push is blocked: name the remote and branch instead
  - rm with both -r and -f on a path outside the repo, or on the repo root itself

It also blocks commands that would print credentials into the transcript (issue #15,
ADR-0005). This is the primary guard; `permissions.deny` in .claude/settings.json is
only a prefix-match backstop:
  - kubectl get/describe/edit of secrets in any form (secret, secrets, secret/x,
    secrets/x, lists such as cm,secrets), with flags in any order; `kubectl get
    secrets` without -o too, so agents use `make secrets-verify` instead
  - kubectl get --raw paths containing /secrets, and kubectl create secret
  - kubectl get all with -o/--output yaml, json, jsonpath*, go-template* or
    custom-columns*
  - kubectl exec ... -- env or printenv, or any argument naming /proc/ and environ;
    the command after `--` is checked by every rule here as well
  - helm get values, helm get all and helm get manifest
  - any argument or redirection naming a .env* file, a path under ~/.config/sops/
    or ~/.config/lakehouse/, or minikube's host-side copy under ~/.minikube/files/
    (the etcd encryption config), with ~ and $HOME expanded. Exceptions: ls, test,
    [, stat and git check-ignore
  - sops, except `sops --version` and `sops --help`
  - age -d and age --decrypt

`make` targets are not inspected, by design: `make secrets` is the one decryption
path and the hook only sees `make secrets`. The path rule is deliberately strict: a
heredoc or quoted message that names a .env* file or ~/.config/lakehouse/ is blocked
too, so write such text to a file and pass it with -F or --body-file.

The rules apply to every simple command in a chained line (&&, ||, ;, |, &, newline,
parentheses), after stripping leading VAR=value assignments and wrappers such as
env and sudo. The script of `sh -c`, `bash -c` and `eval` is checked the same way.

Message data (issue #52). A quoted argument is one word, not a command, so a
single-line `git commit -m "..."` or `gh issue|pr create|comment|edit --title/--body
"..."` may mention a guarded command. Single-quoted text is inert; `$(...)` and
backticks in double-quoted text are still checked as commands. The rule is narrow:
  - in `git commit` and `gh issue|pr create|comment|edit`, an argument with a newline
    in it is not data: it is checked as a command line
  - any other `gh` subcommand (extensions, aliases, which may run shell) gets no data
    rule: every argument, and every flag value, is checked as a command line
  - heredocs stay checked as commands; long text goes through -F or --body-file
  - the secret-path rule still applies to message text, word by word
If the line cannot be parsed (an unterminated quote), quotes protect nothing: the
line is checked once split on separators and once split on quotes as well.

This hook fails closed: any internal error, malformed or empty input included, prints
a short message on stderr and exits 2, so the command is blocked.

Runtime: the system python3 (3.9 on macOS), standard library only.
"""

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys

HOOK = ".claude/hooks/block_destructive.py"
PUNCTUATION = ";&|\n()<>"
SEPARATORS = ";&|\n()"
WRAPPERS = {"sudo", "env", "time", "command", "exec", "nohup"}
WRAPPER_FLAGS = {
    "env": (
        {"-i", "-0", "--ignore-environment", "--null"},
        {"-u", "--unset", "-C", "--chdir"},
    ),
    "sudo": (
        {
            "-n",
            "-E",
            "-H",
            "-S",
            "-b",
            "-k",
            "-K",
            "--non-interactive",
            "--preserve-env",
        },
        {
            "-u",
            "-g",
            "-h",
            "-p",
            "-C",
            "--user",
            "--group",
            "--host",
            "--prompt",
            "--close-from",
        },
    ),
    "time": ({"-p"}, set()),
    "command": ({"-p", "-v", "-V"}, set()),
    "exec": ({"-c", "-l"}, {"-a"}),
    "nohup": (set(), set()),
}
ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HELM_UNINSTALL = {"uninstall", "delete", "del", "un"}
HELM_NAMESPACE = re.compile(r"lh-[a-z]+")
MINIKUBE_DELETABLE_PROFILES = {"spike"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
MAX_DEPTH = 5

# Effective directory of a bare git push (issue #88).
UNKNOWN = None  # a directory the guard cannot resolve
DIR_CHANGERS = {"cd", "chdir", "pushd", "popd"}
SOURCERS = {"source", "."}
# Shell reserved words. One at the start of a command is skipped, so the command
# after it is checked; it also makes any later cd unresolvable, since the guard
# does not follow if/while/for control flow.
RESERVED_WORDS = {
    "!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while",
    "until", "for", "select", "case", "esac", "function", "coproc",
}  # fmt: skip
KEYWORD = "<keyword>"  # pseudo-operator: a reserved word started a command
OPERATORS = re.compile(r"&&|\|\||;;&|;;|;&|\|&|[;&|\n()]")
PIPES = {"|", "|&"}
CD_FLAGS = re.compile(r"-[LPeqs@]+")
# Wrappers that run the command in a child process: a cd, eval or source behind
# them cannot move this shell. Only `command`, `time` and `builtin` (and leading
# assignments) keep a builtin in this shell.
CHILD_WRAPPERS = {"env", "sudo", "nohup", "exec"}
# Commands that can make a later cd not the builtin (a function, alias, a
# disabled builtin, a shell option or a trap); after one, every cd in the line is
# unresolvable. bash and zsh forms both, since the session shell may be either.
SHELL_REDEFINERS = {
    "alias", "unalias", "enable", "disable", "shopt", "setopt", "unsetopt",
    "trap", "functions", "zmodload", "autoload", "typeset", "declare", "local",
    "export", "readonly", "hash", "set", "unset", "unfunction",
}  # fmt: skip
# The only commands that may run before a cd without making it unresolvable: they
# cannot redefine cd, change HOME or CDPATH, or repoint a directory or symlink.
# Any other command (ln -sfn, mv, a script, ...) taints every later cd in the line.
SAFE_BEFORE_CD = DIR_CHANGERS | {
    "true", "false", ":", "echo", "printf", "pwd", "ls", "test", "[", "cat",
    "git", "gh", "command", "time", "builtin",
}  # fmt: skip
# git subcommands that cannot repoint a directory (no worktree, no aliases).
SAFE_GIT_BEFORE_CD = {
    "status", "log", "diff", "show", "rev-parse", "branch", "fetch", "add",
    "commit", "push", "pull", "remote", "stash",
}  # fmt: skip
# Assignments that change where a later cd goes: `~`, CDPATH and zsh's cdpath.
CD_ENV = {"HOME", "CDPATH", "cdpath", "PWD", "OLDPWD"}
# zsh: `name[key]=value`, for example `functions[cd]=true`.
SUBSCRIPT_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\[[^]]*\]\+?=")

# Secret-leak rules (issue #15).
SECRET_KINDS = {"secret", "secrets"}
KUBECTL_VERBS = {"get", "describe", "edit", "create", "exec"}
KUBECTL_READ_VERBS = {"get", "describe", "edit"}
# Flags that take a value, so the value is not taken for a verb or resource.
KUBECTL_VALUE_FLAGS = {
    "-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user",
    "-s", "--server", "--token", "--as", "--as-group", "--as-uid",
    "--request-timeout", "-o", "--output", "-l", "--selector", "-c", "--container",
    "-f", "--filename", "--field-selector", "--sort-by", "--template", "--raw",
    "-L", "--label-columns", "--chunk-size", "--cache-dir", "--certificate-authority",
    "--client-certificate", "--client-key", "--tls-server-name", "-v", "--v",
    "--subresource",
}  # fmt: skip
KUBECTL_DUMP_OUTPUT = re.compile(r"(yaml|json|go-template|custom-columns)")
ENV_DUMPERS = {"env", "printenv"}
HELM_VALUE_FLAGS = {
    "-n", "--namespace", "--kube-context", "--kubeconfig", "--kube-apiserver",
    "--kube-token", "--kube-as-user", "--kube-as-group", "--kube-ca-file",
    "--registry-config", "--repository-cache", "--repository-config",
    "--burst-limit", "--qps", "--revision", "-o", "--output", "--template",
}  # fmt: skip
HELM_GET_SECRET = {"values", "all", "manifest"}
PATH_EXEMPT = {"ls", "test", "[", "stat"}
SECRET_DIR = re.compile(r"(^|/)\.config/(sops|lakehouse)(/|$)")
MINIKUBE_FILES = re.compile(
    r"(^|/)\.minikube/files(/|$)|^\$\{?MINIKUBE_HOME\}?/files(/|$)"
)
REDIRECTION = re.compile(r"^[0-9&]*[<>]+[&|]?")
ENV_FILE_SAMPLES = (".env", ".env.dev", ".env.dev.sops")
SOPS_ALLOWED = {"--version", "--help"}
USE_SECRETS_VERIFY = "Check Secrets with `make secrets-verify` (digests only)."

# Message data rule (issue #52).
QUOTES = "'\""
GIT_GLOBAL_VALUE_FLAGS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
GH_GLOBAL_VALUE_FLAGS = {"-R", "--repo"}
GH_DATA_COMMANDS = {
    (group, verb) for group in ("issue", "pr") for verb in ("create", "comment", "edit")
}


class Blocked(Exception):
    """Raised by a check when a command must be blocked."""


def block(reason):
    raise Blocked(reason)


def warn(message):
    print(f"{HOOK}: warning: {message}", file=sys.stderr)


def tokenize(command):
    """Split a shell line into tokens, keeping separators as their own tokens."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError as exc:
        # Unbalanced quotes, for example an apostrophe in an unquoted heredoc body.
        # Fall back to splitting on separators and whitespace, so a chained command
        # is still checked part by part.
        warn(f"could not parse the command as shell ({exc}); using a plain split")
        plain = re.findall(r"[;&|\n()<>]+|[^\s;&|()<>]+", command)
        # Quotes protect nothing in a line that does not parse (issue #52): check it
        # a second time with every quote as a command boundary, so the text after
        # an unterminated quote is checked as a command, not passed as data.
        by_quote = re.findall(r"['\"]+|[;&|\n()<>]+|[^\s;&|()<>'\"]+", command)
        return plain + [";"] + [";" if t[0] in QUOTES else t for t in by_quote]


def backtick_end(command, start):
    i = start
    while i < len(command):
        if command[i] == "\\":
            i += 2
        elif command[i] == "`":
            return i
        else:
            i += 1
    block("an executable substitution cannot be inspected.")


def substitution_end(command, start):
    """Find the closing parenthesis of a $() command, respecting its own quotes."""
    depth, quote, i = 1, None, start
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if ch == quote:
            quote = None
        elif quote is None and ch in "'\"":
            quote = ch
        elif quote != "'":
            if ch == "`":
                i = backtick_end(command, i + 1)
            elif command.startswith("$(", i):
                i = substitution_end(command, i + 2)
            elif quote is None and ch == "(":
                depth += 1
            elif quote is None and ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    block("an executable substitution cannot be inspected.")


def check_substitutions(command, ctx, depth, dirs=None, track=True, tainted=False):
    """Inspect executable substitutions without interpreting single-quoted text."""
    quote, i = None, 0
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if ch == quote:
            quote = None
        elif quote is None and ch in "'\"":
            quote = ch
        elif quote != "'":
            if command.startswith("$(", i):
                end = substitution_end(command, i + 2)
                check_line(command[i + 2 : end], ctx, depth + 1, dirs, track, tainted)
                i = end
            elif ch == "`":
                end = backtick_end(command, i + 1)
                check_line(command[i + 1 : end], ctx, depth + 1, dirs, track, tainted)
                i = end
        i += 1


def env_chdir(flag, nxt):
    """Return the directory an `env -C`/`--chdir` option names, or None."""
    if flag in ("-C", "--chdir"):
        return nxt
    if flag.startswith("--chdir="):
        return flag.split("=", 1)[1]
    if flag.startswith("-C"):
        return flag[2:]
    return None


class Cmd(list):
    """A simple command's words; `in_shell` is False when a wrapper runs it in a
    child process (env, sudo, nohup, exec, or a wrapper called by path)."""

    in_shell = True


def in_this_shell(c):
    """True when c[0] runs as a builtin of this shell, so a cd in it lasts."""
    return getattr(c, "in_shell", True) and "/" not in c[0]


def unwrap_command(command):
    """Skip assignments and supported wrapper options before finding the executable.

    `env -C <dir> git ...` runs git in <dir>, so it is returned as
    `git -C <dir> ...` (issue #88). The result is a Cmd, whose `in_shell` records
    whether a wrapper moved the command into a child process.
    """
    c, chdirs, child = command, [], False
    while c:
        if ENV_ASSIGNMENT.match(c[0]):
            c = c[1:]
            continue
        wrapper = os.path.basename(c[0])
        if wrapper not in WRAPPERS:
            break
        child = child or wrapper in CHILD_WRAPPERS or "/" in c[0]
        switches, values = WRAPPER_FLAGS[wrapper]
        i = 1
        while i < len(c) and c[i].startswith("-") and c[i] != "-":
            flag = c[i]
            if flag == "--":
                i += 1
                break
            if wrapper == "env":
                chdir = env_chdir(flag, c[i + 1] if i + 1 < len(c) else None)
                if chdir is not None:
                    chdirs.append(chdir)
            if flag in switches:
                i += 1
            elif flag in values:
                i += 2
            elif any(
                flag.startswith(name + "=") for name in values if name.startswith("--")
            ) or any(flag.startswith(name) for name in values if len(name) == 2):
                i += 1
            else:
                block(f"unsupported {wrapper} option {flag!r} cannot be inspected.")
        if i > len(c):
            block(f"missing value for a {wrapper} option.")
        check_secret_paths(wrapper, c[1:i])
        c = c[i:]
    if chdirs and c and os.path.basename(c[0]) == "git":
        c = c[:1] + [w for d in chdirs for w in ("-C", d)] + c[1:]
    c = Cmd(c)
    c.in_shell = not child
    return c


def assigns_cd_env(c):
    """True when a command's leading assignments may change where a later cd goes:
    an assignment-only command, a subscript assignment, or HOME/CDPATH/PWD."""
    n = 0
    while n < len(c) and (
        ENV_ASSIGNMENT.match(c[n]) or SUBSCRIPT_ASSIGNMENT.match(c[n])
    ):
        if SUBSCRIPT_ASSIGNMENT.match(c[n]) or c[n].split("=")[0].rstrip("+") in CD_ENV:
            return True
        n += 1
    return n > 0 and n == len(c)


def taints_cd(c):
    """True when command c may make a later cd in the line go somewhere else."""
    prog = os.path.basename(c[0])
    if prog in SHELL_REDEFINERS or prog not in SAFE_BEFORE_CD or "/" in c[0]:
        return True
    if not getattr(c, "in_shell", True):
        return True
    if prog in ("command", "time", "builtin"):
        return len(c) > 1 and taints_cd(Cmd(c[1:]))
    if prog == "git":
        return git_subcommand(c[1:]) not in SAFE_GIT_BEFORE_CD or any(
            a == "-c" or a.startswith("--config-env") for a in c[1:]
        )
    return False


def split_commands(command):
    """Split a shell line into simple commands and the operators between them.

    A simple command is a token list; an operator is a string (&&, ||, ;, |, &,
    newline, a parenthesis, ...). A shell reserved word at the start of a command is
    dropped and recorded as the pseudo-operator KEYWORD.
    """
    items, cur = [], []

    def flush(c):
        while c and c[0] in RESERVED_WORDS:
            items.append(KEYWORD)
            c = c[1:]
        if assigns_cd_env(c):
            items.append(KEYWORD)  # later cds may go elsewhere (issue #88)
        unwrapped = unwrap_command(c)
        if unwrapped:
            items.append(unwrapped)

    for tok in tokenize(command):
        # An empty quoted word ('') is a word, not a separator.
        if tok and set(tok) <= set(SEPARATORS):
            flush(cur)
            cur = []
            items.extend(OPERATORS.findall(tok))
        else:
            cur.append(tok)
    flush(cur)
    return items


def flag_values(args, *names):
    """Return every value given for the flags in names, as `-x v` or `-x=v`.

    A flag with no value after it yields an empty string.
    """
    values = []
    for i, a in enumerate(args):
        for n in names:
            if a == n:
                values.append(args[i + 1] if i + 1 < len(args) else "")
            elif a.startswith(n + "="):
                values.append(a.split("=", 1)[1])
    return values


def check_kubectl(args):
    if "delete" not in args:
        return
    rest = args[args.index("delete") + 1 :]
    for a in rest:
        kinds = a.split("/")[0].split(",")
        if any(k in {"ns", "namespace", "namespaces"} for k in kinds):
            block(
                "`kubectl delete namespace` is not allowed. "
                "Ask the user to run it themselves if it's really intended."
            )


def check_helm(args):
    if not any(a in HELM_UNINSTALL for a in args):
        return
    namespaces = flag_values(args, "-n", "--namespace")
    bad = [ns for ns in namespaces if not HELM_NAMESPACE.fullmatch(ns)]
    if not namespaces or bad:
        got = ", ".join(repr(ns) for ns in bad) if bad else "no namespace flag"
        block(
            "`helm uninstall` is only allowed in an `lh-<layer>` namespace "
            f"(must fully match ^lh-[a-z]+$; got: {got}). "
            "Pass it explicitly, for example `-n lh-storage`, or ask the user."
        )


def check_minikube(args):
    if "delete" not in args:
        return
    if any(a == "--all" or a.startswith("--all=") for a in args):
        block(
            "`minikube delete --all` is not allowed: it deletes every profile, "
            "including `dev`. Ask the user to run it themselves."
        )
    if any(a == "--purge" or a.startswith("--purge=") for a in args):
        block(
            "`minikube delete --purge` is not allowed: it removes ~/.minikube, "
            "which every profile uses. Ask the user to run it themselves."
        )
    profiles = flag_values(args, "-p", "--profile")
    if not profiles or any(p not in MINIKUBE_DELETABLE_PROFILES for p in profiles):
        got = ", ".join(repr(p) for p in profiles) if profiles else "no profile flag"
        block(
            "`minikube delete` is only allowed for profile `spike` "
            f"(`-p spike`; got: {got}). The `dev` cluster must not be deleted. "
            "Ask the user to run it themselves if it's really intended."
        )


# --- Secret-leak rules (issue #15, ADR-0005) ---------------------------------


def positionals(args, value_flags):
    """Return the arguments that are not flags or the values of value_flags."""
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in value_flags:
            skip = True
        elif not a.startswith("-") or a == "-":
            out.append(a)
    return out


def split_dashdash(args):
    if "--" in args:
        i = args.index("--")
        return args[:i], args[i + 1 :]
    return args, []


def names_secret(resource):
    """True for secret, secrets, secret/x, secrets.v1, or lists such as cm,secrets."""
    kinds = resource.split("/")[0].split(",")
    return any(k.lower().split(".")[0] in SECRET_KINDS for k in kinds)


def output_formats(args):
    values = flag_values(args, "-o", "--output")
    for a in args:
        if a.startswith("-o") and len(a) > 2 and not a.startswith("--"):
            values.append(a[2:].lstrip("="))
    return values


def check_kubectl_secrets(args, ctx, depth):
    head, tail = split_dashdash(args)
    if any("/secrets" in r for r in flag_values(head, "--raw")):
        block(
            "`kubectl get --raw` on a /secrets path would print Secret values. "
            + USE_SECRETS_VERIFY
        )
    pos = positionals(head, KUBECTL_VALUE_FLAGS)
    verbs = [i for i, p in enumerate(pos) if p in KUBECTL_VERBS]
    if not verbs:
        return
    verb, resources = pos[verbs[0]], pos[verbs[0] + 1 :]
    if verb != "exec":
        resources += tail
    if verb in KUBECTL_READ_VERBS and any(names_secret(r) for r in resources):
        block(
            f"`kubectl {verb}` on Secrets is not allowed, with or without -o, "
            "because it can print credentials. " + USE_SECRETS_VERIFY
        )
    if verb == "create" and resources and names_secret(resources[0]):
        block(
            "`kubectl create secret` is not allowed: it puts credentials on the "
            "command line. Secrets come only from `make secrets`."
        )
    if verb == "get" and any("all" in r.split("/")[0].split(",") for r in resources):
        dumps = [
            f for f in output_formats(head) if KUBECTL_DUMP_OUTPUT.match(f) or not f
        ]
        if dumps:
            block(
                f"`kubectl get all -o {dumps[0]}` is not allowed: it dumps full "
                "objects. Name the resource kinds you need instead."
            )
    if verb == "exec":
        check_exec_env(args, tail)
        if tail:
            # Runs in the pod: a cd there does not move a push on this host.
            check_line(shlex.join(tail), ctx, depth + 1, track=False)


def check_exec_env(args, tail):
    if any("/proc/" in a and "environ" in a for a in args):
        block("Reading /proc/*/environ is not allowed: it prints the environment.")
    words = [w for t in tail for w in tokenize(t)]
    if any(os.path.basename(w) in ENV_DUMPERS for w in words):
        block(
            "`kubectl exec ... -- env` or `printenv` is not allowed: pod "
            "environments hold credentials. " + USE_SECRETS_VERIFY
        )


def check_helm_get(args):
    pos = positionals(args, HELM_VALUE_FLAGS)
    for i, p in enumerate(pos[:-1]):
        if p == "get" and pos[i + 1] in HELM_GET_SECRET:
            block(
                f"`helm get {pos[i + 1]}` is not allowed: it prints rendered values, "
                "which can hold credentials. Use `helm template` from the repo."
            )


def check_sops(args):
    if len(args) == 1 and args[0] in SOPS_ALLOWED:
        return
    block(
        "`sops` is only allowed with --version or --help. `make secrets` is the "
        "only decryption path; " + USE_SECRETS_VERIFY
    )


def check_age(args):
    for a in args:
        short = re.fullmatch(r"-[A-Za-z]+", a)
        if a == "--decrypt" or a.startswith("--decrypt=") or (short and "d" in a):
            block(
                "`age -d`/`--decrypt` is not allowed. `make secrets` is the only "
                "decryption path; " + USE_SECRETS_VERIFY
            )


def first_positional(args, value_flags):
    """Return (index, word) of the first argument that is not a flag or its value."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in value_flags:
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            return i, a
    return None, None


def git_subcommand(args):
    return first_positional(args, GIT_GLOBAL_VALUE_FLAGS)[1]


def gh_subcommand(args):
    """Return the (group, verb) pair of a gh call, found as git_subcommand does."""
    i, group = first_positional(args, GH_GLOBAL_VALUE_FLAGS)
    if group is None:
        return None, None
    return group, first_positional(args[i + 1 :], GH_GLOBAL_VALUE_FLAGS)[1]


def command_texts(arg):
    """Return the texts in an argument to check as command lines: the argument
    itself and, for a flag, its value (`--body=v`, `-bv`)."""
    texts = [arg]
    if arg.startswith("--") and "=" in arg:
        texts.append(arg.split("=", 1)[1])
    elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
        texts.append(arg[2:])
    return texts


def check_message_args(prog, args, ctx, depth, dirs=None):
    """Apply the message data rule (issue #52) to git and gh arguments.

    In `git commit` and `gh issue|pr create|comment|edit`, a single-line argument is
    data; an argument with a newline is checked as a command line. Any other gh
    subcommand, an extension or alias included, has every argument checked.
    """
    if prog == "gh" and gh_subcommand(args) not in GH_DATA_COMMANDS:
        inspected = args
    elif (prog == "git" and git_subcommand(args) == "commit") or prog == "gh":
        inspected = [a for a in args if "\n" in a]
    else:
        return
    for arg in inspected:
        for text in command_texts(arg):
            # Data, not run: checked where git runs and in the session cwd.
            start = {ctx.cwd} | set(dirs or ())
            check_line(text, ctx, depth + 1, start, track=False)


def expand_home(path):
    home = os.environ.get("HOME") or os.path.expanduser("~")
    path = path.replace("${HOME}", home).replace("$HOME", home)
    return os.path.expanduser(path)


def glob_regex_312(pat):
    """Translate a glob to a regex the way Python 3.12's fnmatch.translate does.

    Python 3.9 keeps an empty (reversed) range such as `z-a` in a bracket set,
    which `re` rejects. 3.12 drops it: `.[z-ae]nv` reads as `.[e]nv`, a set left
    empty never matches, and a negated set left empty matches any one
    character. The bracket-set code below repeats CPython 3.12's; `*` and `?`
    translate to the same matches without 3.12's backtracking optimisation.
    """
    res, i, n = [], 0, len(pat)
    while i < n:
        c = pat[i]
        i += 1
        if c == "*":
            res.append(".*")
        elif c == "?":
            res.append(".")
        elif c != "[":
            res.append(re.escape(c))
        else:
            j = i
            if j < n and pat[j] == "!":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                res.append("\\[")
                continue
            chunks = []
            k = i + 2 if pat[i] == "!" else i + 1
            while True:
                k = pat.find("-", k, j)
                if k < 0:
                    break
                chunks.append(pat[i:k])
                i = k + 1
                k = k + 3
            chunk = pat[i:j]
            if chunk:
                chunks.append(chunk)
            else:
                chunks[-1] += "-"
            # Remove empty ranges, as 3.12 does.
            for k in range(len(chunks) - 1, 0, -1):
                if chunks[k - 1][-1] > chunks[k][0]:
                    chunks[k - 1] = chunks[k - 1][:-1] + chunks[k][1:]
                    del chunks[k]
            stuff = "-".join(s.replace("\\", r"\\").replace("-", r"\-") for s in chunks)
            stuff = re.sub(r"([&~|])", r"\\\1", stuff)
            i = j + 1
            if not stuff:
                res.append("(?!)")
            elif stuff == "!":
                res.append(".")
            else:
                if stuff[0] == "!":
                    stuff = "^" + stuff[1:]
                elif stuff[0] in ("^", "["):
                    stuff = "\\" + stuff
                res.append(f"[{stuff}]")
    return "(?s:" + "".join(res) + r")\Z"


def env_glob_matches(pattern):
    """Return the ENV_FILE_SAMPLES that `pattern`, read as a glob, matches.

    Python 3.9's fnmatch turns an invalid or reversed bracket range such as
    `[z-a]`, `[R-0]` or `[^-+]` into a regex class that `re.compile` rejects,
    and the guard used to crash and fail closed on ordinary text (issue #87).
    Catch that `re.error` only here and retry with 3.12's reading of the glob,
    so `.[z-ae]nv` still matches `.env` on both versions. Any error in the
    retry propagates to the guard's general fail-closed path.
    """
    try:
        return [f for f in ENV_FILE_SAMPLES if fnmatch.fnmatchcase(f, pattern)]
    except re.error:
        regex = re.compile(glob_regex_312(pattern))
        return [f for f in ENV_FILE_SAMPLES if regex.match(f)]


def secret_path_reason(token):
    """Return why a token names a secret path, or None."""
    token = REDIRECTION.sub("", token).strip("\"'`")
    # Whitespace too, so quoted message text is checked word by word (issue #52).
    for piece in [token] + re.split(r"[=:,\s]", token):
        path = expand_home(piece.strip("\"'`"))
        normalized = os.path.normpath(path)
        parts = [c for c in path.split("/") if c]
        if any(c.startswith(".env") for c in parts):
            return f"{piece!r} names a .env* file"
        last = parts[-1] if parts else ""
        globs = env_glob_matches(last)
        if last.startswith(".") and globs:
            return f"{piece!r} is a glob that matches .env* files"
        if any(SECRET_DIR.search(p) for p in (path, piece, normalized)):
            return f"{piece!r} is under ~/.config/sops/ or ~/.config/lakehouse/"
        minikube_home = os.environ.get("MINIKUBE_HOME")
        files_dir = (
            os.path.normpath(os.path.join(expand_home(minikube_home), "files"))
            if minikube_home
            else None
        )
        if (
            any(MINIKUBE_FILES.search(p) for p in (path, piece, normalized))
            or files_dir
            and (normalized == files_dir or normalized.startswith(files_dir + os.sep))
        ):
            return f"{piece!r} is under ~/.minikube/files/ (etcd encryption config)"
    return None


def check_secret_paths(prog, args):
    if prog in PATH_EXEMPT or (
        prog == "git" and git_subcommand(args) == "check-ignore"
    ):
        return
    for a in args:
        reason = secret_path_reason(a)
        if reason:
            block(
                f"{reason}, which holds credentials. Only ls, test, [, stat and "
                "`git check-ignore` may name it. Use `make secrets` or "
                "`make secrets-verify` instead."
            )


def shell_script_index(args):
    """Return the index of the script in `sh -c script` (also -lc, -ec), or None."""
    for i, a in enumerate(args[:-1]):
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a):
            return i + 1
    return None


def current_branch(cwd):
    # Errors propagate on purpose: entrypoint() turns them into a block (fail closed).
    return subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    ).stdout.strip()


def drop_redirections(args):
    """Drop redirections (`>`, `2>`, `>&` and their targets) from a word list."""
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif re.fullmatch(r"[<>&]+", a):
            if out and out[-1].isdigit():
                out.pop()
            skip = True
        else:
            out.append(a)
    return out


def resolve_dir(base, path, physical=False):
    """Return the directory `path` names, relative to `base`, or UNKNOWN.

    UNKNOWN when base is UNKNOWN, the path holds an expansion the guard does not
    perform (variable, substitution, glob, brace), or no such directory exists.
    """
    if base is UNKNOWN or any(ch in path for ch in "$`*?[{"):
        return UNKNOWN
    if path.startswith("~"):
        # Only `~` and `~/...`: `~name` may be a zsh named directory (hash -d).
        if path != "~" and not path.startswith("~/"):
            return UNKNOWN
        path = os.path.expanduser(path)
        if path.startswith("~"):
            return UNKNOWN
    full = os.path.join(base, path)
    full = os.path.realpath(full) if physical else os.path.normpath(full)
    return full if os.path.isdir(full) else UNKNOWN


def cd_target(prog, args, base):
    """Return the directory a cd, chdir or pushd moves to from `base`, or UNKNOWN.

    Fails closed: popd, cd with no argument (home), cd - and dir-stack entries
    (+N, -N), any unsupported option such as pushd -n, more than one argument, and a
    relative path that does not start with . or .. (CDPATH may apply) all give
    UNKNOWN.
    """
    if prog == "popd":
        return UNKNOWN
    words, physical, options = [], False, True
    for a in drop_redirections(args):
        if options and a == "--":
            options = False
        elif options and a.startswith("-") and a != "-":
            if not CD_FLAGS.fullmatch(a):
                return UNKNOWN
            physical = physical or "P" in a
        else:
            words.append(a)
    if len(words) != 1:
        return UNKNOWN
    path = words[0]
    if path in ("", "-") or path[0] in "+=":
        return UNKNOWN
    first = path.split("/")[0]
    if not (path.startswith(("/", "~")) or first in (".", "..")):
        return UNKNOWN
    return resolve_dir(base, path, physical)


def git_push_dirs(args, dirs):
    """Return the directories a git command runs in: each of `dirs` with every
    `-C <path>` before the subcommand applied in order, each relative to the last.

    --git-dir and --work-tree make the repository unresolvable, so they give UNKNOWN.
    """
    i = first_positional(args, GIT_GLOBAL_VALUE_FLAGS)[0]
    options = args if i is None else args[:i]
    if flag_values(options, "--git-dir", "--work-tree"):
        return {UNKNOWN}
    out = set()
    for d in dirs:
        j = 0
        while j < len(options):
            a = options[j]
            if a == "-C":
                path = options[j + 1] if j + 1 < len(options) else None
                if path is None:
                    d = UNKNOWN
                elif path:  # git treats `-C ""` as the current directory
                    d = resolve_dir(d, path)
                j += 2
            elif a in GIT_GLOBAL_VALUE_FLAGS:
                j += 2
            else:
                j += 1
        out.add(d)
    return out


def check_git(args, dirs):
    if "push" not in args:
        return
    if isinstance(dirs, str):
        dirs = {dirs}
    rest = args[args.index("push") + 1 :]
    if "--mirror" in rest or "--all" in rest:
        block("`git push --mirror/--all` is not allowed.")
    positional = [a for a in rest if not a.startswith("-")]
    refspecs = positional[1:]  # positional[0] is the remote
    for r in refspecs:
        dst = r.split(":")[-1].lstrip("+")
        if dst in {"main", "refs/heads/main", "master", "refs/heads/master"}:
            block(
                "Pushing to main is not allowed. Push a feature branch and open a PR."
            )
    if refspecs:
        return
    resolved = git_push_dirs(args, dirs)
    if UNKNOWN in resolved:
        block(
            "A bare `git push` runs in a directory the guard cannot resolve (cd -, "
            "cd with no argument, popd, a variable, a missing path, or a cd under "
            "if/while). Name the remote and branch: `git push origin <branch>`."
        )
    for d in sorted(resolved):
        if current_branch(d) in {"main", "master"}:
            block(
                "A bare `git push` while on main is not allowed. "
                "Push a feature branch and open a PR."
            )


def check_rm(args, cwd, repo):
    flags = "".join(
        a.lstrip("-") for a in args if a.startswith("-") and not a.startswith("--")
    )
    long_flags = {a for a in args if a.startswith("--")}
    recursive = "r" in flags or "R" in flags or "--recursive" in long_flags
    force = "f" in flags or "--force" in long_flags
    if not (recursive and force):
        return
    targets = [a for a in args if not a.startswith("-")]
    if not targets:
        return
    repo_real = os.path.realpath(repo)
    for t in targets:
        expanded = os.path.expanduser(os.path.expandvars(t))
        if "$" in expanded or "`" in expanded:
            block(
                f"`rm -rf {t}` uses an unresolved variable or substitution. "
                "Use an explicit path inside the repo."
            )
        path = os.path.realpath(os.path.join(cwd, expanded))
        if path == repo_real:
            block("`rm -rf` on the repository root is not allowed.")
        if not path.startswith(repo_real + os.sep):
            block(
                f"`rm -rf {t}` resolves to {path}, "
                f"which is outside the repo ({repo_real})."
            )


def repo_root(cwd):
    """Return the git top level of cwd, so rm -rf inside a worktree is allowed.

    On error, fall back to CLAUDE_PROJECT_DIR or cwd. That is the stricter bound,
    so the fallback can only block more, never less.
    """
    fallback = os.environ.get("CLAUDE_PROJECT_DIR") or cwd
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        warn(f"git rev-parse failed ({exc}); using {fallback} as the repo root")
        return fallback
    return top or fallback


def read_command(stream):
    raw = stream.read()
    if not raw.strip():
        raise ValueError("empty input on stdin")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError("the hook input is not a JSON object")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        raise TypeError("the hook input has no `tool_input` object")
    command = tool_input.get("command")
    if not isinstance(command, str):
        raise TypeError("`tool_input.command` is missing or not a string")
    cwd = data.get("cwd") or os.getcwd()
    return command, cwd


class Context:
    """Per-run state: the cwd, and the repo root, looked up once and only if needed."""

    def __init__(self, cwd):
        self.cwd = cwd
        self._repo = None

    def repo(self):
        if self._repo is None:
            self._repo = repo_root(self.cwd)
        return self._repo


def flow_input(op, s, f):
    """The directories a unit starts in, after operator `op` on list state (s, f):
    s holds the directories if the list so far succeeded, f if it failed."""
    if op == "&&":
        return s
    if op == "||":
        return f
    return s | f


def flow_combine(op, s, f, us, uf):
    """The list state after a unit with result (us, uf) joined by `op`."""
    if op == "&&":
        return us, f | uf
    if op == "||":
        return s | us, uf
    return us, uf


class Flow:
    """Track the possible effective directories through one command list (#88).

    A unit is a simple command or a subshell; a pipeline's units all start in the
    directory the pipeline starts in, and their results are merged, which over-
    approximates the shell. Over-approximating only blocks more, never less.
    """

    def __init__(self, dirs):
        self.s, self.f = frozenset(dirs), frozenset()
        self.op = ";"
        self.pipe = None  # (op, s, f, us, uf) of the pipeline being built

    def start(self):
        if self.op in PIPES and self.pipe:
            op, s, f = self.pipe[:3]
        else:
            op, s, f = self.op, self.s, self.f
            self.pipe = None
        return flow_input(op, s, f)

    def finish(self, us, uf):
        if self.op in PIPES and self.pipe:
            op, s, f, ps, pf = self.pipe
            us, uf = ps | us, pf | uf
        else:
            op, s, f = self.op, self.s, self.f
        self.pipe = (op, s, f, us, uf)
        self.s, self.f = flow_combine(op, s, f, us, uf)
        self.op = None


def check_line(command, ctx, depth=0, dirs=None, track=True, tainted=False):
    """Check a command line; return the (success, failure) directory sets after it.

    With track=False (message text, which is data), no command in the line moves
    the directory, so a bare push in it is checked where the line started. With
    tainted=True (an earlier command in an outer line may have redefined cd or
    repointed a directory), every cd in this line is unresolvable.
    """
    if depth > MAX_DEPTH:
        block("the command nests shells too deeply to check.")
    if dirs is None:
        dirs = {ctx.cwd}
    items = split_commands(command)
    commands = [c for c in items if isinstance(c, list)]
    # A substitution runs somewhere in the line: after a cd, it may run elsewhere.
    movers = DIR_CHANGERS | SOURCERS | {"eval", "builtin"}
    sub_taint = tainted or any(taints_cd(c) for c in commands) or KEYWORD in items
    if any(os.path.basename(c[0]) in movers for c in commands):
        sub_dirs = set(dirs) | {UNKNOWN}
    else:
        sub_dirs = dirs
    check_substitutions(command, ctx, depth, sub_dirs, track, sub_taint)
    flow, stack, compound = Flow(dirs), [], tainted
    for n, item in enumerate(items):
        if isinstance(item, list):
            after = next((i for i in items[n + 1 :] if isinstance(i, str)), None)
            piped = flow.op in PIPES or after in PIPES or after == "&"
            d = flow.start()
            effect = check_simple(item, ctx, depth, d, piped, compound, track)
            flow.finish(*effect)
            if taints_cd(item):
                compound = True
        elif item == KEYWORD:
            compound = True
        elif item == "(":
            if n + 1 < len(items) and items[n + 1] == ")":
                compound = True  # `name ()`: a function, maybe named cd
            d = flow.start()
            stack.append((flow, d))
            flow = Flow(d)
        elif item == ")":
            if not stack:  # a case pattern such as `a)`
                compound = True
                continue
            flow, d = stack.pop()
            flow.finish(d, d)  # a subshell's cd does not outlast it
        else:
            flow.op = item
    s, f = flow.s, flow.f
    for outer, _ in stack:  # an unclosed parenthesis: keep every directory seen
        s, f = s | outer.s, f | outer.f
    return s, f


def dir_effect(prog, args, d, piped, compound):
    """Return the (success, failure) directories after a cd-like command run in d."""
    if prog in SOURCERS:
        return d | {UNKNOWN}, d | {UNKNOWN}
    targets = frozenset(cd_target(prog, args, base) for base in d)
    if compound:
        both = d | targets | {UNKNOWN}
        return both, both
    if piped:  # a pipeline or background job may run it in a subshell
        return d | targets, d | targets
    # Any cd may fail (permissions, a race), and then the shell stays in d: only
    # `&&` after the cd gets the targets alone.
    return targets, d


def check_simple(c, ctx, depth, dirs=None, piped=False, compound=False, track=True):
    """Check one simple command run in `dirs`; return its (success, failure) dirs."""
    d = frozenset({ctx.cwd} if dirs is None else dirs)
    # A cd, eval or source moves this shell only when it is the builtin: a bare
    # name, not behind a child-process wrapper (env cd, sudo cd, /usr/bin/cd).
    in_shell = track and in_this_shell(c)
    if c[0] == "builtin" and len(c) > 1:
        in_shell, c = in_shell and "/" not in c[1], c[1:]
    prog = os.path.basename(c[0])
    args = c[1:]
    # A nested script (sh -c, eval) is checked as a command line of its own below,
    # so the path rule looks at its words, not at the script as one string.
    script, plain = None, args
    if prog == "eval":
        script, plain = " ".join(args), []
    elif prog in SHELLS:
        i = shell_script_index(args)
        if i is not None:
            script, plain = args[i], args[:i] + args[i + 1 :]
    check_secret_paths(prog, plain)
    if prog == "kubectl":
        check_kubectl(args)
        check_kubectl_secrets(args, ctx, depth)
    elif prog == "helm":
        check_helm(args)
        check_helm_get(args)
    elif prog == "minikube":
        check_minikube(args)
    elif prog == "git":
        check_git(args, d)
        check_message_args(prog, args, ctx, depth, d)
    elif prog == "gh":
        check_message_args(prog, args, ctx, depth, d)
    elif prog == "rm":
        check_rm(args, ctx.cwd, ctx.repo())
    elif prog == "sops":
        check_sops(args)
    elif prog == "age":
        check_age(args)
    effect = d, d
    if script is not None:
        inner = check_line(script, ctx, depth + 1, d, track, compound)
        if prog == "eval" and in_shell:  # eval runs in this shell; its cd lasts
            effect = inner
            if piped or compound:
                both = inner[0] | inner[1] | d
                if compound:
                    both = both | {UNKNOWN}
                effect = both, both
    if in_shell and prog in DIR_CHANGERS | SOURCERS:
        effect = dir_effect(prog, args, d, piped, compound)
    return effect


def main():
    command, cwd = read_command(sys.stdin)
    check_line(command, Context(cwd))


def entrypoint():
    """Run main(); exit 0 to allow, 2 to block. Any error blocks (fail closed)."""
    try:
        main()
    except Blocked as exc:
        print(f"Blocked by {HOOK}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except Exception as exc:
        print(
            f"Blocked by {HOOK}: the guard failed ({type(exc).__name__}: {exc}), "
            "so it blocks by default. Ask the user if the command is safe.",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    sys.exit(0)


if __name__ == "__main__":
    entrypoint()
