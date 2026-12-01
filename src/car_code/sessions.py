"""Sessions and messages: what the phone creates, what the agent reports, and the
background steps in between (transcribe, classify, text-to-speech).

All writes set `updated_at` from Python right before commit, so the /updates
long-poll can compare it against its own cursor.
"""

import logging
import mimetypes
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from car_code import intent
from car_code.core import Core
from car_code.intent import LastToDriver
from car_code.models import CodingMessage, CodingSession, new_id, utcnow
from car_code.schemas import MessageResponse, SessionResponse

logger = logging.getLogger("car_code.sessions")

PLACEHOLDER_TITLE = "New session"
WAITING_FOR_PROJECT = "Waiting for project"
PROJECT_NOT_RECOGNISED = "Project not recognised"
SESSION_ENDED = "session ended"
LOST_TURN_TEXT = "The car-code server restarted and lost this turn. Say it again to carry on."
TRANSCRIPTION_UNAVAILABLE = "Transcription is unavailable"
# /updates re-reads this far behind `after`, so a row stamped just before a poll's
# query but committed just after it is still delivered. Clients de-duplicate by id.
UPDATES_OVERLAP = timedelta(seconds=3)
INITIAL_SYNC_LIMIT = 200
ENDED_STATUSES = ("ending", "ended")

_AUDIO_EXTS = {".ogg", ".oga", ".opus", ".webm", ".m4a", ".mp4", ".mp3", ".wav", ".mpeg", ".mpga", ".flac", ".aac"}
_CT_EXT = {
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/webm": ".webm", "video/webm": ".webm",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/aac": ".aac",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/wave": ".wav", "audio/flac": ".flac",
}
_EXT_MEDIA = {
    ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".webm": "audio/webm",
    ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg", ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac", ".aac": "audio/aac",
}


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def parse_cursor(value: str | None) -> datetime | None:
    """Parse an ISO timestamp (naive = UTC, or Z/offset) into naive UTC."""
    if not value:
        return None
    v = value.strip()
    # A "+01:00" offset sent unencoded in a query string arrives as " 01:00".
    if len(v) > 19 and v[-6] == " " and v[-3] == ":":
        v = v[:-6] + "+" + v[-5:]
    if v.endswith(("Z", "z")):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def format_cursor(dt: datetime) -> str:
    """Naive ISO, the same format as the other timestamps in responses."""
    return dt.isoformat()


# ---------------------------------------------------------------------------
# Response builders
# ---------------------------------------------------------------------------

def message_response(m: CodingMessage) -> MessageResponse:
    return MessageResponse(
        id=m.id,
        session_id=m.session_id,
        direction=m.direction,
        kind=m.kind,
        text=m.text,
        audio_url=f"/api/messages/{m.id}/audio" if m.audio_path else None,
        state=m.state,
        merge_authorised=m.merge_authorised,
        heard_at=m.heard_at,
        created_at=m.created_at,
    )


async def session_responses(db: AsyncSession, sessions: list[CodingSession]) -> list[SessionResponse]:
    """Build Session responses with unheard_count and latest_text in two queries."""
    if not sessions:
        return []
    ids = [s.id for s in sessions]
    unheard_rows = await db.execute(
        select(CodingMessage.session_id, func.count(CodingMessage.id))
        .where(
            CodingMessage.session_id.in_(ids),
            CodingMessage.direction == "to_driver",
            CodingMessage.kind.in_(("question", "final")),
            CodingMessage.heard_at.is_(None),
        )
        .group_by(CodingMessage.session_id)
    )
    unheard = {sid: n for sid, n in unheard_rows.all()}
    ranked = (
        select(
            CodingMessage.session_id,
            CodingMessage.text,
            func.row_number()
            .over(partition_by=CodingMessage.session_id,
                  order_by=(CodingMessage.created_at.desc(), CodingMessage.id.desc()))
            .label("rn"),
        )
        .where(
            CodingMessage.session_id.in_(ids),
            CodingMessage.direction == "to_driver",
            CodingMessage.text.is_not(None),
        )
        .subquery()
    )
    latest_rows = await db.execute(select(ranked.c.session_id, ranked.c.text).where(ranked.c.rn == 1))
    latest = {sid: text for sid, text in latest_rows.all()}
    return [
        SessionResponse(
            id=s.id,
            title=s.title,
            project_dir=s.project_dir,
            branch=s.branch,
            worktree=s.worktree,
            claude_session_id=s.claude_session_id,
            status=s.status,
            progress_interval_s=s.progress_interval_s,
            last_activity_at=s.last_activity_at,
            unheard_count=unheard.get(s.id, 0),
            latest_text=latest.get(s.id),
            created_at=s.created_at,
            updated_at=s.updated_at,
        )
        for s in sessions
    ]


