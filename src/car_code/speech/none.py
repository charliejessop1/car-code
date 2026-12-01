"""A provider with no speech or language model: text prompts only, replies without audio."""

from pathlib import Path
from typing import Any

from car_code.speech.base import UnsupportedError


class NoSpeech:
    name = "none"
    can_transcribe = False
    can_chat = False
    can_speak = False

    async def transcribe(self, path: Path) -> str:
        raise UnsupportedError("no speech-to-text provider configured")

    async def chat_json(self, system: str, user: str) -> dict[str, Any]:
        raise UnsupportedError("no chat model configured")

    async def chat_text(self, system: str, user: str) -> str:
        raise UnsupportedError("no chat model configured")

    async def speak(self, text: str) -> bytes:
        raise UnsupportedError("no text-to-speech provider configured")
