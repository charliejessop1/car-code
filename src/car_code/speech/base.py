"""The speech/language provider interface.

car-code needs four things from a provider. Each is optional: a provider that lacks
one says so with its `can_*` flag, and car-code falls back to deterministic
behaviour (text-only prompts, fuzzy project matching, notifications instead of audio).
"""

from pathlib import Path
from typing import Any, Protocol


class SpeechProvider(Protocol):
    name: str
    can_transcribe: bool  # speech-to-text for the driver's recordings
    can_chat: bool  # a small chat model to route prompts and condense progress
    can_speak: bool  # text-to-speech for replies

    async def transcribe(self, path: Path) -> str:
        """Transcribe an audio file to text."""
        ...

    async def chat_json(self, system: str, user: str) -> dict[str, Any]:
        """One chat completion that returns a JSON object."""
        ...

    async def chat_text(self, system: str, user: str) -> str:
        """One chat completion that returns plain text."""
        ...

    async def speak(self, text: str) -> bytes:
        """Synthesise speech. `text` is at most TTS_CHUNK_CHARS long. Returns MP3 bytes."""
        ...


class UnsupportedError(RuntimeError):
    pass
