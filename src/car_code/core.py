"""The shared application state: settings, database, speech provider and dispatcher."""

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from car_code.agent.worktrees import list_projects
from car_code.config import Settings
from car_code.speech import SpeechProvider

if TYPE_CHECKING:
    from car_code.dispatcher import Dispatcher

log = logging.getLogger("car_code.core")


class Core:
    PROJECTS_TTL_S = 30.0

    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        sessionmaker: async_sessionmaker[AsyncSession],
        speech: SpeechProvider,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.sessionmaker = sessionmaker
        self.speech = speech
        self.dispatcher: "Dispatcher | None" = None
        self._projects: list[str] = []
        self._projects_at = 0.0
        self._tasks: set[asyncio.Task[Any]] = set()

    async def projects(self) -> list[str]:
        """Git repos (with an origin) directly under PROJECTS_ROOT, cached briefly."""
        now = time.monotonic()
        if now - self._projects_at > self.PROJECTS_TTL_S:
            self._projects = await list_projects(self.settings.projects_root)
            self._projects_at = now
        return self._projects

    def spawn(self, coro: Coroutine[Any, Any, Any], name: str = "") -> asyncio.Task[Any]:
        """Run a background task, keep a reference to it, and log it if it crashes."""
        task = asyncio.create_task(coro, name=name or None)
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("background task failed", exc_info=t.exception(), extra={"task": name})

        task.add_done_callback(done)
        return task

    async def drain(self, timeout: float = 5.0) -> None:
        """Wait for background tasks (tests, shutdown)."""
        deadline = time.monotonic() + timeout
        while self._tasks and time.monotonic() < deadline:
            await asyncio.wait(set(self._tasks), timeout=max(0.0, deadline - time.monotonic()))
