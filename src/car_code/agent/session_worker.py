"""One asyncio worker per coding session: owns the Claude process, the progress
ticker, the prompt queue and the merge flag, and turns results into session events.

Per-session state under STATE_DIR/<session_id>/:
- claude-settings.json  the --settings file that installs the guard hook
- allow-merge           the merge flag, present only during an authorised turn
- pending.jsonl         prompts queued behind a busy turn (their messages are already
                        marked done, so they must survive a server restart)
- session.json          the last known Session, so queued prompts can be revived
"""

import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from car_code.agent.claude_proc import (
    Activity,
    ClaudeSpec,
    ControlResponse,
    Exited,
    Init,
    Result,
    hook_settings,
)
from car_code.agent.types import Session, WorkItem
from car_code.agent.worktrees import Worktree, WorktreeError

log = logging.getLogger("car_code.session")

_MARKER = re.compile(r"\[\[\s*needs-answer\s*\]\]\s*$", re.IGNORECASE)
RESTART_TEXT = "The car-code server restarted and lost this turn. Say it again to carry on."
_LOST_CONTEXT_NOTE = (
    "(car-code note: the earlier conversation for this session could not be restored, "
    "so you are starting fresh in the same worktree and branch. Check git log and "
    "git status to see the work done so far.)\n\n"
)


def split_marker(text: str) -> tuple[str, bool]:
    """Strip a trailing [[needs-answer]] marker. Returns (text, needs_answer)."""
    m = _MARKER.search(text)
    if not m:
        return text.strip(), False
    return text[: m.start()].strip(), True


class _SessionLog(logging.LoggerAdapter):
    """Adds session_id while keeping per-call `extra` fields (3.12 adapters drop them)."""

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        kwargs["extra"] = {**(self.extra or {}), **(kwargs.get("extra") or {})}
        return msg, kwargs


class ProcLike(Protocol):
    alive: bool

    async def start(self) -> None: ...
    async def send_user(self, text: str) -> None: ...
    async def request_interrupt(self) -> str: ...
    def sigint(self) -> None: ...
    def events(self) -> Any: ...
    async def wait(self, timeout: float) -> bool: ...
    async def stop(self, grace_s: float = 10.0) -> None: ...


class EventSink(Protocol):
    """Receives the worker's events: progress, question, final, error and status."""

    async def post_event(self, session_id: str, kind: Any, **fields: Any) -> None: ...


@dataclass
class WorkerConfig:
    state_dir: Path
    claude_bin: str
    system_prompt_file: Path
    hook_script: Path
    claude_model: str = ""
    python_bin: str = sys.executable
    # Stop an idle Claude process after this long with no turn (0 = never). The next
    # message respawns it with --resume.
    idle_timeout_s: float = 1800.0
    # Passed to the guard hook so it can refuse git writes to the user's own checkout.
    projects_root: Path | None = None
    worktree_root: Path | None = None
    # Keep ANTHROPIC_* variables in Claude's environment (bills to the API key, not the login).
    allow_api_key: bool = False
    # Comma-separated branches the guard protects; empty keeps its default (main, master).
    protected_branches: str = ""


@dataclass(frozen=True)
class Outgoing:
    text: str
    merge_authorised: bool = False
    message_id: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Outgoing":
        return cls(str(d["text"]), bool(d.get("merge_authorised")), d.get("message_id"))


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


