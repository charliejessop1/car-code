"""Speech and language providers. See base.SpeechProvider."""

from car_code.config import Settings
from car_code.speech.base import SpeechProvider, UnsupportedError
from car_code.speech.none import NoSpeech

__all__ = ["SpeechProvider", "UnsupportedError", "NoSpeech", "make_provider"]


def make_provider(settings: Settings) -> SpeechProvider:
    match settings.speech_provider:
        case "openai":
            if not settings.openai_api_key:
                raise RuntimeError("CAR_CODE_SPEECH=openai needs OPENAI_API_KEY")
            from car_code.speech.openai import OpenAISpeech

            return OpenAISpeech(
                settings.openai_api_key,
                base_url=settings.openai_base_url,
                transcribe_model=settings.model_transcribe,
                chat_model=settings.model_chat,
                tts_model=settings.model_tts,
                voice=settings.tts_voice,
            )
        case _:
            return NoSpeech()
