#!/usr/bin/env python3
"""PreToolUse guard for car-code sessions (Bash tool only). Stdlib only.

Claude Code runs this before every Bash call with a JSON object on stdin
({"tool_name": "Bash", "tool_input": {"command": ...}, "cwd": ...}). Exit code 2
with a reason on stderr blocks the call and shows the reason to the model; this
works under --permission-mode bypassPermissions (verified on claude 2.1.332).

Threat model: the agent is cooperative but fallible. The guard catches the
realistic accidental routes to production and to the user's own checkout; it is
not a sandbox.

Rules:
- Protected branches are main and master, or $CAR_CODE_PROTECTED_BRANCHES.
- `git push` that would update a protected branch is denied unless the merge flag file
  named by $CAR_CODE_MERGE_FLAG exists (the server creates it only for a turn the
  driver explicitly authorised). A push whose destination or refspec contains a
  variable or command substitution counts as possibly main. Force pushes and
  deletions of main/master are always denied.
- `gh pr merge`, and `gh api` calls that merge or update refs, need the flag too.
- `git stash` (except `list`/`show`) is always denied: worktrees share refs/stash.
- Git commands that write (merge, checkout, commit, reset, ...) are denied when they
  target a repo under $CAR_CODE_PROJECTS_ROOT that is outside $CAR_CODE_WORKTREE_ROOT,
  i.e. the user's own checkout.
- `git worktree remove` is always denied.
- `rm -r`/`rm -rf` on a path outside the current directory (absolute, `~`, `..`,
  or an unknown `$VAR`) is denied.
Chained commands (&&, ||, ;, |, newlines), shell keywords (if/for/while/{ }/!),
`cd`, `git -C`, env prefixes, sudo, `bash -c`/`-lc` wrappers, `eval`, `xargs` and
`$(...)`/backtick substitutions are followed. A push that can't be parsed is denied.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field


def _protected_branches() -> frozenset[str]:
    """Branches a push may only update with the driver's go-ahead.
    $CAR_CODE_PROTECTED_BRANCHES (comma-separated) overrides the default main,master."""
    raw = os.environ.get("CAR_CODE_PROTECTED_BRANCHES", "")
    names = {b.strip() for b in raw.split(",") if b.strip()}
    return frozenset(names or {"main", "master"})


PROTECTED = _protected_branches()
MAX_DEPTH = 4
SUBST = "$__cc_subst__"  # placeholder for a $(...) or `...` substitution
_PUNCT = set(";&|()")
_FD_DUP = re.compile(r"\d*[<>]&\d+|&>>?")
_REDIRECT = re.compile(r"^\d*(>>?|<<?<?)(.*)$")
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_WRAPPERS = {"sudo", "command", "nohup", "time", "exec", "builtin", "nice", "stdbuf"}
_KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "for", "in", "case", "esac",
             "fi", "done", "!", "{", "}", "(", ")"}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_SHELL_VALUE_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
_XARGS_VALUE_OPTS = {"-I", "-i", "-n", "-L", "-l", "-P", "-d", "-a", "-E", "-e", "-s"}

# git subcommands that write to the repository they run in.
_GIT_WRITE = {"merge", "checkout", "switch", "reset", "pull", "rebase", "commit", "cherry-pick",
              "revert", "stash", "clean", "restore", "am", "apply"}
_WORKTREE_WRITE = {"add", "remove", "prune", "move"}
_BRANCH_WRITE_LONG = {"--delete", "--force", "--move", "--copy"}
_BRANCH_WRITE_SHORT = set("dDfmMcC")

_GH_API_VALUE_OPTS = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "-H", "--header",
                      "--input", "-q", "--jq", "-t", "--template", "--hostname", "--cache", "-p",
                      "--preview"}
_GH_API_FIELD_OPTS = {"-f", "-F", "--field", "--raw-field", "--input"}
_GH_WRITE_METHODS = {"PUT", "POST", "PATCH", "DELETE"}
_GH_GRAPHQL_MERGE = re.compile(r"mergePullRequest|mergeBranch|updateRefs?\b|enablePullRequestAutoMerge")


@dataclass(frozen=True)
class GitInfo:
    branch: str | None  # current branch, None when detached/unknown
    push_target: str | None  # e.g. "origin/main" from @{push}, None when unset


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str = ""


ALLOW = Decision(True)

MERGE_REASON = (
    "car-code guard: pushing to {ref} needs the driver's explicit go-ahead. Read back what "
    "will be merged and where it deploys, end your reply with [[needs-answer]], and wait "
    "for them to confirm."
)
DYNAMIC_REASON = (
    "car-code guard: this push names its branch with a variable or command substitution, so it "
    "could update main. Push the car branch explicitly (git push -u origin HEAD), or ask the "
    "driver for a merge."
)
UNVERIFIED_REASON = (
    "car-code guard: could not verify this push; push the car branch explicitly or ask for a merge."
)
GH_MERGE_REASON = (
    "car-code guard: merging a pull request or updating refs through the GitHub API deploys "
    "just like a push to main, so it needs the driver's explicit go-ahead. Read back what will "
    "be merged and where it deploys, end your reply with [[needs-answer]], and wait for them "
    "to confirm."
)
FORCE_REASON = "car-code guard: force-pushing or deleting {ref} is never allowed from the car."
FORCE_DYNAMIC_REASON = (
    "car-code guard: force-pushing to a branch named by a variable or substitution is never "
    "allowed from the car, since it could be main. Name the car branch explicitly."
)
WORKTREE_REASON = "car-code guard: `git worktree remove` is not allowed; car-code manages worktrees."
STASH_REASON = (
    "car-code guard: `git stash` is not allowed. The stash is shared by every worktree of the "
    "repo, including the user's own checkout. Commit to your branch instead."
)
DESK_REASON = (
    "car-code guard: refusing `git {sub}` in {path}. That is the user's own checkout, not your "
    "session worktree. Work only in your own worktree. To merge: git fetch origin, then git "
    "merge origin/<default branch> into your branch, run the tests, and push HEAD:<default "
    "branch> once the driver has confirmed."
)
RM_REASON = "car-code guard: refusing `rm -r` on {path}, which is outside the working directory."


def read_git_info(cwd: str) -> GitInfo:
    def run(*args: str) -> str | None:
        try:
            r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        out = r.stdout.strip()
        return out if r.returncode == 0 and out else None

    branch = run("rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        branch = None
    push = run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{push}")
    return GitInfo(branch, push)


@dataclass
class _Ctx:
    flag_exists: bool
    home: str
    git_info: Callable[[str], GitInfo]
    root: str  # the directory the tool call started in (for the rm rule)
    projects_root: str | None
    worktree_root: str | None
    vars: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Tokenising
# ---------------------------------------------------------------------------


def expand_substitutions(command: str) -> tuple[str, list[str]]:
    """Replace each unquoted or double-quoted `$(...)` / backtick substitution with SUBST.

    Returns (outer command, [inner commands]). Inner commands are returned raw, so
    nested substitutions are found when they are checked in turn. Raises ValueError
    on unbalanced quotes, parentheses or backticks.
    """
    out, _, inners = _scan(command, 0, closing=False)
    return out, inners


_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([^\s;&|()<>'\"]+))")


def _skip_heredoc_bodies(s: str, i: int, heredocs: list[tuple[str, bool]]) -> int:
    """s[i] is the newline ending a line with heredocs: skip their bodies (data, not
    commands; a body like "don't push main" must not be parsed). Returns the index of
    the newline after the last delimiter line, or len(s)."""
    for delim, strip_tabs in heredocs:
        while i < len(s):
            end = s.find("\n", i + 1)
            line = s[i + 1 : end if end >= 0 else len(s)]
            i = end if end >= 0 else len(s)
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                break
    heredocs.clear()
    return i


def _scan(s: str, i: int, *, closing: bool) -> tuple[str, int, list[str]]:
    out: list[str] = []
    inners: list[str] = []
    heredocs: list[tuple[str, bool]] = []
    quote: str | None = None
    depth = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\n" and quote is None and heredocs:
            i = _skip_heredoc_bodies(s, i, heredocs)  # now at the newline after the delimiter
            continue
        if quote is None and s.startswith("<<", i) and not s.startswith("<<<", i):
            m = _HEREDOC.match(s, i)
            if m:
                heredocs.append((m.group(2) or m.group(3) or m.group(4) or "", m.group(1) == "-"))
                out.append(m.group(0))
                i = m.end()
                continue
        if quote == "'":
            out.append(c)
            if c == "'":
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(s[i : i + 2])
            i += 2
            continue
        if c == "$" and i + 1 < n and s[i + 1] == "(":
            start = i + 2
            _, end, _ = _scan(s, start, closing=True)
            inners.append(s[start : end - 1])
            out.append(SUBST)
            i = end
            continue
        if c == "`":
            j = i + 1
            while j < n and s[j] != "`":
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise ValueError("unbalanced backtick")
            inners.append(s[i + 1 : j])
            out.append(SUBST)
            i = j + 1
            continue
        if quote == '"':
            out.append(c)
            if c == '"':
                quote = None
            i += 1
            continue
        if c == "#" and (i == 0 or s[i - 1] in " \t\n;&|("):
            j = s.find("\n", i)  # a comment runs to the end of the line
            i = n if j < 0 else j
            continue
        if c in "'\"":
            quote = c
        elif closing and c == "(":
            depth += 1
        elif closing and c == ")":
            if depth == 0:
                return "".join(out), i + 1, inners
            depth -= 1
        out.append(c)
        i += 1
    if closing:
        raise ValueError("unbalanced $(")
    if quote:
        raise ValueError("unbalanced quote")
    return "".join(out), i, inners


def split_segments(command: str) -> list[list[str]]:
    """Split a shell command line into simple-command token lists. Raises ValueError
    on unbalanced quotes."""
    text = _FD_DUP.sub(" ", command.replace("\r", "")).replace("\n", " ; ")
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    lex.commenters = ""
    segments: list[list[str]] = [[]]
    for tok in lex:
        if tok and set(tok) <= _PUNCT:
            segments.append([])
        else:
            segments[-1].append(tok)
    return [_strip_redirects(s) for s in segments if s]


def _strip_redirects(tokens: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for tok in tokens:
        if skip:
            skip = False
            continue
        m = _REDIRECT.match(tok)
        if m:
            skip = m.group(2) == ""  # `> file`: the target is the next token
            continue
        out.append(tok)
    return out


def _unwrap(tokens: list[str]) -> list[str]:
    """Drop shell keywords, env assignments and wrappers like sudo/env/nohup/time."""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _KEYWORDS or _ASSIGN.match(tok):
            i += 1
        elif tok == "env":
            i += 1
            while i < len(tokens) and (tokens[i].startswith("-") or _ASSIGN.match(tokens[i])):
                i += 1
        elif tok in _WRAPPERS:
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 1
        elif tok == "timeout":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 1
            i += 1  # duration
        else:
            break
    return tokens[i:]


def _basename(cmd: str) -> str:
    return cmd.rsplit("/", 1)[-1]


def _risky_text(command: str) -> bool:
    """Words that mean an unparseable command might be a route to main."""
    words = set(re.findall(r"[A-Za-z]+", command))
    return ("git" in words and "push" in words) or ("gh" in words and bool(words & {"merge", "api"}))


def _shell_c_script(args: list[str]) -> str | None:
    """The command string of `bash -c '...'`, `bash -lc '...'`, `sh -ec '...'` etc."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in _SHELL_VALUE_OPTS:
            i += 2
            continue
        if a == "--" or not a.startswith(("-", "+")):
            return None  # a script file or operand: no -c
        if not a.startswith("--") and "c" in a[1:]:
            for b in args[i + 1 :]:
                if not b.startswith(("-", "+")):
                    return b
            return None
        i += 1
    return None


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _resolve_path(target: str, cwd: str, ctx: _Ctx) -> str | None:
    """Resolve a cd/-C target against cwd. None when it depends on something unknown."""

    def sub(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        if name == "HOME":
            return ctx.home
        return ctx.vars.get(name, m.group(0))

    t = _VAR_REF.sub(sub, target)
    if t == "~" or t.startswith("~/"):
        t = ctx.home + t[1:]
    elif t.startswith("~"):
        return None
    if "$" in t or "`" in t:
        return None
    return os.path.normpath(os.path.join(cwd, t))


def _inside(path: str, root: str) -> bool:
    """True when path is root or below it (both resolved)."""
    p = os.path.realpath(path)
    r = os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _in_desk_repo(path: str, ctx: _Ctx) -> bool:
    if not ctx.projects_root or not _inside(path, ctx.projects_root):
        return False
    return not (ctx.worktree_root and _inside(path, ctx.worktree_root))


def _record_assignments(tokens: list[str], ctx: _Ctx) -> None:
    for tok in tokens:
        m = _ASSIGN.match(tok)
        if not m:
            break
        value = m.group(2)
        if value == "~" or value.startswith("~/"):
            value = ctx.home + value[1:]
        ctx.vars[m.group(1)] = value


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def _check_push(args: list[str], info: GitInfo, flag_exists: bool, *, dynamic: bool = False) -> Decision:
    force = delete = all_refs = False
    positionals: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positionals.extend(args[i + 1 :])
            break
        if a.startswith("--"):
            name, has_value = a.split("=", 1)[0], "=" in a
            if name in ("--force", "--force-with-lease", "--force-if-includes"):
                force = True
            elif name == "--delete":
                delete = True
            elif name in ("--all", "--mirror", "--branches"):
                all_refs = True
            elif name in ("--push-option", "--repo", "--receive-pack", "--exec", "--recurse-submodules") and not has_value:
                i += 1
        elif a.startswith("-") and len(a) > 1:
            flags = a[1:]
            force = force or "f" in flags
            delete = delete or "d" in flags
            if flags.endswith("o"):
                i += 1  # -o <option> takes a value
        else:
            positionals.append(a)
        i += 1

    # A destination or refspec built from $VAR, ${...}, $(...) or `...` could be main.
    if any("$" in p or "`" in p for p in positionals):
        dynamic = True
    refspecs = positionals[1:]
    targets: set[str] = set()
    for spec in refspecs:
        if spec.startswith("+"):
            force, spec = True, spec[1:]
        if ":" in spec:
            src, dst = spec.split(":", 1)
            if not src:
                delete = True
        else:
            dst = spec
        if dst in ("HEAD", "@") and info.branch:
            dst = info.branch
        dst = dst.removeprefix("refs/heads/")
        if "*" in dst:
            targets |= PROTECTED
        targets.add(dst)
    if all_refs:
        targets |= PROTECTED
    if not refspecs and not all_refs:
        # Bare `git push` / `git push <remote>`: the current branch goes to its push target.
        if info.branch:
            targets.add(info.branch)
        if info.push_target:
            targets.add(info.push_target.split("/", 1)[-1])

    hit = sorted(targets & PROTECTED)
    if hit:
        ref = hit[0]
        if force or delete:
            return Decision(False, FORCE_REASON.format(ref=ref))
        if not flag_exists:
            return Decision(False, MERGE_REASON.format(ref=ref))
        return ALLOW
    if dynamic:
        if force or delete:
            return Decision(False, FORCE_DYNAMIC_REASON)
        if not flag_exists:
            return Decision(False, DYNAMIC_REASON)
    return ALLOW


def _outside(target: str, cwd: str, root: str, home: str) -> bool:
    """True when target (resolved against the effective cwd) is not strictly inside root,
    the directory the tool call started in (the session worktree)."""
    t = target
    if t == "~" or t.startswith("~/"):
        t = home + t[1:]
    elif t.startswith("~"):
        return True  # ~otheruser
    t = t.replace("${HOME}", home).replace("$HOME", home)
    if "$" in t or "`" in t:
        return True  # unknown expansion: assume the worst
    base = os.path.normpath(root)
    path = os.path.normpath(os.path.join(cwd, t))
    return not path.startswith(base.rstrip(os.sep) + os.sep)


def _check_rm(args: list[str], cwd: str, root: str, home: str) -> Decision:
    recursive = False
    targets: list[str] = []
    opts_done = False
    for a in args:
        if not opts_done and a == "--":
            opts_done = True
        elif not opts_done and a.startswith("--"):
            recursive = recursive or a == "--recursive"
        elif not opts_done and a.startswith("-") and len(a) > 1:
            recursive = recursive or "r" in a or "R" in a
        else:
            targets.append(a)
    if not recursive:
        return ALLOW
    for t in targets:
        if _outside(t, cwd, root, home):
            return Decision(False, RM_REASON.format(path=t))
    return ALLOW


def _git_writes(sub: str, rest: list[str]) -> bool:
    if sub == "stash":
        return not (rest and rest[0] in ("list", "show"))
    if sub in _GIT_WRITE:
        return True
    if sub == "worktree":
        return bool(rest) and rest[0] in _WORKTREE_WRITE
    if sub == "branch":
        for a in rest:
            if a in _BRANCH_WRITE_LONG:
                return True
            if a.startswith("-") and not a.startswith("--") and set(a[1:]) & _BRANCH_WRITE_SHORT:
                return True
    return False


def _check_git(args: list[str], cwd: str, ctx: _Ctx, *, dynamic: bool = False) -> Decision:
    extra_dirs: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            cwd = _resolve_path(args[i + 1], cwd, ctx) or cwd
            i += 2
        elif a in ("--git-dir", "--work-tree") and i + 1 < len(args):
            extra_dirs.append(args[i + 1])
            i += 2
        elif a.startswith(("--git-dir=", "--work-tree=")):
            extra_dirs.append(a.split("=", 1)[1])
            i += 1
        elif a in ("-c", "--namespace", "--exec-path", "--config-env") and i + 1 < len(args):
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            break
    if i >= len(args):
        return ALLOW
    sub, rest = args[i], args[i + 1 :]
    if sub == "stash" and not (rest and rest[0] in ("list", "show")):
        return Decision(False, STASH_REASON)
    if ctx.projects_root and _git_writes(sub, rest):
        dirs = [cwd] + [d for d in (_resolve_path(x, cwd, ctx) for x in extra_dirs) if d]
        for d in dirs:
            if _in_desk_repo(d, ctx):
                return Decision(False, DESK_REASON.format(sub=sub, path=d))
    if sub == "push":
        return _check_push(rest, ctx.git_info(cwd), ctx.flag_exists, dynamic=dynamic)
    if sub == "worktree" and rest and rest[0] == "remove":
        return Decision(False, WORKTREE_REASON)
    return ALLOW


def _gh_words(args: list[str]) -> list[str]:
    words: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-R", "--repo", "--hostname"):
            i += 2
            continue
        if not a.startswith("-"):
            words.append(a)
        i += 1
    return words


def _check_gh_api(args: list[str], flag_exists: bool) -> Decision:
    method: str | None = None
    has_fields = False
    values: list[str] = []
    endpoint: str | None = None
    i = 0
    while i < len(args):
        a = args[i]
        name, eq, inline = a.partition("=") if a.startswith("--") else (a, "", "")
        if a.startswith("-X") and len(a) > 2:
            method = a[2:]
        elif name in ("-X", "--method"):
            method = inline if eq else (args[i + 1] if i + 1 < len(args) else None)
            i += 0 if eq else 1
        elif name in _GH_API_VALUE_OPTS:
            value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
            i += 0 if eq else 1
            if name in _GH_API_FIELD_OPTS:
                has_fields = True
                values.append(value)
        elif a[:2] in ("-f", "-F") and len(a) > 2:
            has_fields = True
            values.append(a[2:])
        elif not a.startswith("-") and endpoint is None:
            endpoint = a
        i += 1
    if endpoint is None:
        return ALLOW
    method = (method or ("POST" if has_fields else "GET")).upper()
    path = endpoint.split("?", 1)[0]
    risky = method in _GH_WRITE_METHODS and ("/merge" in path or "/git/refs" in path)
    if path.strip("/") == "graphql" and any(_GH_GRAPHQL_MERGE.search(v) for v in values):
        risky = True
    if risky and not flag_exists:
        return Decision(False, GH_MERGE_REASON)
    return ALLOW


def _check_gh(args: list[str], flag_exists: bool) -> Decision:
    words = _gh_words(args)
    if words[:2] == ["pr", "merge"]:
        return ALLOW if flag_exists else Decision(False, GH_MERGE_REASON)
    if words[:1] == ["api"]:
        return _check_gh_api(args[args.index("api") + 1 :], flag_exists)
    return ALLOW


def decide(
    command: str,
    cwd: str,
    *,
    flag_exists: bool,
    home: str | None = None,
    git_info: Callable[[str], GitInfo] = read_git_info,
    root: str | None = None,
    projects_root: str | None = None,
    worktree_root: str | None = None,
) -> Decision:
    ctx = _Ctx(
        flag_exists=flag_exists,
        home=home or os.path.expanduser("~"),
        git_info=git_info,
        root=root or cwd,
        projects_root=projects_root or None,
        worktree_root=worktree_root or None,
    )
    return _decide(command, cwd, ctx, 0)


def _decide(command: str, cwd: str, ctx: _Ctx, depth: int) -> Decision:
    command = command.replace("\r", "").replace("\\\n", "")
    try:
        outer, inners = expand_substitutions(command)
        segments = split_segments(outer)
    except ValueError:
        if _risky_text(command):
            return Decision(False, UNVERIFIED_REASON)
        # Not a push: fall back to a whitespace split so the rm/stash rules still see the words.
        inners, segments = [], [_strip_redirects(command.split())]

    def nested(script: str) -> Decision:
        if depth >= MAX_DEPTH:
            return Decision(False, UNVERIFIED_REASON) if _risky_text(script) else ALLOW
        return _decide(script, cwd, ctx, depth + 1)

    for inner in inners:
        d = nested(inner)
        if not d.allow:
            return d

    for raw in segments:
        _record_assignments(raw, ctx)
        tokens = _unwrap(raw)
        if not tokens:
            continue
        cmd = _basename(tokens[0])
        args = tokens[1:]
        if cmd in ("cd", "pushd"):
            operands = [a for a in args if not a.startswith("-") or a == "-"]
            target = operands[0] if operands else "~"
            # An unresolvable target (`cd -`, `cd "$X"`) leaves the tracked cwd unchanged.
            cwd = (_resolve_path(target, cwd, ctx) if target != "-" else None) or cwd
            continue
        if cmd == "export":
            _record_assignments([a for a in args if not a.startswith("-")], ctx)
            continue
        if cmd in _SHELLS:
            script = _shell_c_script(args)
            if script is not None:
                d = nested(script)
                if not d.allow:
                    return d
            continue
        if cmd == "eval":
            d = nested(" ".join(args))
            if not d.allow:
                return d
            continue
        dynamic = False
        if cmd == "xargs":
            # `... | xargs git push origin`: the arguments come from stdin, so they could be main.
            while args and args[0].startswith("-"):
                takes_value = args[0] in _XARGS_VALUE_OPTS
                args = args[2:] if takes_value else args[1:]
            if not args:
                continue
            cmd, args, dynamic = _basename(args[0]), args[1:], True
        if cmd == "git":
            d = _check_git(args, cwd, ctx, dynamic=dynamic)
        elif cmd == "gh":
            d = _check_gh(args, ctx.flag_exists)
        elif cmd == "rm":
            d = _check_rm(args, cwd, ctx.root, ctx.home)
        else:
            continue
        if not d.allow:
            return d
    return ALLOW


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    if data.get("tool_name") != "Bash":
        return 0
    command = str((data.get("tool_input") or {}).get("command") or "")
    cwd = str(data.get("cwd") or os.getcwd())
    flag = os.environ.get("CAR_CODE_MERGE_FLAG", "")
    flag_exists = bool(flag) and os.path.exists(flag)
    try:
        decision = decide(
            command,
            cwd,
            flag_exists=flag_exists,
            projects_root=os.environ.get("CAR_CODE_PROJECTS_ROOT") or None,
            worktree_root=os.environ.get("CAR_CODE_WORKTREE_ROOT") or None,
        )
    except Exception as e:  # never let a parser bug wave a risky command through
        if re.search(r"\b(push|rm|worktree|stash|merge|gh)\b", command):
            print(f"car-code guard could not analyse this command ({e!r}); split it into simpler commands.",
                  file=sys.stderr)
            return 2
        return 0
    if not decision.allow:
        print(decision.reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
