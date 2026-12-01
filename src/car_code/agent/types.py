"""The data a SessionWorker needs about a session and about one message to handle."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class Session(BaseModel):
    """A snapshot of a coding session. Unknown fields are ignored, missing optional ones default."""

    model_config = ConfigDict(extra="ignore")

    id: str
    title: str = ""
    project_dir: str | None = None
    branch: str | None = None
    worktree: str | None = None
    claude_session_id: str | None = None
    status: str = "starting"
    progress_interval_s: int = 60
    last_activity_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class WorkItem(BaseModel):
    """One driver message for the agent."""

    model_config = ConfigDict(extra="ignore")

    message_id: str
    session_id: str
    kind: str  # "prompt" | "interrupt" | "end"; anything else fails
    text: str | None = None
    merge_authorised: bool = False
    session: Session
