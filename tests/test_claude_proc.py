"""Stream parsing against stdout lines recorded from claude 2.1.332 during the phase-0 spike."""

import json
from pathlib import Path

import pytest

from car_code.agent.claude_proc import (
    Activity,
    ControlResponse,
    Init,
    Result,
    activity_for_tool,
    build_command,
    build_env,
    hook_settings,
    interrupt_line,
    parse_line,
    text_snippet,
    user_line,
)

FIXTURES = Path(__file__).parent / "fixtures"


def events_from(name: str, worktree: Path | None = None) -> list:
    out = []
    for line in (FIXTURES / f"{name}.jsonl").read_text().splitlines():
        out.extend(parse_line(line, worktree))
    return out


def of_type(events: list, cls: type) -> list:
    return [e for e in events if isinstance(e, cls)]


def test_two_turns_on_one_process():
    evs = events_from("two_turns_with_bash")
    inits = of_type(evs, Init)
    results = of_type(evs, Result)
    # An init event is emitted at the start of every turn, with a stable session id.
    assert len(inits) == 2
    assert {i.session_id for i in inits} == {"42e4e45d-1e40-4314-b159-4e571e04e481"}
    assert inits[0].api_key_source == "none"  # subscription login, not an API key
    assert [r.text for r in results] == ["one", "done"]
    assert all(not r.is_error for r in results)
    assert results[0].session_id == inits[0].session_id
    assert "Bash: echo hi" in [a.line for a in of_type(evs, Activity)]


def test_sigint_result_is_error_and_aborted():
    results = of_type(events_from("sigint_during_tool"), Result)
    assert len(results) == 1
    r = results[0]
    assert r.is_error and r.subtype == "error_during_execution"
    assert r.terminal_reason == "aborted_tools"


def test_control_interrupt_then_next_turn():
    evs = events_from("control_interrupt_then_turn")
    assert of_type(evs, ControlResponse) == [ControlResponse("req_1", True)]
    results = of_type(evs, Result)
    assert [r.is_error for r in results] == [True, False]
    assert results[1].text == "alive"


def test_hook_denials_surface_in_result():
    r = of_type(events_from("hook_exit2_deny"), Result)[0]
    assert "test guard" in r.text and not r.is_error
    r2 = of_type(events_from("hook_json_deny"), Result)[0]
    assert "test guard JSON" in r2.text


def test_resume_keeps_session_id():
    evs = events_from("resume_after_interrupt")
    assert of_type(evs, Init)[0].session_id == "08472c89-1595-40e2-8504-0d0dd17e0e02"
    assert of_type(evs, Result)[-1].session_id == "08472c89-1595-40e2-8504-0d0dd17e0e02"


def test_resume_unknown_session_shape():
    evs = events_from("resume_unknown_session")
    assert of_type(evs, Init) == []
    (r,) = of_type(evs, Result)
    assert r.is_error and r.num_turns == 0


def test_parse_ignores_noise():
    assert parse_line("") == []
    assert parse_line("not json") == []
    assert parse_line('{"type":"rate_limit_event"}') == []
    assert parse_line('{"type":"system","subtype":"thinking_tokens"}') == []


@pytest.mark.parametrize(
    ("name", "inp", "expected"),
    [
        ("Edit", {"file_path": "/wt/backend/app/x.py"}, "Edit backend/app/x.py"),
        ("MultiEdit", {"file_path": "/wt/a.py"}, "Edit a.py"),
        ("Write", {"file_path": "/wt/new.md"}, "Write new.md"),
        ("Read", {"file_path": "/wt/README.md"}, "Read README.md"),
        ("Read", {"file_path": "/elsewhere/f.txt"}, "Read /elsewhere/f.txt"),
        ("Bash", {"command": "pytest -q"}, "Bash: pytest -q"),
        ("Bash", {"command": "x" * 200}, "Bash: " + "x" * 80),
        ("Bash", {"command": "cd a &&\n  make   test"}, "Bash: cd a && make test"),
        ("Grep", {"pattern": "def main"}, "Grep def main"),
        ("Task", {"description": "Explore routes"}, "Task: Explore routes"),
        ("WebSearch", {"query": "x"}, "WebSearch"),
    ],
)
def test_activity_lines(name, inp, expected):
    assert activity_for_tool(name, inp, Path("/wt")) == expected


