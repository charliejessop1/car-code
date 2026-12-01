"""HTTP API for the phone. See docs/api.md for the contract."""

import asyncio
import re
import time

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from car_code import __version__
from car_code import sessions as svc
from car_code.auth import require_token
from car_code.core import Core
from car_code.models import CodingMessage, CodingSession, utcnow
from car_code.schemas import (
    MessageResponse,
    SessionDetail,
    SessionResponse,
    SessionUpdate,
    StatusResponse,
    UpdatesResponse,
)

MAX_TEXT = 20_000
MAX_WAIT_S = 30
_PROJECT_RE = re.compile(r"^[^/\\\x00]{1,200}$")

public = APIRouter(prefix="/api")
router = APIRouter(prefix="/api", dependencies=[Depends(require_token)])


def get_core(request: Request) -> Core:
    return request.app.state.core


async def get_db(request: Request):  # type: ignore[no-untyped-def]
    async with request.app.state.core.sessionmaker() as db:
        yield db


def _clean_text(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise HTTPException(status_code=422, detail=f"text is longer than {MAX_TEXT} characters")
    return text or None


def _clean_project(project_dir: str | None) -> str | None:
    if project_dir is None or not project_dir.strip():
        return None
    p = project_dir.strip()
    if not _PROJECT_RE.match(p) or p.startswith("."):
        raise HTTPException(status_code=422, detail="project_dir must be a plain directory name")
    return p


async def _session_or_404(db: AsyncSession, session_id: str) -> CodingSession:
    s = await svc.get_session(db, session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return s


async def _message_or_404(db: AsyncSession, message_id: str) -> CodingMessage:
    m = await svc.get_message(db, message_id)
    if m is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return m


@public.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/me")
async def me() -> dict[str, str]:
    """Lets a client check that its token works."""
    return {"status": "ok"}


@router.get("/status", response_model=StatusResponse)
async def status(core: Core = Depends(get_core)):
    dispatcher = core.dispatcher
    return StatusResponse(
        version=__version__,
        projects=await core.projects(),
        speech=core.speech.name,
        can_transcribe=core.speech.can_transcribe,
        can_speak=core.speech.can_speak,
        active_sessions=len(dispatcher.active_session_ids()) if dispatcher else 0,
    )


@router.get("/sessions", response_model=list[SessionResponse])
async def list_sessions(include_ended: bool = False, db: AsyncSession = Depends(get_db)):
    sessions = await svc.list_sessions(db, include_ended)
    return await svc.session_responses(db, sessions)


@router.post("/sessions", response_model=SessionResponse, status_code=201)
async def create_session(
    upload: UploadFile | None = File(None),
    text: str | None = Form(None),
    project_dir: str | None = Form(None),
    core: Core = Depends(get_core),
    db: AsyncSession = Depends(get_db),
):
    text = _clean_text(text)
    project = _clean_project(project_dir)
    if upload is None and text is None:
        raise HTTPException(status_code=422, detail="Send either an audio upload or text")
    s, _ = await svc.create_session(core, db, text, upload if text is None else None, project)
    return await svc.session_response(db, s)


@router.get("/sessions/{session_id}", response_model=SessionDetail)
async def get_session(session_id: str, db: AsyncSession = Depends(get_db)):
    s = await _session_or_404(db, session_id)
    messages = await svc.list_messages(db, s.id)
    base = await svc.session_response(db, s)
    return SessionDetail(**base.model_dump(), messages=[svc.message_response(m) for m in messages])


@router.patch("/sessions/{session_id}", response_model=SessionResponse)
async def update_session(
    session_id: str,
    data: SessionUpdate,
    core: Core = Depends(get_core),
    db: AsyncSession = Depends(get_db),
):
    s = await _session_or_404(db, session_id)
    s = await svc.update_session(core, db, s, data.title, data.progress_interval_s)
    return await svc.session_response(db, s)


@router.post("/sessions/{session_id}/messages", response_model=MessageResponse, status_code=201)
async def add_message(
    session_id: str,
    upload: UploadFile | None = File(None),
    text: str | None = Form(None),
    core: Core = Depends(get_core),
    db: AsyncSession = Depends(get_db),
):
    text = _clean_text(text)
    if upload is None and text is None:
        raise HTTPException(status_code=422, detail="Send either an audio upload or text")
    s = await _session_or_404(db, session_id)
    if s.status in svc.ENDED_STATUSES:
        raise HTTPException(status_code=409, detail="Session has ended")
    msg = await svc.add_driver_message(core, db, s, text, upload if text is None else None)
    return svc.message_response(msg)


@router.post("/sessions/{session_id}/end", response_model=SessionResponse)
async def end_session(session_id: str, core: Core = Depends(get_core), db: AsyncSession = Depends(get_db)):
    s = await _session_or_404(db, session_id)
    s = await svc.end_session(core, db, s)
    return await svc.session_response(db, s)


@router.post("/messages/{message_id}/heard", response_model=MessageResponse)
async def mark_heard(message_id: str, db: AsyncSession = Depends(get_db)):
    m = await _message_or_404(db, message_id)
    m = await svc.mark_heard(db, m)
    return svc.message_response(m)


@router.get("/messages/{message_id}/audio")
async def message_audio(message_id: str, core: Core = Depends(get_core), db: AsyncSession = Depends(get_db)):
    m = await _message_or_404(db, message_id)
    path = svc.audio_file(core, m)
    if path is None:
        raise HTTPException(status_code=404, detail="No audio for this message")
    return FileResponse(path, media_type=svc.audio_media_type(str(path)), filename=path.name)


@router.get("/updates", response_model=UpdatesResponse)
async def updates(
    request: Request,
    after: str | None = None,
    wait: int = Query(25),
    db: AsyncSession = Depends(get_db),
):
    """Long-poll for ready to_driver messages and sessions changed after `after`.

    The query re-reads a few seconds behind `after` (see svc.changes_since), so a row
    committed just after the previous poll's query is still delivered; such rows may
    repeat and clients de-duplicate by id. Only rows strictly newer than `after` end
    the wait early, so the overlap can't make the poll return immediately in a loop.
    The cursor stays the server time taken just before the query.
    """
    try:
        after_dt = svc.parse_cursor(after)
    except ValueError:
        raise HTTPException(status_code=422, detail="after must be an ISO 8601 timestamp")
    wait = max(0, min(MAX_WAIT_S, wait))
    deadline = time.monotonic() + wait
    while True:
        # Take the cursor before querying, so nothing committed during the query is skipped.
        cursor = utcnow()
        messages, sessions = await svc.changes_since(db, after_dt)
        if after_dt is None or time.monotonic() >= deadline:
            break
        if svc.has_new(after_dt, messages, sessions):
            break
        await db.commit()  # end the read transaction so the next query sees new commits
        if await request.is_disconnected():
            break
        await asyncio.sleep(1)
    return UpdatesResponse(
        cursor=svc.format_cursor(cursor),
        messages=[svc.message_response(m) for m in messages],
        sessions=await svc.session_responses(db, sessions),
    )