async def session_response(db: AsyncSession, s: CodingSession) -> SessionResponse:
    return (await session_responses(db, [s]))[0]


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

async def list_sessions(db: AsyncSession, include_ended: bool = False) -> list[CodingSession]:
    stmt = select(CodingSession).order_by(CodingSession.last_activity_at.desc())
    if not include_ended:
        stmt = stmt.where(CodingSession.status != "ended")
    return list((await db.execute(stmt)).scalars().all())


async def get_session(db: AsyncSession, session_id: str) -> CodingSession | None:
    result = await db.execute(
        select(CodingSession).where(CodingSession.id == session_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def get_message(db: AsyncSession, message_id: str) -> CodingMessage | None:
    result = await db.execute(
        select(CodingMessage).where(CodingMessage.id == message_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def list_messages(db: AsyncSession, session_id: str) -> list[CodingMessage]:
    result = await db.execute(
        select(CodingMessage)
        .where(CodingMessage.session_id == session_id)
        .order_by(CodingMessage.created_at, CodingMessage.id)
    )
    return list(result.scalars().all())


async def last_to_driver(db: AsyncSession, session_id: str) -> LastToDriver | None:
    """The last to_driver message with text: (text, kind)."""
    result = await db.execute(
        select(CodingMessage.text, CodingMessage.kind)
        .where(
            CodingMessage.session_id == session_id,
            CodingMessage.direction == "to_driver",
            CodingMessage.text.is_not(None),
        )
        .order_by(CodingMessage.created_at.desc(), CodingMessage.id.desc())
        .limit(1)
    )
    row = result.first()
    return LastToDriver(row.text, row.kind) if row else None


# ---------------------------------------------------------------------------
# Driver messages (phone)
# ---------------------------------------------------------------------------

def _audio_ext(upload: UploadFile) -> str:
    ext = Path(upload.filename or "").suffix.lower()
    if ext in _AUDIO_EXTS:
        return ext
    ct = (upload.content_type or "").split(";")[0].strip().lower()
    if ct in _CT_EXT:
        return _CT_EXT[ct]
    guessed = mimetypes.guess_extension(ct) if ct else None
    return guessed if guessed in _AUDIO_EXTS else ".ogg"


def audio_media_type(path: str) -> str:
    return _EXT_MEDIA.get(Path(path).suffix.lower(), "application/octet-stream")


async def _save_recording(core: Core, session_id: str, message_id: str, upload: UploadFile) -> str:
    ext = _audio_ext(upload)
    out_dir = core.settings.audio_dir / session_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{message_id}{ext}").write_bytes(await upload.read())
    return f"{session_id}/{message_id}{ext}"


def _touch(s: CodingSession, now: datetime | None = None) -> None:
    now = now or utcnow()
    s.last_activity_at = now
    s.updated_at = now


def _new_to_driver(s: CodingSession, kind: str, text: str) -> CodingMessage:
    now = utcnow()
    return CodingMessage(
        id=new_id(), session_id=s.id, direction="to_driver", kind=kind, text=text,
        state="tts_pending", merge_authorised=False, created_at=now, updated_at=now,
    )


async def _create_driver_message(
    core: Core, db: AsyncSession, s: CodingSession, kind: str, text: str | None, upload: UploadFile | None
) -> CodingMessage:
    """Create a to_agent message and start processing it. Commits."""
    now = utcnow()
    msg = CodingMessage(
        id=new_id(), session_id=s.id, direction="to_agent", kind=kind,
        text=None, state="transcribing", merge_authorised=False, created_at=now, updated_at=now,
    )
    if upload is not None:
        msg.audio_path = await _save_recording(core, s.id, msg.id, upload)
    db.add(msg)
    _touch(s, now)
    await db.flush()
    if upload is not None:
        await db.commit()
        core.spawn(process_driver_audio(core, msg.id), "transcribe")
        return msg
    speak = await finalise_driver_message(core, db, s, msg, text or "")
    after_commit(core, speak, msg)
    return msg


async def create_session(
    core: Core, db: AsyncSession, text: str | None, upload: UploadFile | None, project_dir: str | None
) -> tuple[CodingSession, CodingMessage]:
    now = utcnow()
    projects = await core.projects()
    project = (intent.canonical_project(project_dir, projects) or project_dir) if project_dir else None
    s = CodingSession(
        id=new_id(), title=PLACEHOLDER_TITLE, project_dir=project, status="starting",
        progress_interval_s=60, last_activity_at=now, created_at=now, updated_at=now,
    )
    db.add(s)
    await db.flush()
    msg = await _create_driver_message(core, db, s, "prompt", text, upload)
    return s, msg


async def add_driver_message(
    core: Core, db: AsyncSession, s: CodingSession, text: str | None, upload: UploadFile | None
) -> CodingMessage:
    kind = "interrupt" if s.status == "working" else "prompt"
    return await _create_driver_message(core, db, s, kind, text, upload)


def after_commit(core: Core, speak_ids: list[str], msg: CodingMessage | None = None) -> None:
    """Start TTS for new replies, and hand a queued message to the agent."""
    if speak_ids:
        core.spawn(speak_messages(core, speak_ids), "tts")
    if msg is not None and msg.state == "queued" and core.dispatcher is not None:
        core.dispatcher.submit(msg.session_id, msg.id)


async def finalise_driver_message(
    core: Core, db: AsyncSession, s: CodingSession, msg: CodingMessage, text: str
) -> list[str]:
    """Classify a driver message and queue it, or ask which project. Commits.

    Returns the ids of to_driver messages created (for TTS). The caller hands a
    queued message to the dispatcher (see `after_commit`).
    """
    msg.text = text
    if s.status in ENDED_STATUSES:
        # End was tapped while this recording was transcribing: don't revive the session.
        msg.state = "failed"
        msg.error = SESSION_ENDED
        msg.updated_at = utcnow()
        await db.commit()
        return []
    projects = await core.projects()
    last = await last_to_driver(db, s.id)
    result = await intent.classify(core.speech, text, projects, bool(s.project_dir), last)
    now = utcnow()

    if not s.project_dir:
        if not result.project_dir:
            # Ask. The first unresolved prompt is held (failed + WAITING) and merged
            # into the message that finally names the project.
            waiting = await _waiting_message(db, s.id, exclude=msg.id)
            msg.state = "failed"
            msg.error = PROJECT_NOT_RECOGNISED if waiting else WAITING_FOR_PROJECT
            msg.updated_at = now
            heard = waiting.text if waiting else text
            question = _new_to_driver(s, "question", f"Which project? I heard: {heard}")
            db.add(question)
            s.status = "needs_answer"
            _touch(s, now)
            await db.commit()
            return [question.id]

        s.project_dir = result.project_dir
        waiting = await _waiting_message(db, s.id, exclude=msg.id)
        if waiting is not None:
            merged = waiting.text or ""
            if intent.has_extra_instructions(text, result.project_dir):
                merged = f"{merged}\n\n{text}"
            msg.text = merged
            waiting.error = "Merged into a later message"
            waiting.updated_at = now
            result = await intent.classify(core.speech, merged, projects, True, last)

    if s.title == PLACEHOLDER_TITLE and result.title:
        s.title = result.title
    msg.merge_authorised = result.merge_authorised
    msg.state = "queued"
    msg.error = None
    msg.updated_at = now
    _touch(s, now)
    await db.commit()
    return []


async def _waiting_message(db: AsyncSession, session_id: str, exclude: str) -> CodingMessage | None:
    result = await db.execute(
        select(CodingMessage)
        .where(
            CodingMessage.session_id == session_id,
            CodingMessage.direction == "to_agent",
            CodingMessage.state == "failed",
            CodingMessage.error == WAITING_FOR_PROJECT,
            CodingMessage.id != exclude,
        )
        .order_by(CodingMessage.created_at)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def fail_driver_message(
    db: AsyncSession, s: CodingSession, msg: CodingMessage, error: str
) -> list[str]:
    """Mark a to_agent message failed and tell the driver why. Commits."""
    now = utcnow()
    msg.state = "failed"
    msg.error = error
    msg.updated_at = now
    if s.status in ENDED_STATUSES:
        msg.error = SESSION_ENDED  # nobody is waiting for a reply on an ended session
        await db.commit()
        return []
    if error == TRANSCRIPTION_UNAVAILABLE:
        spoken = "Transcription is unavailable, so I couldn't hear that message. Please type it instead."
    else:
        spoken = f"Sorry, I couldn't use that recording. {error}."
    reply = _new_to_driver(s, "error", spoken)
    db.add(reply)
    # A brand-new session whose only prompt failed has nothing for the agent to do.
    delivered = await db.execute(
        select(func.count(CodingMessage.id)).where(
            CodingMessage.session_id == s.id,
            CodingMessage.direction == "to_agent",
            CodingMessage.state.in_(("queued", "done")),
        )
    )
    if s.status == "starting" and delivered.scalar_one() == 0:
        s.status = "error"
    _touch(s, now)
    await db.commit()
    return [reply.id]


async def update_session(
    core: Core, db: AsyncSession, s: CodingSession, title: str | None, progress_interval_s: int | None
) -> CodingSession:
    if title is not None:
        s.title = title.strip() or s.title
    if progress_interval_s is not None:
        s.progress_interval_s = progress_interval_s
    s.updated_at = utcnow()
    await db.commit()
    if progress_interval_s is not None and core.dispatcher is not None:
        core.dispatcher.update_interval(s.id, progress_interval_s)
    return s


async def end_session(core: Core, db: AsyncSession, s: CodingSession) -> CodingSession:
    """Queue an `end` for the agent and mark the session ending. Commits."""
    if s.status in ENDED_STATUSES:
        return s
    now = utcnow()
    end = CodingMessage(
        id=new_id(), session_id=s.id, direction="to_agent", kind="end", text=None,
        state="queued", merge_authorised=False, created_at=now, updated_at=now,
    )
    db.add(end)
    s.status = "ending"
    _touch(s, now)
    await db.commit()
    after_commit(core, [], end)
    return s


async def mark_heard(db: AsyncSession, msg: CodingMessage) -> CodingMessage:
    if msg.heard_at is None:
        now = utcnow()
        msg.heard_at = now
        msg.updated_at = now
        s = await db.get(CodingSession, msg.session_id)
        if s is not None:
            s.updated_at = now  # unheard_count changed
        await db.commit()
    return msg


def audio_file(core: Core, msg: CodingMessage) -> Path | None:
    if not msg.audio_path:
        return None
    base = core.settings.audio_dir.resolve()
    path = (base / msg.audio_path).resolve()
    if not path.is_relative_to(base) or not path.exists():
        return None
    return path


# ---------------------------------------------------------------------------
# Updates long-poll query
# ---------------------------------------------------------------------------

async def changes_since(
    db: AsyncSession, after: datetime | None
) -> tuple[list[CodingMessage], list[CodingSession]]:
    """to_driver messages in state ready and sessions changed after `after`.

    With `after`, rows changed since `after - UPDATES_OVERLAP` are returned: writers
    stamp `updated_at` just before they commit, so a row can become visible slightly
    after a poll that should have seen it. Rows from the overlap can repeat; callers
    decide what counts as new by comparing with `after` itself (see `has_new`).

    With no `after`, returns an initial sync: the newest unheard question/final/error
    replies (progress pings are never marked heard, so they're left out), oldest first,
    and the non-ended sessions.
    """
    msg_stmt = (
        select(CodingMessage)
        .where(CodingMessage.direction == "to_driver", CodingMessage.state == "ready")
        .execution_options(populate_existing=True)
    )
    sess_stmt = (
        select(CodingSession)
        .order_by(CodingSession.last_activity_at.desc())
        .execution_options(populate_existing=True)
    )
    if after is None:
        msg_stmt = (
            msg_stmt.where(
                CodingMessage.heard_at.is_(None),
                CodingMessage.kind.in_(("question", "final", "error")),
            )
            .order_by(CodingMessage.created_at.desc(), CodingMessage.id.desc())
            .limit(INITIAL_SYNC_LIMIT)
        )
        sess_stmt = sess_stmt.where(CodingSession.status != "ended")
    else:
        since = after - UPDATES_OVERLAP
        msg_stmt = (
            msg_stmt.where(CodingMessage.updated_at > since)
            .order_by(CodingMessage.created_at, CodingMessage.id)
            .limit(500)
        )
        sess_stmt = sess_stmt.where(CodingSession.updated_at > since)
    messages = list((await db.execute(msg_stmt)).scalars().all())
    if after is None:
        messages.reverse()
    sessions = list((await db.execute(sess_stmt)).scalars().all())
    return messages, sessions


def has_new(after: datetime, messages: list[CodingMessage], sessions: list[CodingSession]) -> bool:
    """Whether any row changed strictly after `after` (not just in the overlap window)."""
    return any(m.updated_at > after for m in messages) or any(s.updated_at > after for s in sessions)


# ---------------------------------------------------------------------------
# Agent events
# ---------------------------------------------------------------------------

_STATUS_DEFAULTS = {"question": "needs_answer", "final": "done"}
_EVENT_FIELDS = ("claude_session_id", "branch", "worktree", "title")


async def apply_event(
    core: Core,
    db: AsyncSession,
    s: CodingSession,
    kind: str,
    text: str | None = None,
    activity: list[str] | None = None,
    status: str | None = None,
    **fields: str | None,
) -> CodingMessage | None:
    """Apply an agent event (progress, question, final, error, status). Returns the
    to_driver message created, if any. Commits.

    An ended session is left as it is. While a session is ending, its last turn can
    still report, but only `ended` may change its status, so it can't come back to life.
    """
    if s.status == "ended":
        return None
    for name in _EVENT_FIELDS:
        value = fields.get(name)
        if value is not None:
            setattr(s, name, value)
    new_status = status or _STATUS_DEFAULTS.get(kind)
    if new_status and (s.status != "ending" or new_status == "ended"):
        s.status = new_status

    msg: CodingMessage | None = None
    if kind != "status":
        if kind == "progress" and activity:
            spoken = await intent.condense(core.speech, activity)
        else:
            spoken = (text or "").strip() or None
        if spoken:
            msg = _new_to_driver(s, kind, spoken)
            db.add(msg)
            _touch(s, utcnow())
    # Stamp after the condense call, right before commit, so the /updates cursor
    # can't pass this row while it is still uncommitted.
    s.updated_at = utcnow()
    await db.commit()
    return msg


class EventRecorder:
    """The SessionWorker's EventSink: writes events to the database and starts TTS."""

    def __init__(self, core: Core) -> None:
        self.core = core

    async def post_event(self, session_id: str, kind: str, **fields: object) -> None:
        async with self.core.sessionmaker() as db:
            s = await db.get(CodingSession, session_id)
            if s is None:
                logger.warning("event for an unknown session", extra={"session_id": session_id})
                return
            msg = await apply_event(self.core, db, s, kind, **fields)  # type: ignore[arg-type]
        if msg is not None:
            after_commit(self.core, [msg.id])


# ---------------------------------------------------------------------------
# Background steps: TTS and transcription
# ---------------------------------------------------------------------------

async def speak_message(core: Core, message_id: str) -> None:
    """Generate TTS for a to_driver message. Always ends in state `ready`."""
    async with core.sessionmaker() as db:
        msg = await db.get(CodingMessage, message_id)
        if msg is None or msg.state != "tts_pending":
            return
        audio_rel: str | None = None
        try:
            speech = intent.prepare_speech_text(msg.text or "")
            if speech and core.speech.can_speak:
                audio = b""
                for chunk in intent.split_for_tts(speech):
                    audio += await core.speech.speak(chunk)
                if audio:
                    out_dir = core.settings.audio_dir / msg.session_id
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / f"{msg.id}.mp3").write_bytes(audio)
                    audio_rel = f"{msg.session_id}/{msg.id}.mp3"
        except Exception as exc:
            logger.warning("TTS failed for message %s: %s", message_id, exc)
            audio_rel = None
        msg.audio_path = audio_rel
        msg.state = "ready"
        msg.updated_at = utcnow()
        await db.commit()


async def speak_messages(core: Core, message_ids: list[str]) -> None:
    for mid in message_ids:
        await speak_message(core, mid)


async def _transcribe(core: Core, msg: CodingMessage) -> tuple[str | None, str | None]:
    """(text, error)"""
    if not core.speech.can_transcribe:
        return None, TRANSCRIPTION_UNAVAILABLE
    path = core.settings.audio_dir / (msg.audio_path or "")
    if not msg.audio_path or not path.exists():
        return None, "Recording not found"
    try:
        text = await core.speech.transcribe(path)
    except Exception as exc:
        logger.warning("Transcription failed for message %s: %s", msg.id, exc)
        return None, "Transcription failed"
    text = (text or "").strip()
    if not text:
        return None, "The recording was empty"
    return text, None


async def process_driver_audio(core: Core, message_id: str) -> None:
    """Transcribe a to_agent recording, then classify and queue it."""
    async with core.sessionmaker() as db:
        msg = await db.get(CodingMessage, message_id)
        if msg is None or msg.state != "transcribing":
            return
        s = await db.get(CodingSession, msg.session_id)
        if s is None:
            return
        text, error = await _transcribe(core, msg)
        if text is None:
            speak = await fail_driver_message(db, s, msg, error or "Failed")
        else:
            speak = await finalise_driver_message(core, db, s, msg, text)
    after_commit(core, speak, msg)


# ---------------------------------------------------------------------------
# Start-up recovery
# ---------------------------------------------------------------------------

async def recover(core: Core) -> tuple[list[str], list[str]]:
    """After a restart (or a crash): report turns that were lost, and resume the
    background steps that were interrupted. Returns (transcribing ids, queued ids).

    A graceful stop already reported its lost turns, so this only finds sessions left
    `working` by a crash.
    """
    now = utcnow()
    async with core.sessionmaker() as db:
        stuck = list((await db.execute(
            select(CodingSession).where(CodingSession.status == "working")
        )).scalars().all())
        speak: list[str] = []
        for s in stuck:
            s.status = "error"
            reply = _new_to_driver(s, "error", LOST_TURN_TEXT)
            db.add(reply)
            speak.append(reply.id)
            _touch(s, now)
        tts = list((await db.execute(
            select(CodingMessage.id).where(CodingMessage.state == "tts_pending")
        )).scalars().all())
        transcribing = list((await db.execute(
            select(CodingMessage.id).where(CodingMessage.state == "transcribing")
            .order_by(CodingMessage.created_at)
        )).scalars().all())
        queued = list((await db.execute(
            select(CodingMessage.id).where(CodingMessage.state == "queued")
            .order_by(CodingMessage.created_at, CodingMessage.id)
        )).scalars().all())
        await db.commit()
    if stuck:
        logger.info("marked %s sessions as lost after a restart", len(stuck))
    pending_tts = [m for m in tts if m not in speak] + speak
    if pending_tts:
        core.spawn(speak_messages(core, pending_tts), "tts")
    for mid in transcribing:
        core.spawn(process_driver_audio(core, mid), "transcribe")
    return transcribing, queued
