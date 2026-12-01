"""SQLite tables: one row per coding session and one per message in either direction.

`to_agent` messages are the driver's prompts, interrupts and end requests.
`to_driver` messages are progress pings, questions, final replies and errors.

Timestamps are naive UTC. `updated_at` is set from Python on every write, because
the /updates long-poll compares it against a cursor taken from the same clock.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SESSION_STATUSES = ("starting", "working", "needs_answer", "done", "ending", "ended", "error")
TO_AGENT_KINDS = ("prompt", "interrupt", "end")
TO_DRIVER_KINDS = ("progress", "question", "final", "error")
TO_AGENT_STATES = ("transcribing", "queued", "done", "failed")
TO_DRIVER_STATES = ("tts_pending", "ready")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class CodingSession(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="New session")
    project_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    branch: Mapped[str | None] = mapped_column(Text, nullable=True)
    worktree: Mapped[str | None] = mapped_column(Text, nullable=True)
    claude_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="starting")
    progress_interval_s: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    last_activity_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow, index=True)


class CodingMessage(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(Text, nullable=False)  # to_agent | to_driver
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Relative to the audio dir: {session_id}/{message_id}.{ext}
    audio_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    merge_authorised: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    heard_at: Mapped[datetime | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow, index=True)
