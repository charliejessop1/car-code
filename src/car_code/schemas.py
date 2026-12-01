"""Request and response bodies. See docs/api.md for the full contract."""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class MessageResponse(BaseModel):
    id: str
    session_id: str
    direction: str
    kind: str
    text: str | None
    audio_url: str | None
    state: str
    merge_authorised: bool
    heard_at: datetime | None
    created_at: datetime


class SessionResponse(BaseModel):
    id: str
    title: str
    project_dir: str | None
    branch: str | None
    worktree: str | None
    claude_session_id: str | None
    status: str
    progress_interval_s: int
    last_activity_at: datetime
    unheard_count: int
    latest_text: str | None
    created_at: datetime
    updated_at: datetime


class SessionDetail(SessionResponse):
    messages: list[MessageResponse]


class SessionUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    # 0 turns progress pings off; otherwise 10 s to an hour.
    progress_interval_s: int | None = Field(default=None, ge=0, le=3600)

    @field_validator("progress_interval_s")
    @classmethod
    def _interval_off_or_in_range(cls, v: int | None) -> int | None:
        if v is not None and 0 < v < 10:
            raise ValueError("progress_interval_s must be 0 (off) or between 10 and 3600")
        return v


class UpdatesResponse(BaseModel):
    cursor: str
    messages: list[MessageResponse]
    sessions: list[SessionResponse]


class StatusResponse(BaseModel):
    version: str
    projects: list[str]
    speech: str
    can_transcribe: bool
    can_speak: bool
    active_sessions: int
