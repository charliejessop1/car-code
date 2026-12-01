"""One headless `claude -p` process per coding session, driven over stream-json.

Behaviour verified against claude 2.1.332 (see README "CLI behaviour"):
- stdin user line: {"type":"user","message":{"role":"user","content":"..."}}; the
  process stays alive between turns and each new line starts a new turn.
- stdout: a `system/init` event (with session_id) at the start of every turn,
  `assistant` events whose content holds `text` / `tool_use` blocks, and one
  `result` event per turn ({result, is_error, subtype, session_id, num_turns}).
- Interrupt: a `control_request` {"subtype":"interrupt"} on stdin ends the turn
  with an is_error result and keeps the process alive. SIGINT also ends the turn
  but the process then exits (rc 0); `--resume <id>` continues the conversation.
- `--resume <unknown id>`: an is_error result with num_turns 0, no init, exit 1.
"""

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import uuid
from collections import deque
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("car_code.claude")

# ---------------------------------------------------------------------------
# Environment and command line
# ---------------------------------------------------------------------------

# Kept even though it matches a stripped prefix: `claude setup-token` auth is subscription auth.
_KEEP_ENV = {"CLAUDE_CODE_OAUTH_TOKEN"}
_STRIP_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_")
_STRIP_EXACT = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT"}


def build_env(
    base: Mapping[str, str],
    merge_flag_path: Path,
    *,
    projects_root: Path | None = None,
    worktree_root: Path | None = None,
    allow_api_key: bool = False,
    protected_branches: str | None = None,
) -> dict[str, str]:
    """Child environment: no inherited Claude Code session variables and, unless
    allow_api_key, no ANTHROPIC_* variables (so usage bills to the CLI's subscription
    login), plus what the guard hook reads: the merge flag path, and the projects and
    worktree roots (to protect the user's own checkout)."""
    def keep(k: str) -> bool:
        if k in _KEEP_ENV:
            return True
        if k.startswith("ANTHROPIC_"):
            return allow_api_key
        return not (k.startswith(_STRIP_PREFIXES) or k in _STRIP_EXACT)

    env = {k: v for k, v in base.items() if keep(k)}
    if not allow_api_key:
        env.pop("ANTHROPIC_API_KEY", None)  # explicit, whatever the rules above say
    env["CAR_CODE_MERGE_FLAG"] = str(merge_flag_path)
    for key in ("CAR_CODE_PROJECTS_ROOT", "CAR_CODE_WORKTREE_ROOT"):
        env.pop(key, None)
    if protected_branches:
        env["CAR_CODE_PROTECTED_BRANCHES"] = protected_branches
    if projects_root is not None:
        env["CAR_CODE_PROJECTS_ROOT"] = str(projects_root)
    if worktree_root is not None:
        env["CAR_CODE_WORKTREE_ROOT"] = str(worktree_root)
    return env


def build_command(
    claude_bin: str,
    *,
    system_prompt_file: Path,
    settings_file: Path,
    resume_id: str | None = None,
    model: str | None = None,
) -> list[str]:
    cmd = [
        claude_bin,
        "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--permission-mode", "bypassPermissions",
        "--disallowedTools", "AskUserQuestion",
        "--append-system-prompt-file", str(system_prompt_file),
        "--settings", str(settings_file),
    ]
    if model:
        cmd += ["--model", model]
    if resume_id:
        cmd += ["--resume", resume_id]
    assert "--bare" not in cmd  # --bare skips the OAuth login and would need an API key
    return cmd


def hook_settings(python_bin: str, hook_script: Path) -> dict[str, Any]:
    """The --settings JSON that installs the PreToolUse guard on Bash."""
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{shlex.quote(python_bin)} {shlex.quote(str(hook_script))}",
                            "timeout": 30,
                        }
                    ],
                }
            ]
        }
    }


