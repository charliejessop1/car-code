"""Shared fixtures: a car-code app on a temp data dir, with temp git projects."""

import subprocess
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from car_code.app import create_app
from car_code.config import Settings
from car_code.core import Core
from car_code.speech import NoSpeech

TOKEN = "test-token"
PROJECTS = ["NotesApp", "mnemo", "HomeLab"]


def git(*args: str, cwd: Path) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                       env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(cwd)})
    return r.stdout.strip()


def make_repo(projects_root: Path, name: str) -> Path:
    """A repo with one commit on main, pushed to a bare origin next to it."""
    origin = projects_root.parent / "origins" / f"{name}.git"
    origin.mkdir(parents=True)
    git("init", "-q", "--bare", "-b", "main", str(origin), cwd=projects_root.parent)
    repo = projects_root / name
    repo.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "README.md").write_text(f"# {name}\n")
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    git("remote", "add", "origin", str(origin), cwd=repo)
    git("push", "-q", "-u", "origin", "main", cwd=repo)
    git("remote", "set-head", "origin", "main", cwd=repo)
    return repo


@dataclass
class FakeDispatcher:
    """Stands in for the real dispatcher in API tests: records what would run."""

    submitted: list[tuple[str, str]] = field(default_factory=list)
    intervals: dict[str, int] = field(default_factory=dict)

    def submit(self, session_id: str, message_id: str) -> None:
        self.submitted.append((session_id, message_id))

    def update_interval(self, session_id: str, value: int) -> None:
        self.intervals[session_id] = value

    def active_session_ids(self) -> list[str]:
        return []

    async def shutdown(self) -> None:
        pass


@dataclass
class Env:
    client: httpx.AsyncClient
    core: Core
    settings: Settings
    tmp: Path

    @property
    def dispatcher(self) -> Any:
        return self.core.dispatcher


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        token=TOKEN,
        data_dir=tmp_path / "data",
        projects_root=tmp_path / "Projects",
        worktree_root=tmp_path / "Projects" / ".car-code",
        speech="none",
        idle_timeout_s=0,
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
def projects(tmp_path: Path) -> list[Path]:
    root = tmp_path / "Projects"
    return [make_repo(root, name) for name in PROJECTS]


async def start_env(
    tmp_path: Path,
    *,
    speech: Any = None,
    proc_factory: Callable[..., Any] | None = None,
    fake_dispatcher: bool = True,
    **overrides: Any,
) -> AsyncIterator[Env]:
    settings = make_settings(tmp_path, **overrides)
    app = create_app(settings, speech=speech or NoSpeech(), proc_factory=proc_factory)
    async with app.router.lifespan_context(app):
        core: Core = app.state.core
        if fake_dispatcher:
            core.dispatcher = FakeDispatcher()  # type: ignore[assignment]
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     headers={"Authorization": f"Bearer {TOKEN}"}) as client:
            yield Env(client, core, settings, tmp_path)
            await core.drain(5)


@pytest_asyncio.fixture
async def env(tmp_path: Path, projects: list[Path]) -> AsyncIterator[Env]:
    async for e in start_env(tmp_path):
        yield e
