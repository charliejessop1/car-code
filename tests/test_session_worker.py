"""SessionWorker logic with a fake Claude process and a fake event sink."""

import asyncio
import itertools
from pathlib import Path

import pytest

from car_code.agent.claude_proc import Activity, ClaudeSpec, ControlResponse, Exited, Init, Result
from car_code.agent.session_worker import RESTART_TEXT, SessionWorker, WorkerConfig, split_marker
from car_code.agent.types import Session, WorkItem
from car_code.agent.worktrees import Worktree, WorktreeError, resolve_project

SID = "3f2a9c1e-1111-4000-8000-000000000000"
_message_ids = itertools.count(1)


# -- marker -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "body", "needs"),
    [
        ("All done. Tests pass.", "All done. Tests pass.", False),
        ("Which DB?\n1. Postgres\n2. SQLite\n[[needs-answer]]", "Which DB?\n1. Postgres\n2. SQLite", True),
        ("Shall I merge? [[needs-answer]]  \n\n", "Shall I merge?", True),
        ("Merge? [[ needs-answer ]]", "Merge?", True),
        ("[[needs-answer]] then more text", "[[needs-answer]] then more text", False),
        ("[[needs-answer]]", "", True),
    ],
)
def test_split_marker(text, body, needs):
    assert split_marker(text) == (body, needs)


# -- fakes ------------------------------------------------------------------------


class FakeProc:
    def __init__(self, spec: ClaudeSpec, behaviour: dict) -> None:
        self.spec = spec
        self.behaviour = behaviour
        self.sent: list[str] = []
        self.alive = False
        self.interrupts = 0
        self.sigints = 0
        self.stopped = False
        self.merge_flag_seen: list[bool] = []
        self._q: asyncio.Queue = asyncio.Queue()
        self._exited = asyncio.Event()

    async def start(self) -> None:
        self.alive = True

    async def send_user(self, text: str) -> None:
        self.sent.append(text)
        self.merge_flag_seen.append(self.spec.merge_flag_path.exists())

    def emit(self, ev) -> None:
        self._q.put_nowait(ev)

    def exit(self, rc: int = 0) -> None:
        if self.alive:
            self.alive = False
            self.emit(Exited(rc))

    async def request_interrupt(self) -> str:
        self.interrupts += 1
        if self.behaviour.get("control_interrupt_works", True):
            self.emit(ControlResponse("r", True))
            self.emit(Result("", True, "sid", "error_during_execution"))
        return "r"

    def sigint(self) -> None:
        self.sigints += 1
        self.emit(Result("", True, "sid", "error_during_execution"))
        self.exit(0)

    async def events(self):
        while True:
            ev = await self._q.get()
            if isinstance(ev, Exited):
                self._exited.set()
            yield ev
            if isinstance(ev, Exited):
                return

    async def wait(self, timeout: float) -> bool:
        if not self.alive:
            return True
        try:
            await asyncio.wait_for(self._exited.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def stop(self, grace_s: float = 10.0) -> None:
        self.stopped = True
        if self.alive and self.behaviour.get("result_on_stop"):
            # The CLI finished its turn after stdin closed.
            self.emit(Result(self.behaviour["result_on_stop"], False, "sid"))
        self.exit(0)


class FakeSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.hang = False

    async def post_event(self, session_id, kind, **fields):
        assert session_id == SID
        if self.hang:
            await asyncio.sleep(3600)
        self.events.append((kind, fields))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]

    def last(self, kind: str) -> dict:
        return [f for k, f in self.events if k == kind][-1]


