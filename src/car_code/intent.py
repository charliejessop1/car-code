"""Deterministic and model-assisted text logic: which project a prompt is about,
whether it authorises a merge, spoken progress summaries, and text prep for TTS.

Every model-assisted step has a deterministic fallback, so car-code works (minus
audio) with no speech provider configured.
"""

import asyncio
import difflib
import json
import logging
import re
from typing import NamedTuple

from pydantic import BaseModel

from car_code.speech import SpeechProvider

logger = logging.getLogger(__name__)

TTS_CHUNK_CHARS = 4000
CLASSIFY_TIMEOUT_S = 20
CONDENSE_TIMEOUT_S = 20


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9][A-Za-z0-9'_.-]*", text)


def canonical_project(name: str | None, projects: list[str]) -> str | None:
    """Return the project list's spelling of `name` if it matches one (case/space-insensitive)."""
    if not name:
        return None
    n = _norm(name)
    for p in projects:
        if _norm(p) == n:
            return p
    return None


def fuzzy_project(text: str, projects: list[str], max_words: int = 8) -> str | None:
    """Fuzzy-match windows of the text's first few words against the project list.

    "my notes app, add a button" -> "MyNotesApp". Windows of 1–3 words are
    compared with spaces and case removed; the best ratio >= 0.85 wins.
    """
    if not projects:
        return None
    words = _words(text)[:max_words]
    best, best_ratio = None, 0.0
    normed = [(p, _norm(p)) for p in projects if _norm(p)]
    for size in (3, 2, 1):
        for i in range(0, max(0, len(words) - size + 1)):
            window = _norm("".join(words[i:i + size]))
            if len(window) < 3:
                continue
            for p, pn in normed:
                ratio = difflib.SequenceMatcher(None, window, pn).ratio()
                if ratio > best_ratio:
                    best, best_ratio = p, ratio
    return best if best_ratio >= 0.85 else None


def fallback_title(text: str) -> str:
    words = text.split()
    title = " ".join(words[:6]).strip(" .,;:!?-")
    if len(words) > 6:
        title += "…"
    if not title:
        return "New session"
    return (title[0].upper() + title[1:])[:80]


class LastToDriver(NamedTuple):
    """The last to_driver message in a session: its text and kind (question, final, ...)."""
    text: str
    kind: str


# Merge authorisation is deterministic. A message authorises a merge only if it is a
# current, imperative merge request, or a short "yes" to a question that read back a
# merge into main. The model can veto an explicit request but never grant one alone.
_NEGATION = re.compile(r"\b(don't|do not|not|never|no|hold off|\w+n't)\b", re.I)
_NOT_NOW = re.compile(
    r"\b(will|\w+'ll|later|tomorrow|before|after|when|if|should|could|would|might|maybe|wait)\b",
    re.I,
)
_LEAD = r"(?:(?:ok|okay|yes|yeah|great|right|please|go ahead and|now|so)[,.!]?\s+)*"
_OBJECT = r"(?:\s+(?:it|this|that|the branch|the changes))?"
_TAIL = r"(?:\s+(?:now|please|and push))*"
# A sentence or clause that is itself the request: "Great, merge it into main."
_MERGE_CLAUSE = re.compile(
    rf"(?:^|[.!;,:]\s*){_LEAD}merge{_OBJECT}\s+(?:into|to)\s+(?:main|master){_TAIL}\s*(?:[.!,;]|$)",
    re.I,
)
# A whole short message: "merge it", "please merge it now".
_MERGE_SHORT = re.compile(rf"^\s*{_LEAD}merge{_OBJECT}{_TAIL}\s*[.!]?\s*$", re.I)
_CONFIRM = re.compile(r"^\s*(yes|yeah|yep|confirm(ed)?|go ahead|do it|correct)\b", re.I)


def _clean(text: str | None) -> str:
    return (text or "").replace("’", "'").replace("‘", "'").strip()


def _hedged(text: str) -> bool:
    """A question, a negation, or future/conditional wording anywhere in the message."""
    return "?" in text or bool(_NEGATION.search(text)) or bool(_NOT_NOW.search(text))


def explicit_merge_request(text: str) -> bool:
    """An imperative, current request to merge into main ("merge it", "merge to main")."""
    t = _clean(text)
    if not t or _hedged(t):
        return False
    return bool(_MERGE_CLAUSE.search(t) or _MERGE_SHORT.match(t))


def is_merge_readback(last: LastToDriver | None) -> bool:
    """The last thing said to the driver was a question reading back a merge into main."""
    if last is None or last.kind != "question":
        return False
    t = _clean(last.text).lower()
    return "merg" in t and ("main" in t or "master" in t) and "conflict" not in t


def confirms_merge_readback(text: str, last: LastToDriver | None) -> bool:
    """A short "yes"/"go ahead" straight after a merge read-back question."""
    t = _clean(text)
    if not t or _hedged(t) or len(t.split()) > 8 or not _CONFIRM.match(t):
        return False
    return is_merge_readback(last)


def fallback_merge_authorised(text: str, last_to_driver: LastToDriver | None) -> bool:
    """The deterministic rule: an explicit request, or a confirmation of a read-back."""
    return explicit_merge_request(text) or confirms_merge_readback(text, last_to_driver)


_FILLER = {
    "it", "its", "it's", "the", "a", "project", "repo", "repository", "in", "on", "for",
    "please", "um", "uh", "is", "that", "one", "called", "named", "this", "i", "mean", "oh",
    "sorry", "yes", "yeah", "ok", "okay", "so", "and",
}


def has_extra_instructions(text: str, project: str) -> bool:
    """Whether a "which project?" answer says more than just the project name."""
    pn = _norm(project)
    rest = [w for w in _words(text) if w.lower() not in _FILLER and _norm(w) not in pn]
    return len(rest) >= 3


# ---------------------------------------------------------------------------
# Classify
# ---------------------------------------------------------------------------

class ClassifyResult(BaseModel):
    project_dir: str | None = None
    title: str = ""
    prompt: str = ""
    merge_authorised: bool = False


_CLASSIFY_SYSTEM = (
    "You route spoken instructions from a driver to a coding agent working on one of "
    "their software projects. Input: the transcript, the list of project directory "
    "names, whether the session already has a project, and the last thing said to the "
    "driver. Output JSON with keys:\n"
    '- "project_dir": the exact name from the project list that the driver means (match '
    'loosely: "my notes app" means "MyNotesApp"), or null if unclear or the session '
    "already has a project.\n"
    '- "title": a short session title, 3-6 words, no project name.\n'
    '- "prompt": the instruction for the coding agent, cleaned of filler words and of '
    "the project name, otherwise complete.\n"
    '- "merge_authorised": true ONLY if the driver explicitly asks to merge into main '
    '(e.g. "merge it", "merge to main") or clearly confirms a merge that the last '
    "message read back to them. Anything else, including vague approval of other work, "
    "is false."
)


async def classify(
    speech: SpeechProvider,
    text: str,
    projects: list[str],
    has_project: bool,
    last_to_driver: LastToDriver | None,
) -> ClassifyResult:
    """Classify a driver message. Falls back to fuzzy matching when AI is unavailable."""
    confirm_of_readback = confirms_merge_readback(text, last_to_driver)
    deterministic_allows = explicit_merge_request(text) or confirm_of_readback
    fallback = ClassifyResult(
        project_dir=None if has_project else fuzzy_project(text, projects),
        title=fallback_title(text),
        prompt=text,
        merge_authorised=deterministic_allows,
    )
    if not speech.can_chat:
        return fallback
    try:
        user = json.dumps({
            "transcript": text,
            "projects": projects,
            "session_has_project": has_project,
            "last_message_to_driver": last_to_driver.text if last_to_driver else None,
            "last_message_kind": last_to_driver.kind if last_to_driver else None,
        })
        raw = await asyncio.wait_for(speech.chat_json(_CLASSIFY_SYSTEM, user), timeout=CLASSIFY_TIMEOUT_S)
        result = ClassifyResult.model_validate(raw)
    except Exception as exc:
        logger.warning("Coding classify failed, using fallback: %s", exc)
        return fallback

    project = None
    if not has_project:
        # Only accept names that really exist; otherwise try the fuzzy match.
        project = canonical_project(result.project_dir, projects) or fallback.project_dir
    title = (result.title or "").strip()[:80] or fallback.title
    # The model never grants a merge on its own: it needs the deterministic rule to agree.
    # A bare "yes" to a genuine merge read-back counts even if the model is over-cautious.
    merge = (bool(result.merge_authorised) and deterministic_allows) or confirm_of_readback
    return ClassifyResult(
        project_dir=project, title=title, prompt=result.prompt or text, merge_authorised=merge
    )


# ---------------------------------------------------------------------------
# Condense progress activity
# ---------------------------------------------------------------------------

_CONDENSE_SYSTEM = (
    "You turn a coding agent's recent activity log into one short spoken update for a "
    "driver who can only listen. Speak as the agent, in the first person (\"I'm running "
    "the tests\", not \"The coding agent is...\"). Write one plain sentence of 25 words or "
    "fewer about what is happening, with no file paths, code, or symbols. Name files by "
    "what they are (\"the upload route\"), not by path. If nothing is worth saying, "
    "reply with exactly NONE."
)


def fallback_condense(activity: list[str]) -> str | None:
    lines = [a.strip().rstrip(".") for a in activity if a and a.strip()]
    if not lines:
        return None
    return ". ".join(lines[-2:]) + "."


async def condense(speech: SpeechProvider, activity: list[str]) -> str | None:
    """One spoken sentence for the activity lines, or None if nothing is worth saying."""
    lines = [a.strip() for a in activity if a and a.strip()]
    if not lines:
        return None
    if not speech.can_chat:
        return fallback_condense(lines)
    try:
        text = await asyncio.wait_for(
            speech.chat_text(_CONDENSE_SYSTEM, "\n".join(lines[-60:])),
            timeout=CONDENSE_TIMEOUT_S,
        )
    except Exception as exc:
        logger.warning("Coding condense failed, using fallback: %s", exc)
        return fallback_condense(lines)
    text = text.strip().strip('"')
    if not text or text.upper().startswith("NONE"):
        return None
    words = text.split()
    return " ".join(words[:30])


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------

def prepare_speech_text(text: str) -> str:
    """Strip markdown for speech; code blocks become "(code omitted)"."""
    t = re.sub(r"```.*?(```|$)", " (code omitted) ", text, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)          # images
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)           # links
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)      # headings
    t = re.sub(r"^\s*>\s?", "", t, flags=re.M)               # quotes
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)           # bullets
    t = re.sub(r"^\s*\|?[-:\s|]{3,}\|?\s*$", "", t, flags=re.M)  # table rules
    t = t.replace("|", " ")
    t = re.sub(r"(\*\*|__|\*|~~)", "", t)
    t = re.sub(r"(?<!\w)_(\S[^_]*\S|\S)_(?!\w)", r"\1", t)
    t = re.sub(r"\n{2,}", ". ", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"\.\s*\.", ".", t)
    return t.strip()


def split_for_tts(text: str, limit: int = TTS_CHUNK_CHARS) -> list[str]:
    """Split at sentence boundaries into chunks of at most `limit` characters."""
    if len(text) <= limit:
        return [text] if text else []
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > limit:  # a single overlong sentence: hard split on a space
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if current:
                chunks.append(current)
                current = ""
            chunks.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) > limit:
            chunks.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        chunks.append(current)
    return [c for c in chunks if c]
