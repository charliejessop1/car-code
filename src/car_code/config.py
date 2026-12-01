"""Configuration from environment variables (prefix CAR_CODE_) and an optional .env file.

The .env file is read from the current directory, or from the path in $CAR_CODE_ENV_FILE.
"""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CAR_CODE_",
        env_file=os.environ.get("CAR_CODE_ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # HTTP server. Keep it on localhost and put a tunnel (Tailscale, Cloudflare) in front.
    host: str = "127.0.0.1"
    port: int = 8765
    # Bearer token for the phone. Empty: generated on first start and kept in DATA_DIR/token.
    token: str = ""

    # Filesystem layout
    data_dir: Path = Path("~/.local/share/car-code")
    projects_root: Path = Path("~/Projects")
    worktree_root: Path = Path("~/Projects/.car-code")

    # Claude Code CLI
    claude_bin: str = "claude"
    claude_model: str = ""  # empty: the CLI's default model
    idle_timeout_s: int = 1800  # stop an idle Claude process after this long (0 = never)
    system_prompt_file: Path | None = None  # empty: the bundled prompts/on_the_go.md
    branch_prefix: str = "car/"
    protected_branches: str = "main,master"
    # Keep ANTHROPIC_API_KEY (and other ANTHROPIC_*) in Claude's environment. Off by
    # default, so usage bills to the CLI's own login rather than an API key.
    allow_api_key: bool = False

    # Speech: "openai" (Whisper, a small chat model, TTS) or "none" (text only).
    # Empty picks openai when an OpenAI key is set.
    speech: Literal["", "openai", "none"] = ""
    openai_api_key: str = Field(
        default="", validation_alias=AliasChoices("CAR_CODE_OPENAI_API_KEY", "OPENAI_API_KEY")
    )
    openai_base_url: str = ""
    model_transcribe: str = "whisper-1"
    model_chat: str = "gpt-4o-mini"
    model_tts: str = "tts-1"
    tts_voice: str = "nova"

    log_level: str = "info"
    log_format: Literal["text", "json"] = "text"

    @field_validator("data_dir", "projects_root", "worktree_root", mode="after")
    @classmethod
    def _expand(cls, v: Path) -> Path:
        return v.expanduser()

    @field_validator("system_prompt_file", mode="before")
    @classmethod
    def _empty_is_none(cls, v: object) -> object:
        return None if v in ("", None) else v

    @field_validator("system_prompt_file", mode="after")
    @classmethod
    def _expand_prompt(cls, v: Path | None) -> Path | None:
        return v.expanduser() if v else None

    @field_validator("branch_prefix", mode="after")
    @classmethod
    def _branch_prefix(cls, v: str) -> str:
        v = v.strip().strip("/")
        return f"{v}/" if v else ""

    @property
    def speech_provider(self) -> str:
        if self.speech:
            return self.speech
        return "openai" if self.openai_api_key else "none"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "car-code.db"

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def token_file(self) -> Path:
        return self.data_dir / "token"

    @property
    def hook_script(self) -> Path:
        return PACKAGE_DIR / "agent" / "hooks" / "guard_push.py"

    @property
    def prompt_file(self) -> Path:
        return self.system_prompt_file or PACKAGE_DIR / "agent" / "prompts" / "on_the_go.md"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