def user_line(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


def interrupt_line(request_id: str) -> str:
    return json.dumps(
        {"type": "control_request", "request_id": request_id, "request": {"subtype": "interrupt"}}
    ) + "\n"


# ---------------------------------------------------------------------------
# Stream parsing (pure, unit tested against recorded lines)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Init:
    session_id: str
    api_key_source: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class Activity:
    line: str


@dataclass(frozen=True)
class Result:
    text: str
    is_error: bool
    session_id: str | None
    subtype: str | None = None
    num_turns: int | None = None
    terminal_reason: str | None = None


@dataclass(frozen=True)
class ControlResponse:
    request_id: str | None
    ok: bool


@dataclass(frozen=True)
class Exited:
    returncode: int | None
    stderr_tail: str = ""


type StreamEvent = Init | Activity | Result | ControlResponse

_SENTENCE_END = re.compile(r"(?<=[.!?])\s")
_WS = re.compile(r"\s+")


def _rel(path: str, worktree: Path | None) -> str:
    if worktree and path:
        try:
            return str(Path(path).resolve().relative_to(worktree.resolve()))
        except ValueError:
            pass
    return path


def activity_for_tool(name: str, tool_input: Mapping[str, Any], worktree: Path | None) -> str:
    match name:
        case "Edit" | "MultiEdit" | "Write":
            verb = "Write" if name == "Write" else "Edit"
            return f"{verb} {_rel(str(tool_input.get('file_path', '')), worktree)}".rstrip()
        case "NotebookEdit":
            return f"Edit {_rel(str(tool_input.get('notebook_path', '')), worktree)}".rstrip()
        case "Read":
            return f"Read {_rel(str(tool_input.get('file_path', '')), worktree)}".rstrip()
        case "Bash":
            cmd = _WS.sub(" ", str(tool_input.get("command", ""))).strip()
            return f"Bash: {cmd[:80]}"
        case "Grep":
            return f"Grep {tool_input.get('pattern', '')}".rstrip()
        case "Task" | "Agent":
            return f"Task: {tool_input.get('description', '')}".rstrip(": ").rstrip()
        case _:
            return name


def text_snippet(text: str, max_len: int = 120) -> str | None:
    """First sentence of an assistant text block, at most max_len characters."""
    flat = _WS.sub(" ", text).strip()
    if not flat:
        return None
    first = _SENTENCE_END.split(flat, maxsplit=1)[0]
    if len(first) > max_len:
        first = first[: max_len - 1].rstrip() + "…"
    return first


def parse_event(obj: Mapping[str, Any], worktree: Path | None = None) -> list[StreamEvent]:
    """Turn one decoded stdout object into the events the worker cares about."""
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init" and obj.get("session_id"):
        return [Init(obj["session_id"], obj.get("apiKeySource"), obj.get("model"))]
    if kind == "assistant":
        out: list[StreamEvent] = []
        for block in (obj.get("message") or {}).get("content") or []:
            if not isinstance(block, Mapping):
                continue
            if block.get("type") == "tool_use":
                out.append(Activity(activity_for_tool(str(block.get("name", "")), block.get("input") or {}, worktree)))
            elif block.get("type") == "text":
                snip = text_snippet(str(block.get("text", "")))
                if snip:
                    out.append(Activity(snip))
        return out
    if kind == "result":
        return [
            Result(
                text=str(obj.get("result") or ""),
                is_error=bool(obj.get("is_error")),
                session_id=obj.get("session_id"),
                subtype=obj.get("subtype"),
                num_turns=obj.get("num_turns"),
                terminal_reason=obj.get("terminal_reason"),
            )
        ]
    if kind == "control_response":
        resp = obj.get("response") or {}
        return [ControlResponse(resp.get("request_id"), resp.get("subtype") == "success")]
    return []


def parse_line(line: str | bytes, worktree: Path | None = None) -> list[StreamEvent]:
    if isinstance(line, bytes):
        line = line.decode("utf-8", errors="replace")
    line = line.strip()
    if not line:
        return []
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        log.debug("non-JSON stdout line", extra={"line": line[:200]})
        return []
    return parse_event(obj, worktree) if isinstance(obj, Mapping) else []


# ---------------------------------------------------------------------------
# Process wrapper
# ---------------------------------------------------------------------------


@dataclass
class ClaudeSpec:
    claude_bin: str
    cwd: Path
    system_prompt_file: Path
    settings_file: Path
    merge_flag_path: Path
    resume_id: str | None = None
    model: str | None = None
    projects_root: Path | None = None
    worktree_root: Path | None = None
    allow_api_key: bool = False
    # Comma-separated branch names the guard protects; None keeps its default (main, master).
    protected_branches: str | None = None
    base_env: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))


