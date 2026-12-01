"""Command line: `car-code serve`, `car-code token`, `car-code doctor`."""

import argparse
import os
import shutil
import subprocess
import sys

from car_code import __version__
from car_code.config import Settings, get_settings


def _serve(settings: Settings) -> int:
    import uvicorn

    from car_code.app import create_app
    from car_code.logs import setup_logging

    setup_logging(settings.log_level, settings.log_format)
    app = create_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None,
                timeout_graceful_shutdown=20)
    return 0


def _token(settings: Settings, rotate: bool) -> int:
    from car_code.auth import load_token

    if settings.token and rotate:
        print("CAR_CODE_TOKEN is set in the environment; change it there.", file=sys.stderr)
        return 1
    print(load_token(settings, rotate=rotate))
    if rotate:
        print("Restart car-code for the new token to take effect.", file=sys.stderr)
    return 0


def _check(ok: bool, label: str, detail: str = "") -> bool:
    mark = "ok  " if ok else "FAIL"
    print(f"[{mark}] {label}" + (f": {detail}" if detail else ""))
    return ok


def _doctor(settings: Settings) -> int:
    from car_code.agent.worktrees import list_projects_sync

    good = True
    claude = shutil.which(settings.claude_bin) or (settings.claude_bin if os.path.isfile(settings.claude_bin) else None)
    good &= _check(bool(claude), "Claude Code CLI", claude or f"{settings.claude_bin!r} not found; set CAR_CODE_CLAUDE_BIN")
    if claude:
        try:
            v = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=30)
            good &= _check(v.returncode == 0, "claude --version", (v.stdout or v.stderr).strip())
        except Exception as e:
            good &= _check(False, "claude --version", repr(e))
    good &= _check(bool(shutil.which("git")), "git", shutil.which("git") or "not found")
    projects = list_projects_sync(settings.projects_root)
    good &= _check(bool(projects), f"projects under {settings.projects_root}",
                   ", ".join(projects[:10]) + (" …" if len(projects) > 10 else "")
                   if projects else "no git repos with an origin remote found")
    speech = settings.speech_provider
    _check(True, "speech provider", speech + ("" if speech != "none" else
                                                " (text prompts only; replies arrive as text notifications)"))
    if speech == "openai":
        try:
            import openai  # noqa: F401
            _check(True, "openai package")
        except ImportError:
            good &= _check(False, "openai package", "install car-code[openai]")
    _check(True, "data dir", str(settings.data_dir))
    _check(True, "listening on", f"http://{settings.host}:{settings.port}")
    return 0 if good else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="car-code", description="Drive Claude Code by voice from the car.")
    parser.add_argument("--version", action="version", version=f"car-code {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the server (default)")
    tok = sub.add_parser("token", help="print the access token for the phone app")
    tok.add_argument("--rotate", action="store_true", help="generate a new token")
    sub.add_parser("doctor", help="check the setup")
    args = parser.parse_args(argv)
    settings = get_settings()
    match args.command:
        case "token":
            return _token(settings, args.rotate)
        case "doctor":
            return _doctor(settings)
        case _:
            return _serve(settings)


if __name__ == "__main__":
    sys.exit(main())