class Harness:
    def __init__(self, tmp_path: Path, session: Session | None = None, behaviour: dict | None = None,
                 prepare=None, idle_timeout_s: float = 1800.0) -> None:
        self.tmp = tmp_path
        self.sink = FakeSink()
        self.procs: list[FakeProc] = []
        self.behaviour = behaviour or {}
        self.prepared: list[Session] = []
        self.session = session or Session(id=SID, title="Fix the bug", project_dir="app", progress_interval_s=0)
        self.worker = SessionWorker(
            self.session,
            sink=self.sink,
            config=WorkerConfig(
                state_dir=tmp_path / "state",
                claude_bin="claude",
                system_prompt_file=tmp_path / "p.md",
                hook_script=tmp_path / "guard.py",
                python_bin="/py",
                idle_timeout_s=idle_timeout_s,
                projects_root=tmp_path / "Projects",
                worktree_root=tmp_path / "Projects" / ".car",
            ),
            proc_factory=self._factory,
            prepare_worktree=prepare or self._prepare,
        )

    def _factory(self, spec: ClaudeSpec) -> FakeProc:
        p = FakeProc(spec, self.behaviour)
        self.procs.append(p)
        return p

    async def _prepare(self, session: Session) -> Worktree:
        self.prepared.append(session)
        path = self.tmp / "wt"
        path.mkdir(exist_ok=True)
        return Worktree(path, "car/fix-the-bug-3f2a9c")

    @property
    def proc(self) -> FakeProc:
        return self.procs[-1]

    def work(self, kind: str = "prompt", text: str | None = "do it", merge: bool = False,
             session: Session | None = None, message_id: str | None = None) -> WorkItem:
        return WorkItem(message_id=message_id or f"m{next(_message_ids)}", session_id=SID, kind=kind,
                        text=text, merge_authorised=merge, session=session or self.session)


async def settle(n: int = 20) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# -- tests ------------------------------------------------------------------------


async def test_first_prompt_sets_up_worktree_and_reports_final(tmp_path):
    h = Harness(tmp_path)
    ok, err = await h.worker.handle(h.work(text="add a health check"))
    assert (ok, err) == (True, None)
    assert len(h.prepared) == 1
    status = h.sink.events[0]
    assert status == ("status", {"status": "working", "branch": "car/fix-the-bug-3f2a9c",
                                 "worktree": str(tmp_path / "wt")})
    assert h.proc.spec.resume_id is None
    assert h.proc.spec.cwd == tmp_path / "wt"
    assert h.proc.spec.merge_flag_path == tmp_path / "state" / SID / "allow-merge"
    assert h.proc.spec.projects_root == tmp_path / "Projects"
    assert h.proc.spec.worktree_root == tmp_path / "Projects" / ".car"
    assert (tmp_path / "state" / SID / "claude-settings.json").exists()
    assert h.proc.sent == ["add a health check"]
    assert h.worker.busy

    h.proc.emit(Init("claude-sid-1", "none"))
    h.proc.emit(Activity("Edit app.py"))
    await settle()
    assert h.sink.last("status")["claude_session_id"] == "claude-sid-1"
    assert h.worker.activity == ["Edit app.py"]

    h.proc.emit(Result("Added the health check. Tests pass.", False, "claude-sid-1"))
    await settle()
    assert h.sink.events[-1] == ("final", {"text": "Added the health check. Tests pass.", "status": "done"})
    assert not h.worker.busy
    assert h.worker.activity == []


async def test_needs_answer_marker_becomes_question(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work())
    h.proc.emit(Result("1. Which table?\n2. Soft delete?\n[[needs-answer]]\n", False, "s"))
    await settle()
    assert h.sink.events[-1] == ("question", {"text": "1. Which table?\n2. Soft delete?", "status": "needs_answer"})


async def test_error_result_becomes_error_event(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work())
    h.proc.emit(Init("s"))
    h.proc.emit(Result("API overloaded", True, "s", "error_during_execution", num_turns=2))
    await settle()
    kind, fields = h.sink.events[-1]
    assert kind == "error" and "API overloaded" in fields["text"] and fields["status"] == "error"


async def test_prompt_while_busy_is_queued_until_result(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work(text="first"))
    ok, _ = await h.worker.handle(h.work(text="second"))
    assert ok
    assert h.proc.sent == ["first"]
    assert list(h.worker.pending)[0].text == "second"
    h.proc.emit(Result("done one", False, "s"))
    await settle()
    assert h.proc.sent == ["first", "second"]
    assert h.worker.busy
    assert len(h.procs) == 1


async def test_interrupt_uses_control_request_and_keeps_process(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work(text="build it"))
    h.proc.emit(Init("s"))
    await settle()
    ok, _ = await h.worker.handle(h.work(kind="interrupt", text="stop, use sqlite instead"))
    assert ok
    assert h.proc.interrupts == 1 and h.proc.sigints == 0
    assert len(h.procs) == 1
    assert h.proc.sent == ["build it", "stop, use sqlite instead"]
    # The interrupted turn's is_error result is not reported to the driver.
    assert "error" not in h.sink.kinds()
    assert h.worker.busy


