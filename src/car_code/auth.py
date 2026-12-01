"""Bearer-token auth. There is one token per server; the phone sends it as
`Authorization: Bearer <token>`."""

import logging
import os
import secrets

from fastapi import HTTPException, Request

from car_code.config import Settings

log = logging.getLogger("car_code.auth")


def load_token(settings: Settings, *, rotate: bool = False) -> str:
    """The configured token, else the one saved in DATA_DIR/token, else a new one
    (saved there with mode 600)."""
    if settings.token and not rotate:
        return settings.token
    path = settings.token_file
    if not rotate:
        try:
            saved = path.read_text().strip()
            if saved:
                return saved
        except FileNotFoundError:
            pass
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    log.info("generated a new access token", extra={"path": str(path)})
    return token


def require_token(request: Request) -> None:
    expected: str = request.app.state.token
    header = request.headers.get("authorization", "")
    scheme, _, supplied = header.partition(" ")
    if scheme.lower() != "bearer" or not supplied or not secrets.compare_digest(
        supplied.strip().encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail="Missing or wrong access token",
                            headers={"WWW-Authenticate": "Bearer"})
