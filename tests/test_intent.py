"""Routing, merge authorisation and speech text helpers (pure, plus classify with a fake model)."""

from typing import Any

from car_code import intent
from car_code.intent import LastToDriver, fallback_merge_authorised, fuzzy_project, prepare_speech_text, split_for_tts
from car_code.sessions import parse_cursor

PROJECTS = ["NotesApp", "mnemo", "HomeLab"]
MERGE_READBACK = ("Merging would add the subtract function to the main branch. Pushing main "
                  "deploys to production. Say yes to go ahead.")
# None of these authorise a merge, whatever the model says.
NOT_MERGE = [
    ("Fix the login bug and we'll merge it tomorrow", None),
    ("Should we merge it or wait?", None),
    ("What would happen if you merge to main now?", None),
    ("Run the tests before you merge it", None),
    ("Don't, whatever happens on the branch today, merge it", None),
    ("Merge it into main when the tests pass", None),
    ("fix the merge conflict", None),
]
IS_MERGE = ["Great, merge it into main.", "merge it", "OK merge to main please", "merge it to main"]


class FakeChat:
    """A speech provider whose chat model returns a fixed JSON answer."""

    name = "fake"
    can_transcribe = False
    can_chat = True
    can_speak = False

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.calls: list[str] = []

    async def chat_json(self, system: str, user: str) -> dict[str, Any]:
        self.calls.append(user)
        return self.answer

    async def chat_text(self, system: str, user: str) -> str:
        return "Running the tests now."


def test_fuzzy_project():
    assert fuzzy_project("notes app, add a dark mode toggle", PROJECTS) == "NotesApp"
    assert fuzzy_project("In home lab fix the backups", PROJECTS) == "HomeLab"
    assert fuzzy_project("add a dark mode toggle", PROJECTS) is None
    assert fuzzy_project("notes app", []) is None


def test_canonical_project():
    assert intent.canonical_project("notesapp", PROJECTS) == "NotesApp"
    assert intent.canonical_project("Notes App", PROJECTS) == "NotesApp"
    assert intent.canonical_project("other", PROJECTS) is None


def test_merge_fallback_is_conservative():
    q = lambda text: LastToDriver(text, "question")  # noqa: E731
    assert fallback_merge_authorised("merge it", None)
    assert fallback_merge_authorised("OK, merge to main please", None)
    assert not fallback_merge_authorised("don't merge it yet", None)
    assert not fallback_merge_authorised("fix the merge conflict", None)
    assert not fallback_merge_authorised("yes", q("Shall I run the tests?"))
    assert fallback_merge_authorised("yes", q("I'll merge car/x into main, which deploys. Confirm?"))
    # A read-back only counts when it was a question.
    assert not fallback_merge_authorised("yes", LastToDriver("I'll merge car/x into main.", "final"))
    assert not fallback_merge_authorised(
        "yes and also refactor the whole settings page while you are at it", q("Merge to main?")
    )


def test_merge_rejects_hedged_and_unrelated():
    conflict = LastToDriver(
        "There's a merge conflict with main in the README. Keep your version or theirs?", "question"
    )
    readback = LastToDriver(MERGE_READBACK, "question")
    for text, last in NOT_MERGE:
        assert not fallback_merge_authorised(text, last), text
        assert not fallback_merge_authorised(text, readback), text  # even after a read-back
    assert not fallback_merge_authorised("Yes keep my version", conflict)
    assert not fallback_merge_authorised("Yes, but not yet", readback)
    assert not fallback_merge_authorised("Yes, after lunch", readback)
    assert not fallback_merge_authorised("Yes?", readback)


def test_merge_accepts_explicit_requests():
    for text in IS_MERGE:
        assert fallback_merge_authorised(text, None), text
    assert fallback_merge_authorised("Yes, go ahead.", LastToDriver(MERGE_READBACK, "question"))