class ClaudeProcess:
    """Async wrapper: write user lines, read parsed events, interrupt, stop."""

    _STREAM_LIMIT = 64 * 1024 * 1024  # tool results can make single lines very large

    def __init__(self, spec: ClaudeSpec) -> None:
        self.spec = spec
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._stderr_task: asyncio.Task[None] | None = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc else None

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        cmd = build_command(
            self.spec.claude_bin,
            system_prompt_file=self.spec.system_prompt_file,
            settings_file=self.spec.settings_file,
            resume_id=self.spec.resume_id,
            model=self.spec.model,
        )
        env = build_env(
            self.spec.base_env,
            self.spec.merge_flag_path,
            projects_root=self.spec.projects_root,
            worktree_root=self.spec.worktree_root,
            allow_api_key=self.spec.allow_api_key,
            protected_branches=self.spec.protected_branches,
        )
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.spec.cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._STREAM_LIMIT,
            start_new_session=True,  # SIGINT to the daemon's group must not hit children
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        log.info("claude started", extra={"pid": self._proc.pid, "cwd": str(self.spec.cwd),
                                          "resume": self.spec.resume_id})

    async def _drain_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while True:
            try:
                raw = await self._proc.stderr.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                self._stderr_tail.append(line)
                log.debug("claude stderr", extra={"pid": self.pid, "line": line[:500]})

    async def _write(self, data: str) -> None:
        if not self._proc or not self._proc.stdin or self._proc.stdin.is_closing():
            raise BrokenPipeError("claude stdin is closed")
        self._proc.stdin.write(data.encode())
        await self._proc.stdin.drain()

    async def send_user(self, text: str) -> None:
        await self._write(user_line(text))

    async def request_interrupt(self) -> str:
        request_id = f"sb-int-{uuid.uuid4().hex[:12]}"
        await self._write(interrupt_line(request_id))
        return request_id

    def sigint(self) -> None:
        if self.alive and self._proc:
            self._proc.send_signal(signal.SIGINT)

    async def events(self) -> AsyncIterator[StreamEvent | Exited]:
        """Yield parsed events until stdout closes, then one Exited."""
        assert self._proc and self._proc.stdout
        while True:
            try:
                raw = await self._proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                log.warning("oversized stdout line skipped", extra={"pid": self.pid})
                continue
            if not raw:
                break
            for ev in parse_line(raw, self.spec.cwd):
                yield ev
        rc = await self._proc.wait()
        if self._stderr_task:
            try:
                await asyncio.wait_for(self._stderr_task, timeout=2)
            except (TimeoutError, asyncio.CancelledError):
                pass
        yield Exited(rc, "\n".join(self._stderr_tail))

    async def wait(self, timeout: float) -> bool:
        if not self._proc:
            return True
        try:
            await asyncio.wait_for(self._proc.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def stop(self, grace_s: float = 10.0) -> None:
        """Close stdin, give the CLI time to finish and exit, then SIGTERM, then SIGKILL."""
        if not self._proc:
            return
        if self._proc.stdin and not self._proc.stdin.is_closing():
            self._proc.stdin.close()
        if await self.wait(grace_s):
            return
        log.warning("claude did not exit after stdin closed; terminating", extra={"pid": self.pid})
        self._proc.terminate()
        if await self.wait(5):
            return
        self._proc.kill()
        await self.wait(5)
