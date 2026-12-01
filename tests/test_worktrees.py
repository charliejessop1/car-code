"""slugify, project listing and worktree creation against throwaway local repos."""

import subprocess
from pathlib import Path

import pytest

from car_code.agent.worktrees import (
    WorktreeError,
    create_worktree_sync,
    default_branch,
    list_projects_sync,
    resolve_project,
    session_slug,
    slugify,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Fix the login bug", "fix-the-login-bug"),
        ("  Add  CSV export!! ", "add-csv-export"),
        ("Ünïcödé & émojis 🚗", "n-c-d-mojis"),
        ("", "session"),
        ("!!!", "session"),
        ("car/feature", "car-feature"),
    ],
)
def test_slugify(text, expected):
    assert slugify(text) == expected


def test_slugify_truncates_on_word_boundary():
    s = slugify("make the progress pings configurable per session from the phone app", max_len=40)
    assert len(s) <= 40
    assert not s.endswith("-")
    assert s == "make-the-progress-pings-configurable-per"


def test_session_slug_is_unique_per_session():
    a = session_slug("Fix bug", "3f2a9c1e-0000-4000-8000-000000000000")
    b = session_slug("Fix bug", "77aa0b12-0000-4000-8000-000000000000")
    assert a == "fix-bug-3f2a9c" and b == "fix-bug-77aa0b"
    assert session_slug("", "abcdef12-x") == "session-abcdef"


def git(*args: str, cwd: Path) -> str:
    r = subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


@pytest.fixture
def projects(tmp_path):
    """PROJECTS_ROOT with: app (clone with origin), plain (git, no origin), notes (not git), .hidden."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README").write_text("hi")
    git("add", ".", cwd=seed)
    git("commit", "-qm", "init", cwd=seed)
    git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)

    root = tmp_path / "Projects"
    root.mkdir()
    git("clone", "-q", str(origin), str(root / "app"), cwd=tmp_path)
    (root / "app" / "dirty.txt").write_text("uncommitted desk work")
    (root / "plain").mkdir()
    git("init", "-q", cwd=root / "plain")
    (root / "notes").mkdir()
    (root / ".hidden").mkdir()
    git("init", "-q", cwd=root / ".hidden")
    (root / "file.txt").write_text("x")
    return root


def test_list_projects_only_git_repos_with_origin(projects):
    assert list_projects_sync(projects) == ["app"]
    assert list_projects_sync(projects / "missing") == []


def test_default_branch(projects):
    assert default_branch(projects / "app") == "main"


def test_resolve_project_errors(projects):
    assert resolve_project(projects, "app") == projects / "app"
    for bad in (None, "", "../etc", "a/b", ".hidden", "notes", "missing"):
        with pytest.raises(WorktreeError):
            resolve_project(projects, bad)


def test_create_worktree_leaves_desk_checkout_alone(projects, tmp_path):
    app = projects / "app"
    before_branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=app)
    wt_root = tmp_path / "Projects" / ".car"
    wt = create_worktree_sync(app, wt_root, "fix-bug-abc123")

    assert wt.path == wt_root / "app-fix-bug-abc123"
    assert wt.branch == "car/fix-bug-abc123"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt.path) == "car/fix-bug-abc123"
    assert (wt.path / "README").read_text() == "hi"
    assert not (wt.path / "dirty.txt").exists()
    # No upstream, so a bare `git push` can never land on origin/main.
    r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "@{upstream}"], cwd=wt.path, capture_output=True)
    assert r.returncode != 0
    # The desk checkout is untouched.
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=app) == before_branch
    assert (app / "dirty.txt").read_text() == "uncommitted desk work"

    # Calling again reuses the same worktree.
    assert create_worktree_sync(app, wt_root, "fix-bug-abc123") == wt


def test_create_worktree_reattaches_existing_branch(projects, tmp_path):
    app = projects / "app"
    wt_root = tmp_path / "wts"
    wt = create_worktree_sync(app, wt_root, "s1-aaaaaa")
    (wt.path / "work.txt").write_text("progress")
    git("add", ".", cwd=wt.path)
    git("commit", "-qm", "work", cwd=wt.path)
    git("worktree", "remove", str(wt.path), cwd=app)

    again = create_worktree_sync(app, wt_root, "s1-aaaaaa")
    assert (again.path / "work.txt").read_text() == "progress"