def test_speech_text_and_split():
    md = "# Done\n\nI changed **two** files:\n\n- `a.py`\n- [docs](http://x)\n\n```python\nprint(1)\n```\nAll good."
    out = prepare_speech_text(md)
    assert "(code omitted)" in out
    assert "```" not in out and "**" not in out and "#" not in out and "print(1)" not in out
    assert "docs" in out and "http" not in out
    long = " ".join(f"Sentence number {i} is here." for i in range(600))
    chunks = split_for_tts(long)
    assert len(chunks) > 1
    assert all(len(c) <= 4000 for c in chunks)
    assert all(c.endswith(".") for c in chunks)
    assert " ".join(chunks) == long


def test_parse_cursor():
    naive = parse_cursor("2026-11-30T09:12:00.123456")
    assert naive is not None and naive.tzinfo is None and naive.hour == 9
    assert parse_cursor("2026-11-30T09:12:00Z") == parse_cursor("2026-11-30T09:12:00")
    assert parse_cursor("2026-11-30T10:12:00+01:00") == parse_cursor("2026-11-30T09:12:00")
    # "+" decoded as a space from an unencoded query string
    assert parse_cursor("2026-11-30T10:12:00 01:00") == parse_cursor("2026-11-30T09:12:00")


async def test_classify_yes_after_readback_counts_even_if_model_says_no():
    model = FakeChat({"project_dir": None, "title": "t", "prompt": "yes", "merge_authorised": False})
    res = await intent.classify(model, "Yes, go ahead.", ["DemoApp"], True, LastToDriver(MERGE_READBACK, "question"))
    assert res.merge_authorised is True
    res = await intent.classify(
        model, "Yes, go ahead.", ["DemoApp"], True, LastToDriver("Shall I run the tests?", "question")
    )
    assert res.merge_authorised is False


async def test_classify_model_cannot_grant_merge_alone():
    model = FakeChat({"project_dir": None, "title": "t", "prompt": "p", "merge_authorised": True})
    conflict = LastToDriver(
        "There's a merge conflict with main in the README. Keep your version or theirs?", "question"
    )
    for text, last in NOT_MERGE + [("Yes keep my version", conflict)]:
        res = await intent.classify(model, text, ["DemoApp"], True, last)
        assert res.merge_authorised is False, text
    for text in IS_MERGE:
        res = await intent.classify(model, text, ["DemoApp"], True, None)
        assert res.merge_authorised is True, text


async def test_classify_model_can_veto_explicit_request():
    model = FakeChat({"project_dir": None, "title": "t", "prompt": "p", "merge_authorised": False})
    res = await intent.classify(model, "merge it", ["DemoApp"], True, None)
    assert res.merge_authorised is False


async def test_classify_only_accepts_real_projects():
    model = FakeChat({"project_dir": "Imaginary", "title": "Do it", "prompt": "p", "merge_authorised": False})
    res = await intent.classify(model, "notes app, do the thing", PROJECTS, False, None)
    assert res.project_dir == "NotesApp"  # the model's guess is rejected; the fuzzy match wins
    model.answer["project_dir"] = "notesapp"
    res = await intent.classify(model, "do the thing", PROJECTS, False, None)
    assert res.project_dir == "NotesApp"  # canonical spelling


async def test_classify_survives_a_bad_model_answer():
    model = FakeChat({"merge_authorised": "not a bool", "title": ["x"]})
    res = await intent.classify(model, "home lab, fix the backups", PROJECTS, False, None)
    assert res.project_dir == "HomeLab" and res.title.startswith("Home lab")


async def test_condense():
    assert await intent.condense(FakeChat({}), ["Bash: pytest"]) == "Running the tests now."
    from car_code.speech import NoSpeech
    assert await intent.condense(NoSpeech(), ["Read a.py", "Edit b.py", "Bash: pytest"]) == "Edit b.py. Bash: pytest."
    assert await intent.condense(NoSpeech(), []) is None
