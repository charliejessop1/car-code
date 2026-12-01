"""Git helpers: list projects and create one worktree per coding session.

The user's own checkout under PROJECTS_ROOT is only ever read (rev-parse, config,
symbolic-ref) or fetched. All work happens in WORKTREE_ROOT/<repo>-<slug>.
"""

import asyncio
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("car_code.worktrees")

_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


class WorktreeError(Exception):
    """Raised with a short, speakable message when a worktree can't be prepared."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str


def slugify(text: str, max_len: int = 40) -> str:
    """Lowercase ASCII slug: runs of anything but [a-z0-9] become one hyphen."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(slug) > max_len:
        cut = slug[:max_len]
        # Prefer to break on a word boundary if one is reasonably close.
        if slug[max_len] != "-" and "-" in cut and cut.rfind("-") >= max_len // 2:
            cut = cut[: cut.rfind("-")]
        slug = cut.strip("-")
    return slug or "session"


def session_slug(title: str, session_id: str) -> str:
    """Branch slug: title slug plus the first 6 hex chars of the session id, for uniqueness."""
    suffix = re.sub(r"[^a-z0-9]", "", session_id.lower())[:6] or "x"
    return f"{slugify(title, 40)}-{suffix}"


def _git(*args: str, cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def has_origin(path: Path) -> bool:
    return _git("config", "--get", "remote.origin.url", cwd=path).returncode == 0


def list_projects_sync(projects_root: Path) -> list[str]:
    """Names of git repos with an `origin` remote directly under projects_root (dot-dirs skipped)."""
    if not projects_root.is_dir():
        return []
    names: list[str] = []
    for entry in sorted(projects_root.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        try:
            if is_git_repo(entry) and has_origin(entry):
                names.append(entry.name)
        except (OSError, subprocess.SubprocessError):
            log.warning("could not inspect project dir", extra={"dir": str(entry)})
    return names


async def list_projects(projects_root: Path) -> list[str]:
    return await asyncio.to_thread(list_projects_sync, projects_root)


def default_branch(repo: Path) -> str:
    """Origin's default branch name, from refs/remotes/origin/HEAD, else main/master if present."""
    r = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", cwd=repo)
    if r.returncode == 0 and r.stdout.strip().startswith("origin/"):
        return r.stdout.strip().removeprefix("origin/")
    for candidate in ("main", "master"):
        if _git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{candidate}", cwd=repo).returncode == 0:
            return candidate
    raise WorktreeError(f"I couldn't work out the default branch of {repo.name}.")


def resolve_project(projects_root: Path, project_dir: str | None) -> Path:
    if not project_dir:
        raise WorktreeError("This session has no project yet, so I can't start coding.")
    if not _SAFE_NAME.match(project_dir) or project_dir.startswith("."):
        raise WorktreeError(f"The project name {project_dir} isn't a plain folder name.")
    repo = projects_root / project_dir
    if not repo.is_dir():
        raise WorktreeError(f"There's no project folder called {project_dir}.")
    if not is_git_repo(repo):
        raise WorktreeError(f"The {project_dir} folder isn't a git repository.")
    return repo


def _branch_exists(repo: Path, branch: str) -> bool:
    return _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo).returncode == 0


def _is_worktree_of(path: Path, repo: Path) -> bool:
    if not (path / ".git").exists():
        return False
    mine = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=path)
    theirs = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
    return mine.returncode == 0 and mine.stdout.strip() == theirs.stdout.strip()


def create_worktree_sync(repo: Path, worktree_root: Path, slug: str, branch_prefix: str = "car/") -> Worktree:
    """Create (or reuse) WORKTREE_ROOT/<repo>-<slug> on branch <prefix><slug> from origin/<default>."""
    branch = f"{branch_prefix}{slug}"
    path = worktree_root / f"{repo.name}-{slug}"
    if path.exists():
        if _is_worktree_of(path, repo):
            log.info("reusing existing worktree", extra={"worktree": str(path)})
            return Worktree(path=path, branch=branch)
        raise WorktreeError(f"The folder for this session already exists but isn't a worktree of {repo.name}.")

    worktree_root.mkdir(parents=True, exist_ok=True)
    fetch = _git("fetch", "--quiet", "origin", cwd=repo, timeout=180)
    if fetch.returncode != 0:
        log.warning("git fetch failed; using the last fetched origin state",
                    extra={"repo": repo.name, "stderr": fetch.stderr.strip()[-500:]})

    if _branch_exists(repo, branch):
        # Branch survived a deleted worktree: check it out again rather than recreate it.
        add = _git("worktree", "add", str(path), branch, cwd=repo)
    elif _git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}", cwd=repo).returncode == 0:
        # Pushed from another machine: continue from origin's copy.
        add = _git("worktree", "add", "--no-track", "-b", branch, str(path), f"origin/{branch}", cwd=repo)
    else:
        base = f"origin/{default_branch(repo)}"
        # --no-track so a bare `git push` can never target origin/<default> via upstream.
        add = _git("worktree", "add", "--no-track", "-b", branch, str(path), base, cwd=repo)
    if add.returncode != 0:
        log.error("git worktree add failed", extra={"repo": repo.name, "stderr": add.stderr.strip()[-1000:]})
        raise WorktreeError(f"I couldn't create a worktree for {repo.name}.")
    log.info("created worktree", extra={"worktree": str(path), "branch": branch})
    return Worktree(path=path, branch=branch)


async def create_worktree(repo: Path, worktree_root: Path, slug: str, branch_prefix: str = "car/") -> Worktree:
    return await asyncio.to_thread(create_worktree_sync, repo, worktree_root, slug, branch_prefix)