async def test_interrupt_falls_back_to_sigint_and_resumes(tmp_path):
    h = Harness(tmp_path, behaviour={"control_interrupt_works": False})
    h.worker.INTERRUPT_SOFT_S = 0.05
    h.worker.INTERRUPT_TOTAL_S = 0.5
    await h.worker.handle(h.work(text="build it"))
    first = h.proc
    first.emit(Init("claude-sid-9"))
    await settle()
    await h.worker.handle(h.work(kind="interrupt", text="actually stop"))
    assert first.sigints == 1
    assert len(h.procs) == 2
    assert h.proc.spec.resume_id == "claude-sid-9"
    assert h.proc.sent == ["actually stop"]
    await settle()
    assert "error" not in h.sink.kinds()


async def test_interrupt_while_idle_is_just_sent(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work(text="one"))
    h.proc.emit(Result("ok", False, "s"))
    await settle()
    await h.worker.handle(h.work(kind="interrupt", text="two"))
    assert h.proc.interrupts == 0
    assert h.proc.sent == ["one", "two"]


async def test_merge_flag_lifecycle(tmp_path):
    h = Harness(tmp_path)
    flag = tmp_path / "state" / SID / "allow-merge"
    await h.worker.handle(h.work(text="yes, merge it", merge=True))
    assert h.proc.merge_flag_seen == [True]
    assert flag.exists()
    h.proc.emit(Result("Merged and pushed.", False, "s"))
    await settle()
    assert not flag.exists()

    await h.worker.handle(h.work(text="now tidy up"))
    assert h.proc.merge_flag_seen == [True, False]


async def test_missing_project_posts_error_and_fails_ack(tmp_path):
    root = tmp_path / "Projects"
    root.mkdir()

    async def prepare(session: Session) -> Worktree:
        resolve_project(root, session.project_dir)
        raise AssertionError("unreachable")

    session = Session(id=SID, title="t", project_dir=None)
    h = Harness(tmp_path, session=session, prepare=prepare)
    ok, err = await h.worker.handle(h.work())
    assert not ok and "no project" in err
    assert h.sink.events == [("error", {"text": err})]  # spoken to the driver, no status change
    assert h.procs == []

    (root / "notes").mkdir()
    h2 = Harness(tmp_path, session=Session(id=SID, title="t", project_dir="notes"), prepare=prepare)
    ok, err = await h2.worker.handle(h2.work())
    assert not ok and "isn't a git repository" in err


async def test_end_stops_process_and_posts_ended(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work())
    h.proc.emit(Result("done", False, "s"))
    await settle()
    ok, _ = await h.worker.handle(h.work(kind="end", text=None))
    assert ok
    assert h.proc.stopped
    assert h.sink.events[-1] == ("status", {"status": "ended"})
    assert h.worker.ended and not h.worker.active
    assert (tmp_path / "wt").is_dir()  # worktree left on disk
    ok, _ = await h.worker.handle(h.work())
    assert not ok


async def test_progress_ticker_posts_activity_and_resets(tmp_path):
    session = Session(id=SID, title="t", project_dir="app").model_copy(update={"progress_interval_s": 0.1})
    h = Harness(tmp_path, session=session)
    h.worker.TICK_S = 0.01
    await h.worker.handle(h.work(session=session))
    h.proc.emit(Activity("Read README.md"))
    h.proc.emit(Activity("Bash: pytest -q"))
    await asyncio.sleep(0.3)
    progress = [f for k, f in h.sink.events if k == "progress"]
    assert progress == [{"activity": ["Read README.md", "Bash: pytest -q"]}]  # no text, only once
    assert h.worker.activity == []
    h.proc.emit(Result("done", False, "s"))
    await settle()


async def test_no_progress_after_the_turn_ends(tmp_path):
    """Regression: a progress ping arrived after the final reply."""
    session = Session(id=SID, title="t", project_dir="app").model_copy(update={"progress_interval_s": 0.1})
    h = Harness(tmp_path, session=session)
    h.worker.TICK_S = 0.01
    await h.worker.handle(h.work(session=session))
    h.proc.emit(Activity("Edit x.py"))
    h.proc.emit(Result("done", False, "s"))
    await asyncio.sleep(0.3)
    kinds = h.sink.kinds()
    assert "final" in kinds
    assert "progress" not in kinds[kinds.index("final"):]
    await settle()


