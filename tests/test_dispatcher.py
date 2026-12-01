"""The real dispatcher and session workers, with a fake Claude process, against real
git repos: a phone prompt runs in a worktree and the reply comes back as a message."""

import asyncio
import json
from pathlib import Path

import pytest

from car_code.agent.claude_proc import ClaudeSpec, Exited, Init, Result
from car_code.models import CodingMessage, CodingSession, new_id, utcnow
from car_code.sessions import LOST_TURN_TEXT
from conftest import Env, start_env


class FakeProc:
    def __init__(self, spec: ClaudeSpec) -> None:
        self.spec = spec
        self.sent: list[str] = []
        self.alive = False
        self.flag_seen: list[bool] = []
        self._q: asyncio.Queue = asyncio.Queue()

    async def start(self) -> None:
        self.alive = True

    async def send_user(self, text: str) -> None:
        self.sent.append(text)
        self.flag_seen.append(self.spec.merge_flag_path.exists())

    def emit(self, ev) -> None:
        self._q.put_nowait(ev)

    async def events(self):
        while True:
            ev = await self._q.get()
            yield ev
            if isinstance(ev, Exited):
                return

    async def request_interrupt(self) -> str:
        self.emit(Result("", True, "sid", subtype="error_during_execution"))
        return "r1"

    def sigint(self) -> None:
        pass

    async def wait(self, timeout: float) -> bool:
        return not self.alive

    async def stop(self, grace_s: float = 10.0) -> None:
        if self.alive:
            self.alive = False
            self.emit(Exited(0, ""))


class Procs:
    def __init__(self) -> None:
        self.all: list[FakeProc] = []

    def __call__(self, spec: ClaudeSpec) -> FakeProc:
        p = FakeProc(spec)
        self.all.append(p)
        return p

    @property
    def last(self) -> FakeProc:
        return self.all[-1]


