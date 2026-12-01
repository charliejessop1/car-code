"""Hands queued driver messages to their session's worker, in order, in-process.

One consumer task per session drains that session's queue, so a session's messages
are handled in the order they were queued while sessions run in parallel. After a
worker has handled a message, the message is marked `done` or `failed`; a finished
`end` message marks its session `ended`.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from car_code.agent.claude_proc import ClaudeProcess, ClaudeSpec
from car_code.agent.session_worker import ProcLike, SessionWorker, WorkerConfig
from car_code.agent.types import Session, WorkItem
from car_code.agent.worktrees import Worktree, create_worktree, resolve_project, session_slug
from car_code.core import Core
from car_code.models import CodingMessage, CodingSession, utcnow
from car_code.sessions import ENDED_STATUSES, SESSION_ENDED, EventRecorder, recover

log = logging.getLogger("car_code.dispatcher")


def session_snapshot(s: CodingSession) -> Session:
    return Session(
        id=s.id,
        title=s.title,
        project_dir=s.project_dir,
        branch=s.branch,
        worktree=s.worktree,
        claude_session_id=s.claude_session_id,
        status=s.status,
        progress_interval_s=s.progress_interval_s,
        last_activity_at=s.last_activity_at,
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


class Dispatcher:
    def __init__(
        self,
        core: Core,
        proc_factory: Callable[[ClaudeSpec], ProcLike] | None = None,
    ) -> None:
        self.core = core
        settings = core.settings
        self.proc_factory = proc_factory or (lambda spec: ClaudeProcess(spec))
        self.sink = EventRecorder(core)
        self.worker_config = WorkerConfig(
            state_dir=settings.state_dir,
            claude_bin=settings.claude_bin,
            system_prompt_file=settings.prompt_file,
            hook_script=settings.hook_script,
            claude_model=settings.claude_model,
            idle_timeout_s=float(settings.idle_timeout_s),
            projects_root=settings.projects_root,
            worktree_root=settings.worktree_root,
            allow_api_key=settings.allow_api_key,
            protected_branches=settings.protected_branches,
        )
        self.workers: dict[str, SessionWorker] = {}
        self._queues: dict[str, asyncio.Queue[str]] = {}
        self._consumers: dict[str, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False

    # -- start / stop ----------------------------------------------------------

    async def start(self) -> None:
        """Recover from the last run: report lost turns, revive queued prompts, and
        hand over messages that were queued but never delivered."""
        _, queued = await recover(self.core)
        self.revive_pending()
        async with self.core.sessionmaker() as db:
            for mid in queued:
                msg = await db.get(CodingMessage, mid)
                if msg is not None:
                    self.submit(msg.session_id, msg.id)

    async def shutdown(self) -> None:
        """Stop accepting work, then let every worker stop its Claude process. A turn
        still running is reported to the driver as lost."""
        self._stopping = True
        for task in list(self._consumers.values()):
            task.cancel()
        await asyncio.gather(*self._consumers.values(), return_exceptions=True)
        await asyncio.gather(*(w.shutdown() for w in list(self.workers.values())), return_exceptions=True)

    # -- public API --------------------------------------------------------------

    def submit(self, session_id: str, message_id: str) -> None:
        """Queue a message (in state `queued`) for its session's worker."""
        if self._stopping:
            return
        q = self._queues.setdefault(session_id, asyncio.Queue())
        q.put_nowait(message_id)
        task = self._consumers.get(session_id)
        if task is None or task.done():
            self._consumers[session_id] = asyncio.create_task(self._consume(session_id))

    def update_interval(self, session_id: str, progress_interval_s: int) -> None:
        worker = self.workers.get(session_id)
        if worker is not None:
            worker.session = worker.session.model_copy(update={"progress_interval_s": progress_interval_s})

    def active_session_ids(self) -> list[str]:
        return [sid for sid, w in self.workers.items() if w.active]

    async def idle(self) -> None:
        """Wait until every queued message has been handed over (tests)."""
        while any(not t.done() for t in self._consumers.values()):
            await asyncio.gather(*self._consumers.values(), return_exceptions=True)

    # -- workers -------------------------------------------------------------------

    async def _prepare_worktree(self, session: Session) -> Worktree:
        settings = self.core.settings
        repo = resolve_project(settings.projects_root, session.project_dir)
        prefix = settings.branch_prefix
        if session.branch and session.branch.startswith(prefix):
            slug = session.branch.removeprefix(prefix)
        else:
            slug = session_slug(session.title, session.id)
        return await create_worktree(repo, settings.worktree_root, slug, prefix)

    def _worker_for(self, session: Session) -> SessionWorker:
        worker = self.workers.get(session.id)
        if worker is None or worker.ended:
            worker = SessionWorker(
                session,
                sink=self.sink,
                config=self.worker_config,
                proc_factory=self.proc_factory,
                prepare_worktree=self._prepare_worktree,
            )
            self.workers[session.id] = worker
        return worker

    def revive_pending(self) -> list[str]:
        """Recreate workers for sessions that still have queued prompts
        (STATE_DIR/<id>/pending.jsonl) and send them. Returns the revived session ids."""
        root = self.core.settings.state_dir
        revived: list[str] = []
        if not root.is_dir():
            return revived
        for d in sorted(root.iterdir()):
            pending, snapshot = d / "pending.jsonl", d / "session.json"
            try:
                if not (pending.is_file() and pending.stat().st_size and snapshot.is_file()):
                    continue
                session = Session.model_validate_json(snapshot.read_text())
            except Exception:
                log.exception("could not read saved session state", extra={"path": str(d)})
                continue
            if session.id in self.workers:
                continue
            worker = self._worker_for(session)
            if worker.pending:
                log.info("reviving queued prompts", extra={"session_id": session.id, "count": len(worker.pending)})
                task = asyncio.ensure_future(worker.resume_pending())
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                revived.append(session.id)
        return revived

    # -- consuming -----------------------------------------------------------------

    async def _consume(self, session_id: str) -> None:
        q = self._queues[session_id]
        while not q.empty():
            message_id = q.get_nowait()
            try:
                await self._handle(message_id)
            except Exception:
                log.exception("could not hand a message to its session",
                              extra={"session_id": session_id, "message_id": message_id})

    async def _handle(self, message_id: str) -> None:
        async with self.core.sessionmaker() as db:
            msg = await db.get(CodingMessage, message_id)
            if msg is None or msg.state != "queued":
                return
            s = await db.get(CodingSession, msg.session_id)
            if s is None:
                return
            if s.status in ENDED_STATUSES and msg.kind != "end":
                msg.state, msg.error, msg.updated_at = "failed", SESSION_ENDED, utcnow()
                await db.commit()
                return
            item = WorkItem(
                message_id=msg.id,
                session_id=s.id,
                kind=msg.kind,
                text=msg.text,
                merge_authorised=msg.merge_authorised,
                session=session_snapshot(s),
            )
        extra = {"session_id": item.session_id, "message_id": item.message_id, "kind": item.kind}
        log.info("handing message to the agent", extra=extra)
        try:
            worker = self._worker_for(item.session)
            ok, error = await worker.handle(item)
        except Exception as e:
            log.exception("session worker failed", extra=extra)
            ok, error = False, f"internal error: {e!r}"
        if item.kind == "end" or (item.session_id in self.workers and self.workers[item.session_id].ended):
            self.workers.pop(item.session_id, None)
        await self._finish(item, ok, error)

    async def _finish(self, item: WorkItem, ok: bool, error: str | None) -> None:
        async with self.core.sessionmaker() as db:
            msg = await db.get(CodingMessage, item.message_id)
            if msg is None:
                return
            now = utcnow()
            msg.state = "done" if ok else "failed"
            msg.error = None if ok else (error or "The agent reported a failure")[:2000]
            msg.updated_at = now
            if ok and msg.kind == "end":
                s = await db.get(CodingSession, msg.session_id)
                if s is not None and s.status != "ended":
                    s.status = "ended"
                    s.updated_at = now
            await db.commit()
        log.info("message handled", extra={"message_id": item.message_id, "ok": ok, "error": error})