async def test_progress_off_when_interval_zero(tmp_path):
    h = Harness(tmp_path)  # progress_interval_s=0
    h.worker.TICK_S = 0.01
    await h.worker.handle(h.work())
    h.proc.emit(Activity("Edit x.py"))
    await asyncio.sleep(0.1)
    assert "progress" not in h.sink.kinds()
    h.proc.emit(Result("done", False, "s"))
    await settle()


async def test_restart_revives_with_resume_and_existing_worktree(tmp_path):
    wt = tmp_path / "existing-wt"
    wt.mkdir()
    session = Session(id=SID, title="t", project_dir="app", branch="car/t-3f2a9c", worktree=str(wt),
                      claude_session_id="claude-old", status="needs_answer")
    h = Harness(tmp_path, session=session)
    await h.worker.handle(h.work(text="option two", session=session))
    assert h.prepared == []
    assert h.proc.spec.resume_id == "claude-old"
    assert h.proc.spec.cwd == wt
    assert h.proc.sent == ["option two"]


async def test_resume_failure_starts_fresh_conversation(tmp_path):
    wt = tmp_path / "existing-wt"
    wt.mkdir()
    session = Session(id=SID, title="t", project_dir="app", worktree=str(wt), claude_session_id="gone")
    h = Harness(tmp_path, session=session)
    await h.worker.handle(h.work(text="carry on", session=session))
    first = h.proc
    first.emit(Result("", True, "gone", "error_during_execution", num_turns=0))
    first.exit(1)
    await settle()
    assert len(h.procs) == 2
    assert h.proc.spec.resume_id is None
    assert h.proc.sent[0].endswith("carry on") and "could not be restored" in h.proc.sent[0]
    assert "error" not in h.sink.kinds()


async def test_crash_mid_turn_reports_error(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work())
    h.proc.emit(Init("s"))
    h.proc.exit(1)
    await settle()
    kind, fields = h.sink.events[-1]
    assert kind == "error" and fields["status"] == "error"
    assert not h.worker.busy and h.worker.proc is None
    # The next prompt respawns, resuming the conversation.
    await h.worker.handle(h.work(text="try again"))
    assert len(h.procs) == 2 and h.proc.spec.resume_id == "s"


async def test_worktree_error_from_prepare(tmp_path):
    async def prepare(session: Session) -> Worktree:
        raise WorktreeError("I couldn't create a worktree for app.")

    h = Harness(tmp_path, prepare=prepare)
    ok, err = await h.worker.handle(h.work())
    assert not ok and h.sink.kinds() == ["error"]


async def test_unknown_kind_and_empty_text_fail_ack(tmp_path):
    h = Harness(tmp_path)
    assert (await h.worker.handle(h.work(kind="bogus")))[0] is False
    assert (await h.worker.handle(h.work(text="   ")))[0] is False
    assert h.procs == []


async def test_post_failures_do_not_break_the_worker(tmp_path):
    h = Harness(tmp_path)

    async def boom(*a, **k):
        raise RuntimeError("network down")

    h.sink.post_event = boom  # type: ignore[method-assign]
    ok, _ = await h.worker.handle(h.work())
    assert ok and h.proc.sent == ["do it"]
    h.proc.emit(Result("done", False, "s"))
    await settle()
    assert not h.worker.busy


# -- server restart ----------------------------------------------


async def test_shutdown_reports_a_lost_turn(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work(text="build it"))
    h.proc.emit(Init("s"))
    await settle()
    await h.worker.shutdown()
    assert h.proc.stopped
    assert h.sink.events[-1] == ("error", {"text": RESTART_TEXT, "status": "error"})
    assert not h.worker.busy and not h.worker.active


async def test_result_arriving_during_shutdown_is_posted(tmp_path):
    h = Harness(tmp_path, behaviour={"result_on_stop": "Finished: tests pass."})
    await h.worker.handle(h.work())
    await h.worker.shutdown()
    assert h.sink.events[-1] == ("final", {"text": "Finished: tests pass.", "status": "done"})
    assert ("error", {"text": RESTART_TEXT, "status": "error"}) not in h.sink.events