async def until(cond, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def settle(env: Env) -> None:
    await env.dispatcher.idle()
    await asyncio.sleep(0.05)
    await env.core.drain()


async def detail(env: Env, sid: str) -> dict:
    return (await env.client.get(f"/api/sessions/{sid}")).json()


@pytest.fixture
def procs() -> Procs:
    return Procs()


async def test_prompt_runs_in_a_worktree_and_the_reply_comes_back(tmp_path: Path, projects, procs: Procs):
    async for env in start_env(tmp_path, proc_factory=procs, fake_dispatcher=False):
        resp = await env.client.post("/api/sessions", data={"text": "Add a health check", "project_dir": "mnemo"})
        sid = resp.json()["id"]
        await until(lambda: procs.all and procs.last.sent)
        proc = procs.last
        assert proc.sent == ["Add a health check"]
        worktree = proc.spec.cwd
        assert worktree.parent == tmp_path / "Projects" / ".car-code"
        assert worktree.name.startswith("mnemo-add-a-health-check-")
        assert (worktree / "README.md").exists()
        hook = json.loads(proc.spec.settings_file.read_text())
        assert "guard_push.py" in hook["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

        proc.emit(Init("claude-1"))
        await settle(env)
        d = await detail(env, sid)
        assert d["status"] == "working" and d["branch"].startswith("car/add-a-health-check-")
        assert d["claude_session_id"] == "claude-1" and d["worktree"] == str(worktree)
        assert d["messages"][0]["state"] == "done"

        proc.emit(Result("Added the health check. Tests pass.", False, "claude-1"))
        await settle(env)
        d = await detail(env, sid)
        assert d["status"] == "done"
        final = d["messages"][-1]
        assert (final["kind"], final["text"], final["state"]) == ("final", "Added the health check. Tests pass.", "ready")

        # A question, then the answer goes to the same process.
        await env.client.post(f"/api/sessions/{sid}/messages", data={"text": "Now add a readiness probe"})
        await until(lambda: len(proc.sent) == 2)
        proc.emit(Result("Which port?\n[[needs-answer]]", False, "claude-1"))
        await settle(env)
        d = await detail(env, sid)
        assert d["status"] == "needs_answer" and d["messages"][-1]["text"] == "Which port?"
        assert len(procs.all) == 1

        # End stops the process and ends the session.
        await env.client.post(f"/api/sessions/{sid}/end")
        await settle(env)
        d = await detail(env, sid)
        assert d["status"] == "ended" and not proc.alive
        assert [m["state"] for m in d["messages"] if m["kind"] == "end"] == ["done"]
        assert worktree.exists()  # left on disk


async def test_merge_authorised_message_sets_the_flag(tmp_path: Path, projects, procs: Procs):
    async for env in start_env(tmp_path, proc_factory=procs, fake_dispatcher=False):
        resp = await env.client.post("/api/sessions", data={"text": "Fix the typo", "project_dir": "mnemo"})
        sid = resp.json()["id"]
        await until(lambda: procs.all and procs.last.sent)
        procs.last.emit(Result("Fixed. Shall I merge it into main? [[needs-answer]]", False, "c"))
        await settle(env)
        await env.client.post(f"/api/sessions/{sid}/messages", data={"text": "Yes, go ahead."})
        await until(lambda: len(procs.last.sent) == 2)
        assert procs.last.flag_seen == [False, True]


async def test_messages_for_a_session_run_in_order(tmp_path: Path, projects, procs: Procs):
    async for env in start_env(tmp_path, proc_factory=procs, fake_dispatcher=False):
        resp = await env.client.post("/api/sessions", data={"text": "one", "project_dir": "mnemo"})
        sid = resp.json()["id"]
        for text in ("two", "three"):
            await env.client.post(f"/api/sessions/{sid}/messages", data={"text": text})
        await until(lambda: procs.all and procs.last.sent)
        await settle(env)
        assert procs.last.sent == ["one"]  # the rest queue behind the busy turn
        procs.last.emit(Result("1", False, "c"))
        await until(lambda: len(procs.last.sent) == 2)
        procs.last.emit(Result("2", False, "c"))
        await until(lambda: len(procs.last.sent) == 3)
        assert procs.last.sent == ["one", "two", "three"]


async def test_unknown_project_folder_is_reported(tmp_path: Path, projects, procs: Procs):
    async for env in start_env(tmp_path, proc_factory=procs, fake_dispatcher=False):
        resp = await env.client.post("/api/sessions", data={"text": "do it", "project_dir": "Ghost"})
        sid = resp.json()["id"]
        await settle(env)
        d = await detail(env, sid)
        assert d["messages"][0]["state"] == "failed"
        assert d["messages"][-1]["kind"] == "error"
        assert "no project folder called Ghost" in d["messages"][-1]["text"]
        assert procs.all == []


async def test_restart_recovers_lost_turns_and_queued_messages(tmp_path: Path, projects, procs: Procs):
    # A previous run crashed: one session was mid-turn, another had a message queued.
    async for env in start_env(tmp_path, proc_factory=procs):
        now = utcnow()
        async with env.core.sessionmaker() as db:
            lost = CodingSession(id=new_id(), title="Lost", project_dir="mnemo", status="working",
                                 last_activity_at=now, created_at=now, updated_at=now)
            waiting = CodingSession(id=new_id(), title="Waiting", project_dir="mnemo", status="starting",
                                    last_activity_at=now, created_at=now, updated_at=now)
            db.add_all([lost, waiting])
            await db.flush()
            db.add(CodingMessage(id=new_id(), session_id=waiting.id, direction="to_agent", kind="prompt",
                                 text="carry on", state="queued", created_at=now, updated_at=now))
            await db.commit()
            lost_id, waiting_id = lost.id, waiting.id

    async for env in start_env(tmp_path, proc_factory=procs, fake_dispatcher=False):
        await until(lambda: procs.all and procs.last.sent)
        assert procs.last.sent == ["carry on"]
        await settle(env)
        d = await detail(env, lost_id)
        assert d["status"] == "error" and d["messages"][-1]["text"] == LOST_TURN_TEXT
        assert d["messages"][-1]["state"] == "ready"
        assert (await detail(env, waiting_id))["status"] == "working"


async def test_shutdown_reports_a_turn_in_progress(tmp_path: Path, projects, procs: Procs):
    sid = ""
    async for env in start_env(tmp_path, proc_factory=procs, fake_dispatcher=False):
        resp = await env.client.post("/api/sessions", data={"text": "long job", "project_dir": "mnemo"})
        sid = resp.json()["id"]
        await until(lambda: procs.all and procs.last.sent)
    async for env in start_env(tmp_path, proc_factory=procs):
        d = await detail(env, sid)
        assert d["status"] == "error"
        assert "restarted and lost this turn" in d["messages"][-1]["text"]
