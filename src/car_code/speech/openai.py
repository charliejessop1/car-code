"""OpenAI provider: Whisper (or gpt-4o-transcribe) for speech-to-text, a small chat
model for routing and progress summaries, and the speech endpoint for replies.

Works with any OpenAI-compatible server that implements these endpoints, via
CAR_CODE_OPENAI_BASE_URL.
"""

import json
from pathlib import Path
from typing import Any

# Models that reject a custom temperature (reasoning models).
_NO_TEMPERATURE_PREFIXES = ("o1", "o3", "o4", "gpt-5")


def _accepts_temperature(model: str) -> bool:
    return not model.lower().startswith(_NO_TEMPERATURE_PREFIXES)


class OpenAISpeech:
    name = "openai"
    can_transcribe = True
    can_chat = True
    can_speak = True

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "",
        transcribe_model: str = "whisper-1",
        chat_model: str = "gpt-4o-mini",
        tts_model: str = "tts-1",
        voice: str = "nova",
    ) -> None:
        try:
            from openai import AsyncOpenAI
        except ImportError as e:  # pragma: no cover - depends on the install
            raise RuntimeError(
                "The openai package is not installed. Install car-code with the [openai] extra."
            ) from e
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url or None)
        self.transcribe_model = transcribe_model
        self.chat_model = chat_model
        self.tts_model = tts_model
        self.voice = voice

    def _chat_kwargs(self, temperature: float) -> dict[str, Any]:
        if _accepts_temperature(self.chat_model):
            return {"temperature": temperature}
        return {"reasoning_effort": "low"}

    async def transcribe(self, path: Path) -> str:
        with path.open("rb") as f:
            result = await self._client.audio.transcriptions.create(
                model=self.transcribe_model, file=f, response_format="text"
            )
        return result if isinstance(result, str) else getattr(result, "text", "")

    async def chat_json(self, system: str, user: str) -> dict[str, Any]:
        resp = await self._client.chat.completions.create(
            model=self.chat_model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            **self._chat_kwargs(0.2),
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        if not isinstance(data, dict):
            raise ValueError("the model did not return a JSON object")
        return data

    async def chat_text(self, system: str, user: str) -> str:
        resp = await self._client.chat.completions.create(
            model=self.chat_model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            **self._chat_kwargs(0.3),
        )
        return resp.choices[0].message.content or ""

    async def speak(self, text: str) -> bytes:
        resp = await self._client.audio.speech.create(
            model=self.tts_model, voice=self.voice, input=text, response_format="mp3"
        )
        return resp.content
