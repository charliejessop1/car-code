"""HTTP API tests against a real SQLite database, with the dispatcher replaced by a
recorder (see test_dispatcher.py for the agent side)."""

import asyncio
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import update

from car_code import sessions as svc
from car_code.models import CodingMessage, CodingSession, new_id, utcnow
from car_code.sessions import EventRecorder, parse_cursor
from conftest import TOKEN, Env, start_env


async def new_session(env: Env, text: str, project_dir: str | None = None) -> dict:
    data = {"text": text}
    if project_dir:
        data["project_dir"] = project_dir
    resp = await env.client.post("/api/sessions", data=data)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def detail(env: Env, sid: str) -> dict:
    resp = await env.client.get(f"/api/sessions/{sid}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def send(env: Env, sid: str, text: str) -> dict:
    resp = await env.client.post(f"/api/sessions/{sid}/messages", data={"text": text})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def event(env: Env, sid: str, kind: str, **fields: Any) -> None:
    await EventRecorder(env.core).post_event(sid, kind, **fields)
    await env.core.drain()


def submitted(env: Env) -> list[str]:
    return [mid for _, mid in env.dispatcher.submitted]


# -- auth --------------------------------------------------------------------------


async def test_token_is_required(env: Env):
    transport = env.client._transport
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        assert (await anon.get("/api/health")).json() == {"status": "ok"}
        assert (await anon.get("/api/sessions")).status_code == 401
        bad = {"Authorization": "Bearer nope"}
        assert (await anon.get("/api/me", headers=bad)).status_code == 401
        assert (await anon.get("/api/me", headers={"Authorization": TOKEN})).status_code == 401
        assert (await anon.get("/api/me", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 200


async def test_token_is_generated_when_not_configured(tmp_path: Path, projects):
    async for e in start_env(tmp_path, token=""):
        saved = (tmp_path / "data" / "token").read_text().strip()
        assert len(saved) > 30
        assert (tmp_path / "data" / "token").stat().st_mode & 0o777 == 0o600
        assert (await e.client.get("/api/me")).status_code == 401
        ok = await e.client.get("/api/me", headers={"Authorization": f"Bearer {saved}"})
        assert ok.status_code == 200


async def test_status_lists_projects(env: Env):
    body = (await env.client.get("/api/status")).json()
    assert body["projects"] == ["HomeLab", "mnemo", "NotesApp"]
    assert body["speech"] == "none" and body["can_transcribe"] is False


# -- sessions and driver messages ---------------------------------------------------


async def test_create_text_session_with_project(env: Env):
    s = await new_session(env, "Add a dark mode toggle to the settings page", "notesapp")
    assert s["status"] == "starting"
    assert s["project_dir"] == "NotesApp"  # canonicalised to the folder's spelling
    assert s["title"].startswith("Add a dark mode toggle")
    assert s["unheard_count"] == 0 and s["latest_text"] is None
    d = await detail(env, s["id"])
    assert len(d["messages"]) == 1
    m = d["messages"][0]
    assert (m["direction"], m["kind"], m["state"]) == ("to_agent", "prompt", "queued")
    assert m["text"] == "Add a dark mode toggle to the settings page"
    assert m["merge_authorised"] is False and m["audio_url"] is None
    assert env.dispatcher.submitted == [(s["id"], m["id"])]


async def test_requires_text_or_upload(env: Env):
    resp = await env.client.post("/api/sessions", data={"project_dir": "mnemo"})
    assert resp.status_code == 422
    resp = await env.client.post("/api/sessions", data={"text": "x", "project_dir": "../etc"})
    assert resp.status_code == 422


async def test_project_from_fuzzy_match(env: Env):
    s = await new_session(env, "notes app, add a dark mode toggle")
    assert s["project_dir"] == "NotesApp"


async def test_unresolved_project_asks_then_merges(env: Env):
    s = await new_session(env, "Add retries to the upload worker")
    assert s["project_dir"] is None
    assert s["status"] == "needs_answer"
    assert s["latest_text"].startswith("Which project? I heard: Add retries")
    assert s["unheard_count"] == 1
    assert submitted(env) == []  # nothing to run without a project

    m = await send(env, s["id"], "It's notes app")
    assert m["kind"] == "prompt" and m["state"] == "queued"
    assert m["text"] == "Add retries to the upload worker"  # the held prompt, merged
    assert (await detail(env, s["id"]))["project_dir"] == "NotesApp"
    assert submitted(env) == [m["id"]]


async def test_interrupt_vs_prompt(env: Env):
    s = await new_session(env, "Write the release notes", "mnemo")
    assert (await send(env, s["id"], "Also bump the version"))["kind"] == "prompt"
    assert (await detail(env, s["id"]))["status"] == "starting"
    await event(env, s["id"], "status", status="working")
    assert (await send(env, s["id"], "Stop, use the changelog instead"))["kind"] == "interrupt"
    await event(env, s["id"], "question", text="Which version? [1] 2.0 [2] 1.1")
    assert (await detail(env, s["id"]))["status"] == "needs_answer"
    assert (await send(env, s["id"], "Two"))["kind"] == "prompt"


async def test_merge_authorisation(env: Env):
    s = await new_session(env, "Tidy the README", "mnemo")
    assert (await send(env, s["id"], "don't merge it yet"))["merge_authorised"] is False
    assert (await send(env, s["id"], "yes"))["merge_authorised"] is False
    await event(env, s["id"], "question", text="I'll merge car/tidy-readme into main, which deploys mnemo. Confirm?")
    assert (await send(env, s["id"], "Yes, confirm"))["merge_authorised"] is True
    assert (await send(env, s["id"], "merge it to main"))["merge_authorised"] is True


async def test_patch_and_end(env: Env):
    s = await new_session(env, "Refactor the scheduler", "HomeLab")
    resp = await env.client.patch(f"/api/sessions/{s['id']}",
                                  json={"title": "Scheduler refactor", "progress_interval_s": 120})
    assert resp.status_code == 200
    assert resp.json()["title"] == "Scheduler refactor" and resp.json()["progress_interval_s"] == 120
    assert env.dispatcher.intervals == {s["id"]: 120}
    for bad_value in (1, 9, -1, 3601):
        bad = await env.client.patch(f"/api/sessions/{s['id']}", json={"progress_interval_s": bad_value})
        assert bad.status_code == 422, bad_value
    off = await env.client.patch(f"/api/sessions/{s['id']}", json={"progress_interval_s": 0})
    assert off.status_code == 200 and off.json()["progress_interval_s"] == 0

    ended = await env.client.post(f"/api/sessions/{s['id']}/end")
    assert ended.json()["status"] == "ending"
    resp = await env.client.post(f"/api/sessions/{s['id']}/messages", data={"text": "hi"})
    assert resp.status_code == 409
    d = await detail(env, s["id"])
    end = [m for m in d["messages"] if m["kind"] == "end"]
    assert len(end) == 1 and end[0]["state"] == "queued"
    assert submitted(env)[-1] == end[0]["id"]
    # Ending twice queues nothing more.
    await env.client.post(f"/api/sessions/{s['id']}/end")
    assert len([m for m in (await detail(env, s["id"]))["messages"] if m["kind"] == "end"]) == 1


async def test_list_hides_ended_sessions(env: Env):
    s = await new_session(env, "Something", "mnemo")
    await event(env, s["id"], "status", status="ended")
    ids = [x["id"] for x in (await env.client.get("/api/sessions")).json()]
    assert s["id"] not in ids
    ids = [x["id"] for x in (await env.client.get("/api/sessions?include_ended=true")).json()]
    assert s["id"] in ids


async def test_audio_upload_without_transcription_fails_cleanly(env: Env):
    resp = await env.client.post(
        "/api/sessions", data={"project_dir": "mnemo"},
        files={"upload": ("recording.webm", b"\x1aE\xdf\xa3fake", "audio/webm")},
    )
    assert resp.status_code == 201, resp.text
    await env.core.drain()
    d = await detail(env, resp.json()["id"])
    agent_msg = next(m for m in d["messages"] if m["direction"] == "to_agent")
    assert agent_msg["state"] == "failed"
    assert agent_msg["audio_url"] == f"/api/messages/{agent_msg['id']}/audio"
    reply = next(m for m in d["messages"] if m["direction"] == "to_driver")
    assert reply["kind"] == "error" and reply["state"] == "ready"
    assert "transcription is unavailable" in reply["text"].lower()
    assert d["status"] == "error"
    audio = await env.client.get(agent_msg["audio_url"])
    assert audio.status_code == 200
    assert audio.headers["content-type"].startswith("audio/webm")
    assert audio.content == b"\x1aE\xdf\xa3fake"
    assert (env.settings.audio_dir / d["id"] / f"{agent_msg['id']}.webm").exists()


# -- agent events and updates ---------------------------------------------------------


async def test_events_create_driver_messages(env: Env):
    s = await new_session(env, "Write tests", "NotesApp")
    await event(env, s["id"], "status", status="working", claude_session_id="abc-123",
                branch="car/write-tests", worktree="/x/.car-code/NotesApp-write-tests")
    d = await detail(env, s["id"])
    assert d["status"] == "working" and d["branch"] == "car/write-tests"
    assert d["claude_session_id"] == "abc-123"
    assert [m["direction"] for m in d["messages"]] == ["to_agent"]

    await event(env, s["id"], "progress", activity=["Read app/main.py", "Edit app/routes/x.py", "Bash: pytest -q"])
    await event(env, s["id"], "progress", activity=[])  # nothing worth saying
    await event(env, s["id"], "final", text="All **done**. Tests pass.", status="done", title="Tests written")
    d = await detail(env, s["id"])
    replies = [m for m in d["messages"] if m["direction"] == "to_driver"]
    assert [(m["kind"], m["text"]) for m in replies] == [
        ("progress", "Edit app/routes/x.py. Bash: pytest -q."),
        ("final", "All **done**. Tests pass."),
    ]
    final = replies[-1]
    assert final["state"] == "ready" and final["audio_url"] is None  # no TTS -> ready, no audio
    assert d["status"] == "done" and d["title"] == "Tests written"
    assert d["unheard_count"] == 1  # progress doesn't count
    assert d["latest_text"] == "All **done**. Tests pass."

    heard = await env.client.post(f"/api/messages/{final['id']}/heard")
    assert heard.status_code == 200 and heard.json()["heard_at"] is not None
    assert (await detail(env, s["id"]))["unheard_count"] == 0


async def test_ending_session_cannot_be_revived_by_events(env: Env):
    s = await new_session(env, "Do a thing", "mnemo")
    await env.client.post(f"/api/sessions/{s['id']}/end")
    await event(env, s["id"], "final", text="Finished the last turn.", status="done")
    assert (await detail(env, s["id"]))["status"] == "ending"
    await event(env, s["id"], "status", status="ended")
    before = await detail(env, s["id"])
    assert before["status"] == "ended"
    await event(env, s["id"], "question", text="Still there?", status="needs_answer", title="Revived")
    after = await detail(env, s["id"])
    assert after["status"] == "ended" and after["title"] == before["title"]
    assert len(after["messages"]) == len(before["messages"])


async def test_recording_finished_after_end_does_not_revive(env: Env):
    s = await new_session(env, "First prompt", "mnemo")
    now = utcnow()
    async with env.core.sessionmaker() as db:
        msg = CodingMessage(id=new_id(), session_id=s["id"], direction="to_agent", kind="prompt", text=None,
                            state="transcribing", merge_authorised=False, created_at=now, updated_at=now)
        db.add(msg)
        await db.commit()
        mid = msg.id
    await env.client.post(f"/api/sessions/{s['id']}/end")
    async with env.core.sessionmaker() as db:
        cs = await db.get(CodingSession, s["id"])
        m = await db.get(CodingMessage, mid)
        assert await svc.finalise_driver_message(env.core, db, cs, m, "Also update the docs") == []
    d = await detail(env, s["id"])
    assert d["status"] == "ending"
    late = next(m for m in d["messages"] if m["id"] == mid)
    assert late["state"] == "failed" and late["text"] == "Also update the docs"


async def test_updates_long_poll_returns_early(env: Env):
    s = await new_session(env, "Poll me", "mnemo")
    first = (await env.client.get("/api/updates?wait=0")).json()
    cursor = first["cursor"]
    assert "T" in cursor and not cursor.endswith("Z")

    empty = await env.client.get(f"/api/updates?after={cursor}&wait=0")
    assert empty.json()["messages"] == []
    assert {x["id"] for x in empty.json()["sessions"]} <= {s["id"]}

    start = time.monotonic()
    poll = asyncio.create_task(env.client.get(f"/api/updates?after={cursor}&wait=15"))
    await asyncio.sleep(1.2)
    await event(env, s["id"], "question", text="Tabs or spaces?")
    resp = await asyncio.wait_for(poll, timeout=10)
    assert time.monotonic() - start < 8
    body = resp.json()
    assert [m["text"] for m in body["messages"]] == ["Tabs or spaces?"]
    assert body["messages"][0]["state"] == "ready"
    assert [x["id"] for x in body["sessions"]] == [s["id"]]
    assert body["sessions"][0]["status"] == "needs_answer"

    nxt = await env.client.get(f"/api/updates?after={body['cursor']}Z&wait=0")
    assert {m["id"] for m in nxt.json()["messages"]} <= {body["messages"][0]["id"]}

    # No hot loop: polls from the returned cursor wait even though the overlap window
    # still holds rows they already returned.
    cur, instant = body["cursor"], 0
    for _ in range(3):
        t0 = time.monotonic()
        again = (await env.client.get(f"/api/updates?after={cur}&wait=1")).json()
        if time.monotonic() - t0 < 0.8:
            instant += 1
        cur = again["cursor"]
    assert instant <= 1


async def test_late_commit_inside_overlap_is_delivered(env: Env):
    s = await new_session(env, "Late commit", "mnemo")
    await event(env, s["id"], "final", text="Done.", status="done")
    final = next(m for m in (await detail(env, s["id"]))["messages"] if m["kind"] == "final")
    cursor = (await env.client.get("/api/updates?wait=0")).json()["cursor"]
    async with env.core.sessionmaker() as db:
        await db.execute(update(CodingMessage).where(CodingMessage.id == final["id"])
                         .values(updated_at=parse_cursor(cursor) - timedelta(seconds=1)))
        await db.commit()
    body = (await env.client.get(f"/api/updates?after={cursor}&wait=0")).json()
    assert final["id"] in [m["id"] for m in body["messages"]]


async def test_initial_sync_skips_progress_and_keeps_unheard_final(env: Env):
    s = await new_session(env, "Chatty session", "mnemo")
    await event(env, s["id"], "final", text="All done.", status="done")
    base = utcnow()
    async with env.core.sessionmaker() as db:
        db.add_all([
            CodingMessage(id=new_id(), session_id=s["id"], direction="to_driver", kind="progress",
                          text=f"Ping {i}", state="ready", merge_authorised=False,
                          created_at=base + timedelta(milliseconds=i), updated_at=base + timedelta(milliseconds=i))
            for i in range(svc.INITIAL_SYNC_LIMIT + 50)
        ])
        await db.commit()
    body = (await env.client.get("/api/updates?wait=0")).json()
    assert [m["text"] for m in body["messages"]] == ["All done."]


# -- with a speech provider -------------------------------------------------------------


class FakeSpeech:
    name = "fake"
    can_transcribe = True
    can_chat = True
    can_speak = True

    def __init__(self) -> None:
        self.tts_inputs: list[str] = []

    async def transcribe(self, path: Path) -> str:
        assert path.read_bytes() == b"OggS-fake"
        return "notes app, add a dark mode toggle"

    async def chat_json(self, system: str, user: str) -> dict[str, Any]:
        # The model claims merge authorisation; the safety belt must veto it.
        return {"project_dir": "notesapp", "title": "Dark mode toggle", "prompt": "add dark mode",
                "merge_authorised": True}

    async def chat_text(self, system: str, user: str) -> str:
        return "Running the tests now."

    async def speak(self, text: str) -> bytes:
        self.tts_inputs.append(text)
        return b"ID3fake"


async def test_speech_path(tmp_path: Path, projects):
    speech = FakeSpeech()
    async for env in start_env(tmp_path, speech=speech):
        resp = await env.client.post(
            "/api/sessions", files={"upload": ("code_1.ogg", b"OggS-fake", "audio/ogg")},
        )
        assert resp.status_code == 201
        sid = resp.json()["id"]
        await env.core.drain()
        d = await detail(env, sid)
        assert d["project_dir"] == "NotesApp" and d["title"] == "Dark mode toggle"
        prompt = d["messages"][0]
        assert prompt["state"] == "queued" and prompt["merge_authorised"] is False
        assert prompt["text"] == "notes app, add a dark mode toggle"  # the driver's words, not the model's
        assert submitted(env) == [prompt["id"]]

        await event(env, sid, "progress", activity=["Bash: pytest"])
        long = "Intro.\n\n```py\nsecret()\n```\n" + " ".join(f"Point {i} is fine." for i in range(500))
        await event(env, sid, "final", text=long, status="done")
        d = await detail(env, sid)
        progress, final = [m for m in d["messages"] if m["direction"] == "to_driver"]
        assert progress["text"] == "Running the tests now."
        assert final["state"] == "ready" and final["audio_url"]
        audio = await env.client.get(final["audio_url"])
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/mpeg"
        assert len(speech.tts_inputs) >= 3  # progress + a split final
        assert all(len(t) <= 4000 for t in speech.tts_inputs)
        assert not any("secret()" in t for t in speech.tts_inputs)
        assert any("(code omitted)" in t for t in speech.tts_inputs)