class PendingQueue:
    """Prompts waiting behind a busy turn, mirrored to pending.jsonl on every change.

    Their messages were marked done when queued, so without this a restart would lose them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._items: deque[Outgoing] = deque()

    def load(self) -> None:
        try:
            lines = self.path.read_text().splitlines()
        except FileNotFoundError:
            return
        except OSError:
            log.exception("could not read pending prompts", extra={"path": str(self.path)})
            return
        for line in lines:
            if not line.strip():
                continue
            try:
                self._items.append(Outgoing.from_dict(json.loads(line)))
            except (ValueError, KeyError, TypeError):
                log.warning("skipping a corrupt pending prompt", extra={"path": str(self.path)})

    def _save(self) -> None:
        try:
            if self._items:
                _atomic_write(self.path, "".join(json.dumps(asdict(i)) + "\n" for i in self._items))
            else:
                self.path.unlink(missing_ok=True)
        except OSError:
            log.exception("could not save pending prompts", extra={"path": str(self.path)})

    def append(self, item: Outgoing) -> None:
        self._items.append(item)
        self._save()

    def appendleft(self, item: Outgoing) -> None:
        self._items.appendleft(item)
        self._save()

    def popleft(self) -> Outgoing:
        item = self._items.popleft()
        self._save()
        return item

    def clear(self) -> None:
        self._items.clear()
        self._save()

    def __iter__(self) -> Iterator[Outgoing]:
        return iter(list(self._items))

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)


class SessionWorker:
    TICK_S = 1.0
    INTERRUPT_SOFT_S = 4.0  # control_request interrupt, then SIGINT
    INTERRUPT_TOTAL_S = 10.0
    SHUTDOWN_POST_S = 5.0  # posting budget when the server stops
    MAX_ACTIVITY = 60

    def __init__(
        self,
        session: Session,
        *,
        sink: EventSink,
        config: WorkerConfig,
        proc_factory: Callable[[ClaudeSpec], ProcLike],
        prepare_worktree: Callable[[Session], Awaitable[Worktree]],
    ) -> None:
        self.session = session
        self.id = session.id
        self.sink = sink
        self.config = config
        self.proc_factory = proc_factory
        self.prepare_worktree = prepare_worktree

        self.claude_session_id = session.claude_session_id
        self.branch = session.branch
        self.worktree = Path(session.worktree) if session.worktree else None

        self.log = _SessionLog(log, {"session_id": self.id})
        self.state_path = config.state_dir / self.id
        self.merge_flag = self.state_path / "allow-merge"
        self.snapshot_path = self.state_path / "session.json"

        self.proc: ProcLike | None = None
        self._busy = False
        self._idle_since = time.monotonic()
        self.ended = False
        self.pending = PendingQueue(self.state_path / "pending.jsonl")
        self.pending.load()
        self.activity: list[str] = []

        self._lock = asyncio.Lock()
        self._turn_over = asyncio.Event()
        self._interrupting = False
        self._stopping = False  # `end` in progress
        self._shutting_down = False  # the server is stopping
        self._lost_turn = False
        self._spawn_resumed = False
        self._saw_init = False
        self._resume_failed = False
        self._last_sent: Outgoing | None = None
        self._last_progress = time.monotonic()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._ticker: asyncio.Task[None] | None = None
        self._reader: asyncio.Task[Any] | None = None
        self._idle_task: asyncio.Task[Any] | None = None
        # Held while a progress event is in flight, so a turn's final/question can't
        # overtake it (progress is condensed with an LLM, which takes a moment).
        self._progress_lock = asyncio.Lock()
        # Serialises event delivery so events land in the order they were posted.
        self._send_lock = asyncio.Lock()

    # -- public API ---------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._busy

    @busy.setter
    def busy(self, value: bool) -> None:
        if self._busy and not value:
            self._idle_since = time.monotonic()
        self._busy = value

    @property
    def active(self) -> bool:
        """A turn in progress or a live Claude process."""
        return not self.ended and (self.busy or bool(self.proc and self.proc.alive))

    async def handle(self, work: WorkItem) -> tuple[bool, str | None]:
        """Process one driver message. Returns (ok, error) for the message's final state."""
        async with self._lock:
            if self.ended:
                return False, "session already ended"
            self._adopt(work.session)
            if work.kind == "end":
                await self._end_locked()
                return True, None
            if work.kind not in ("prompt", "interrupt"):
                return False, f"unknown work kind {work.kind!r}"

            text = (work.text or "").strip()
            if not text:
                return False, "empty message"
            try:
                await self._ensure_worktree()
            except WorktreeError as e:
                self.log.warning("worktree setup failed: %s", e)
                await self._post("error", text=str(e))
                return False, str(e)
            except Exception as e:
                self.log.exception("worktree setup crashed")
                await self._post("error", text="I couldn't set up a git worktree for this session.")
                return False, f"worktree setup failed: {e!r}"

            self._save_snapshot()
            item = Outgoing(text, work.merge_authorised, work.message_id)
            if work.kind == "interrupt" and self.busy:
                await self._interrupt_locked()
                self.pending.appendleft(item)
            else:
                self.pending.append(item)
            try:
                await self._drain_locked()
            except Exception as e:
                self.log.exception("could not hand the message to Claude")
                self.busy = False
                await self._post("error", text="I couldn't start Claude Code.", status="error")
                return False, f"claude start/send failed: {e}"
            return True, None

    async def resume_pending(self) -> None:
        """After a restart: send prompts that were queued (and acked) before it."""
        async with self._lock:
            if self.ended or self.busy or not self.pending or self._shutting_down:
                return
            self.log.info("reviving queued prompts after a restart", extra={"count": len(self.pending)})
            try:
                await self._ensure_worktree()
            except Exception as e:
                self.log.warning("could not restore the worktree for queued prompts: %r", e)
                await self._post("error", text="The server restarted and couldn't restore this "
                                 "session's worktree, so your queued message is still waiting.")
                return
            try:
                await self._drain_locked()
            except Exception:
                self.log.exception("failed to send revived prompt")
                self.busy = False
                await self._post("error", text="I couldn't pass your queued message to Claude Code.", status="error")

    async def shutdown(self) -> None:
        """The server is stopping: stop the process but leave the session resumable.

        A result that arrives while the process stops is posted normally. A turn still
        running when the process is gone is reported as lost. Queued prompts stay in
        pending.jsonl for the next start."""
        self._shutting_down = True
        if self._ticker:
            self._ticker.cancel()
        proc = self.proc
        if proc:
            await proc.stop(10)
            reader = self._reader
            if reader and not reader.done():
                try:
                    await asyncio.wait_for(asyncio.shield(reader), 5)
                except Exception:
                    pass
        self._remove_flag()
        lost = (self._lost_turn or self.busy) and not self.ended
        self.busy = False

        if lost:
            try:
                await asyncio.wait_for(self._post("error", text=RESTART_TEXT, status="error"),
                                       self.SHUTDOWN_POST_S)
            except TimeoutError:
                self.log.warning("could not report the lost turn before stopping")
        for task in list(self._tasks):
            task.cancel()

    # -- session / worktree -------------------------------------------------

    def _adopt(self, s: Session) -> None:
        self.session = s
        if s.claude_session_id and not self.claude_session_id:
            self.claude_session_id = s.claude_session_id
        if s.branch and not self.branch:
            self.branch = s.branch
        if s.worktree and not self.worktree:
            self.worktree = Path(s.worktree)

    async def _ensure_worktree(self) -> None:
        if self.worktree and self.worktree.is_dir():
            return
        session = self.session.model_copy(update={"branch": self.branch})
        wt = await self.prepare_worktree(session)
        self.worktree, self.branch = wt.path, wt.branch
        self._save_snapshot()
        # The "working" status with branch/worktree is posted by _send_locked right after.

    def _save_snapshot(self) -> None:
        """Remember the session (with what this worker learnt) for reviving queued prompts."""
        snap = self.session.model_copy(update={
            "claude_session_id": self.claude_session_id,
            "branch": self.branch,
            "worktree": str(self.worktree) if self.worktree else None,
        })
        try:
            _atomic_write(self.snapshot_path, snap.model_dump_json(warnings=False))
        except OSError:
            self.log.exception("could not save the session snapshot")

    # -- process lifecycle --------------------------------------------------

    def _write_settings(self) -> Path:
        self.state_path.mkdir(parents=True, exist_ok=True)
        path = self.state_path / "claude-settings.json"
        path.write_text(json.dumps(hook_settings(self.config.python_bin, self.config.hook_script), indent=2))
        return path

    async def _spawn_locked(self) -> None:
        assert self.worktree is not None
        spec = ClaudeSpec(
            claude_bin=self.config.claude_bin,
            cwd=self.worktree,
            system_prompt_file=self.config.system_prompt_file,
            settings_file=self._write_settings(),
            merge_flag_path=self.merge_flag,
            resume_id=self.claude_session_id,
            model=self.config.claude_model or None,
            projects_root=self.config.projects_root,
            worktree_root=self.config.worktree_root,
            allow_api_key=self.config.allow_api_key,
            protected_branches=self.config.protected_branches or None,
        )
        proc = self.proc_factory(spec)
        await proc.start()
        self.proc = proc
        self._idle_since = time.monotonic()
        self._spawn_resumed = bool(self.claude_session_id)
        self._saw_init = False
        self._resume_failed = False
        self._lost_turn = False
        self._reader = self._spawn(self._read_loop(proc))
        if self._ticker is None or self._ticker.done():
            self._ticker = asyncio.create_task(self._tick_loop())
        self.log.info("spawned claude", extra={"resume": self.claude_session_id})

    async def _send_locked(self, item: Outgoing) -> None:
        if not (self.proc and self.proc.alive):
            await self._spawn_locked()
        assert self.proc is not None
        if item.merge_authorised:
            self._write_flag()
        else:
            self._remove_flag()
        self.busy = True
        self._turn_over.clear()
        self._last_sent = item
        self._last_progress = time.monotonic()
        # Post "working" before writing, so it can't overtake this turn's final status.
        await self._post(
            "status",
            status="working",
            branch=self.branch,
            worktree=str(self.worktree) if self.worktree else None,
            claude_session_id=self.claude_session_id,
        )
        await self.proc.send_user(item.text)
        self.log.info("sent message to claude", extra={"merge_authorised": item.merge_authorised})

    async def _drain_locked(self) -> None:
        while not self.busy and self.pending and not self.ended and not self._shutting_down:
            await self._send_locked(self.pending.popleft())

    async def _drain_task(self) -> None:
        async with self._lock:
            try:
                await self._drain_locked()
            except Exception:
                self.log.exception("failed to send queued message")
                self.busy = False
                await self._post("error", text="I couldn't pass your queued message to Claude Code.", status="error")

    async def _wait_turn_over(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._turn_over.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def _interrupt_locked(self) -> None:
        proc = self.proc
        self._interrupting = True
        try:
            if proc and proc.alive:
                used_sigint = False
                try:
                    await proc.request_interrupt()
                except Exception:
                    self.log.warning("control interrupt failed; falling back to SIGINT")
                done = await self._wait_turn_over(self.INTERRUPT_SOFT_S)
                if not done and proc.alive:
                    used_sigint = True
                    proc.sigint()
                    done = await self._wait_turn_over(self.INTERRUPT_TOTAL_S - self.INTERRUPT_SOFT_S)
                if used_sigint or not done:
                    # SIGINT makes the CLI exit after its result; never write to a dying process.
                    if not await proc.wait(3):
                        await proc.stop(2)
                    self.proc = None
            self.log.info("interrupted turn", extra={"process_kept": self.proc is not None})
        finally:
            self._interrupting = False
            self.busy = False
            self.activity.clear()
            self._remove_flag()

    async def _end_locked(self) -> None:
        self._stopping = True
        proc = self.proc
        if proc:
            if self.busy and proc.alive:
                try:
                    await proc.request_interrupt()
                    await self._wait_turn_over(5)
                except Exception:
                    pass
            await proc.stop(10)
        self.proc = None
        self.ended = True
        self.busy = False
        self.pending.clear()
        if self._ticker:
            self._ticker.cancel()
        self._remove_flag()
        await self._post("status", status="ended")
        self.log.info("session ended; worktree left on disk", extra={"worktree": str(self.worktree)})

    # -- stream handling ----------------------------------------------------

    async def _read_loop(self, proc: ProcLike) -> None:
        try:
            async for ev in proc.events():
                match ev:
                    case Init():
                        await self._on_init(proc, ev)
                    case Activity(line=line):
                        if proc is self.proc:
                            self._add_activity(line)
                    case Result():
                        await self._on_result(proc, ev)
                    case ControlResponse():
                        self.log.debug("control response", extra={"ok": ev.ok})
                    case Exited():
                        await self._on_exit(proc, ev)
        except Exception:
            self.log.exception("reader crashed")
            if proc is self.proc and not self.ended:
                self.busy = False
                self._turn_over.set()
                await self._post("error", text="I lost track of Claude Code's output.", status="error")

    async def _on_init(self, proc: ProcLike, ev: Init) -> None:
        if proc is not self.proc:
            return
        self._saw_init = True
        if ev.api_key_source not in (None, "none"):
            if not self.config.allow_api_key:
                self.log.warning("claude is not using the subscription login",
                                 extra={"api_key_source": ev.api_key_source})
        if ev.session_id != self.claude_session_id:
            self.claude_session_id = ev.session_id
            self._save_snapshot()
            await self._post("status", status="working", claude_session_id=ev.session_id)

    def _add_activity(self, line: str) -> None:
        if self.activity and self.activity[-1] == line:
            return
        self.activity.append(line)
        if len(self.activity) > self.MAX_ACTIVITY:
            del self.activity[: len(self.activity) - self.MAX_ACTIVITY]

    async def _on_result(self, proc: ProcLike, ev: Result) -> None:
        if proc is not self.proc:
            return
        self._remove_flag()
        self.activity.clear()
        if self._interrupting or self._stopping:
            self.busy = False
            self._turn_over.set()
            return
        if ev.is_error and self._spawn_resumed and not self._saw_init and not ev.num_turns:
            # --resume found no conversation (verified: is_error, num_turns 0, then exit 1).
            self.log.warning("resume failed; will start a fresh conversation", extra={"resume": self.claude_session_id})
            self._resume_failed = True
            return  # _on_exit resends the message
        self.busy = False
        self._turn_over.set()
        async with self._progress_lock:
            pass  # let an in-flight progress ping land first

        if ev.is_error:
            detail = ev.text.strip()[:300]
            text = "Claude Code hit an error" + (f": {detail}" if detail else ".")
            await self._post("error", text=text, status="error")
        else:
            body, needs_answer = split_marker(ev.text)
            if needs_answer:
                await self._post("question", text=body or "I have a question.", status="needs_answer")
            else:
                await self._post("final", text=body or "Done.", status="done")
        if self.pending and not self._shutting_down:
            self._spawn(self._drain_task())

    async def _on_exit(self, proc: ProcLike, ev: Exited) -> None:
        self.log.info("claude exited", extra={"returncode": ev.returncode})
        if proc is not self.proc:
            return
        self.proc = None
        self._remove_flag()
        if self._resume_failed and self._last_sent and not self._stopping and not self._shutting_down:
            self.claude_session_id = None
            self._resume_failed = False
            self.busy = False
            last = self._last_sent
            self.pending.appendleft(Outgoing(_LOST_CONTEXT_NOTE + last.text, last.merge_authorised))
            self._spawn(self._drain_task())
            return
        was_busy = self.busy
        self.busy = False
        self._turn_over.set()
        if self._shutting_down:
            self._lost_turn = self._lost_turn or was_busy
            return
        if self._interrupting or self._stopping or self.ended:
            return
        if was_busy:
            tail = ev.stderr_tail.strip().splitlines()[-1:] if ev.stderr_tail else []
            self.log.error("claude exited mid-turn", extra={"returncode": ev.returncode, "stderr": tail})
            await self._post("error", text="Claude Code stopped unexpectedly.", status="error")
        if self.pending:
            self._spawn(self._drain_task())

    # -- progress -----------------------------------------------------------

    async def _tick_loop(self) -> None:
        while not self.ended and not self._shutting_down:
            await asyncio.sleep(self.TICK_S)
            now = time.monotonic()
            self._maybe_stop_idle(now)
            if self.proc is None and not self.busy:
                return  # restarted by the next spawn
            interval = self.session.progress_interval_s
            if interval <= 0:
                self._last_progress = now
                continue
            if now - self._last_progress < interval:
                continue
            self._last_progress = now
            if self.activity and self.busy:
                lines, self.activity = self.activity, []
                async with self._progress_lock:
                    if self.busy:  # the turn may have ended while we waited
                        await self._post("progress", activity=lines)

    # -- idle processes -----------------------------------------------------

    def _maybe_stop_idle(self, now: float) -> None:
        timeout = self.config.idle_timeout_s
        if (
            timeout > 0
            and self.proc is not None
            and not self.busy
            and not self.pending
            and not self._lock.locked()
            and now - self._idle_since >= timeout
            and (self._idle_task is None or self._idle_task.done())
        ):
            self._idle_task = self._spawn(self._stop_idle())

    async def _stop_idle(self) -> None:
        """Close an idle Claude process. The session keeps its status; the next message
        respawns it with --resume."""
        async with self._lock:
            proc = self.proc
            if (proc is None or self.busy or self.pending or self.ended or self._shutting_down
                    or time.monotonic() - self._idle_since < self.config.idle_timeout_s):
                return
            self.log.info("claude idle; stopping it until the next message",
                          extra={"idle_s": round(time.monotonic() - self._idle_since)})
            self.proc = None  # _on_exit ignores a process that is no longer current
            self._remove_flag()
            await proc.stop(10)

    # -- helpers ------------------------------------------------------------

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _write_flag(self) -> None:
        self.state_path.mkdir(parents=True, exist_ok=True)
        self.merge_flag.write_text(datetime.now(timezone.utc).isoformat() + "\n")

    def _remove_flag(self) -> None:
        self.merge_flag.unlink(missing_ok=True)

    async def _post(self, kind: str, **fields: Any) -> None:
        """Deliver an event to the sink, in order. Never raises: a failed event is logged
        and dropped (the sink writes to the local database, so failures are rare)."""
        fields = {k: v for k, v in fields.items() if v is not None}
        async with self._send_lock:
            try:
                await self.sink.post_event(self.id, kind, **fields)
            except Exception:
                self.log.exception("could not record an event", extra={"kind": kind})