async def test_shutdown_of_an_idle_session_posts_nothing(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work())
    h.proc.emit(Result("done", False, "s"))
    await settle()
    before = list(h.sink.events)
    await h.worker.shutdown()
    assert h.sink.events == before


async def test_shutdown_posting_is_bounded(tmp_path):
    h = Harness(tmp_path)
    h.worker.SHUTDOWN_POST_S = 0.1
    await h.worker.handle(h.work())
    h.sink.hang = True
    await asyncio.wait_for(h.worker.shutdown(), 2)


async def test_pending_prompts_survive_a_restart(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work(text="first"))
    h.proc.emit(Init("claude-sid-7"))
    await h.worker.handle(h.work(text="second", merge=True))
    await settle()
    state = tmp_path / "state" / SID
    assert "second" in (state / "pending.jsonl").read_text()
    await h.worker.shutdown()
    assert (state / "pending.jsonl").exists()  # not sent during shutdown

    # Next server start: a worker built from session.json picks the queue up.
    snap = Session.model_validate_json((state / "session.json").read_text())
    h2 = Harness(tmp_path, session=snap)
    assert [i.text for i in h2.worker.pending] == ["second"]
    await h2.worker.resume_pending()
    assert h2.prepared == []  # existing worktree reused
    assert h2.proc.spec.resume_id == "claude-sid-7"
    assert h2.proc.sent == ["second"] and h2.proc.merge_flag_seen == [True]
    assert not (state / "pending.jsonl").exists()


async def test_session_snapshot_records_what_the_worker_learnt(tmp_path):
    h = Harness(tmp_path)
    await h.worker.handle(h.work())
    h.proc.emit(Init("claude-sid-5"))
    await settle()
    snap = Session.model_validate_json((tmp_path / "state" / SID / "session.json").read_text())
    assert snap.claude_session_id == "claude-sid-5"
    assert snap.worktree == str(tmp_path / "wt") and snap.branch == "car/fix-the-bug-3f2a9c"


async def test_active_means_busy_turn_or_live_process(tmp_path):
    h = Harness(tmp_path, idle_timeout_s=0.05)
    h.worker.TICK_S = 0.01
    assert not h.worker.active
    await h.worker.handle(h.work())
    assert h.worker.active  # busy turn
    h.proc.emit(Result("done", False, "s"))
    await settle()
    assert not h.worker.busy and h.worker.active  # idle, but the process is alive
    await asyncio.sleep(0.2)
    assert not h.worker.active  # idle process stopped
    await h.worker.handle(h.work())
    assert h.worker.active
    h.proc.exit(1)  # crash mid-turn
    await settle()
    assert not h.worker.active


# -- idle processes ----------------------------------------------


async def test_idle_process_is_stopped_and_resumed_on_the_next_message(tmp_path):
    h = Harness(tmp_path, idle_timeout_s=0.05)
    h.worker.TICK_S = 0.01
    await h.worker.handle(h.work(text="one"))
    first = h.proc
    first.emit(Init("claude-sid-3"))
    first.emit(Result("done", False, "claude-sid-3"))
    await settle()
    events = list(h.sink.events)
    await asyncio.sleep(0.2)
    assert first.stopped and h.worker.proc is None
    assert h.sink.events == events  # status untouched, nothing said to the driver
    await h.worker.handle(h.work(text="two"))
    assert len(h.procs) == 2
    assert h.proc.spec.resume_id == "claude-sid-3" and h.proc.sent == ["two"]


async def test_idle_timeout_never_stops_a_busy_turn(tmp_path):
    h = Harness(tmp_path, idle_timeout_s=0.05)
    h.worker.TICK_S = 0.01
    await h.worker.handle(h.work())
    await asyncio.sleep(0.2)
    assert not h.proc.stopped and h.worker.busy
    h.proc.emit(Result("done", False, "s"))
    await settle()


async def test_idle_timeout_zero_keeps_the_process(tmp_path):
    h = Harness(tmp_path, idle_timeout_s=0)
    h.worker.TICK_S = 0.01
    await h.worker.handle(h.work())
    h.proc.emit(Result("done", False, "s"))
    await asyncio.sleep(0.1)
    assert not h.proc.stopped and h.worker.proc is h.proc