def test_text_snippet():
    assert text_snippet("I'll start by reading the routes. Then I will edit.") == "I'll start by reading the routes."
    long = "word " * 60
    s = text_snippet(long)
    assert s is not None and len(s) <= 120 and s.endswith("…")
    assert text_snippet("   \n ") is None
    assert text_snippet("Line one\nstill one. Two.") == "Line one still one."


def test_assistant_text_becomes_activity():
    line = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "hmm"},
        {"type": "text", "text": "Looking at the tests now. More."},
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "/wt/t.py"}},
    ]}})
    assert parse_line(line, Path("/wt")) == [Activity("Looking at the tests now."), Activity("Edit t.py")]


def test_stdin_lines():
    assert json.loads(user_line("hi")) == {"type": "user", "message": {"role": "user", "content": "hi"}}
    assert user_line("a\nb").count("\n") == 1  # one JSON line per message
    req = json.loads(interrupt_line("r1"))
    assert req == {"type": "control_request", "request_id": "r1", "request": {"subtype": "interrupt"}}


def test_build_env_strips_api_key_and_session_vars(tmp_path):
    base = {
        "PATH": "/bin",
        "HOME": "/home/x",
        "ANTHROPIC_API_KEY": "sk-should-not-pass",
        "ANTHROPIC_AUTH_TOKEN": "nope",
        "ANTHROPIC_BASE_URL": "http://proxy",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "abc",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_OAUTH_TOKEN": "keep-me",
    }
    env = build_env(base, tmp_path / "allow-merge")
    assert "ANTHROPIC_API_KEY" not in env
    assert not any(k.startswith("ANTHROPIC_") for k in env)
    assert "CLAUDECODE" not in env and "CLAUDE_CODE_SESSION_ID" not in env
    assert "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "keep-me"
    assert env["PATH"] == "/bin" and env["HOME"] == "/home/x"
    assert env["CAR_CODE_MERGE_FLAG"] == str(tmp_path / "allow-merge")
    assert "CAR_CODE_PROJECTS_ROOT" not in env and "CAR_CODE_WORKTREE_ROOT" not in env


def test_build_env_passes_the_roots_to_the_hook(tmp_path):
    base = {"PATH": "/bin", "CAR_CODE_PROJECTS_ROOT": "/stale"}
    env = build_env(base, tmp_path / "allow-merge", projects_root=tmp_path / "Projects",
                    worktree_root=tmp_path / "Projects" / ".car")
    assert env["CAR_CODE_PROJECTS_ROOT"] == str(tmp_path / "Projects")
    assert env["CAR_CODE_WORKTREE_ROOT"] == str(tmp_path / "Projects" / ".car")


def test_build_env_can_keep_the_api_key_and_set_protected_branches(tmp_path):
    base = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-x", "CLAUDECODE": "1"}
    env = build_env(base, tmp_path / "allow-merge", allow_api_key=True, protected_branches="main,release")
    assert env["ANTHROPIC_API_KEY"] == "sk-x"
    assert "CLAUDECODE" not in env
    assert env["CAR_CODE_PROTECTED_BRANCHES"] == "main,release"


def test_build_command(tmp_path):
    cmd = build_command("claude", system_prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json")
    assert cmd[:2] == ["claude", "-p"]
    assert "--bare" not in cmd
    joined = " ".join(cmd)
    for flag in ("--input-format stream-json", "--output-format stream-json", "--verbose",
                 "--permission-mode bypassPermissions", "--disallowedTools AskUserQuestion",
                 f"--append-system-prompt-file {tmp_path / 'p.md'}", f"--settings {tmp_path / 's.json'}"):
        assert flag in joined
    assert "--resume" not in cmd
    cmd2 = build_command("claude", system_prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json",
                         resume_id="sid-1", model="opus")
    assert cmd2[-4:] == ["--model", "opus", "--resume", "sid-1"]


def test_hook_settings_shape(tmp_path):
    s = hook_settings("/venv/bin/python", tmp_path / "guard push.py")
    (entry,) = s["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Bash"
    assert entry["hooks"][0]["type"] == "command"
    assert entry["hooks"][0]["command"] == f"/venv/bin/python '{tmp_path / 'guard push.py'}'"
