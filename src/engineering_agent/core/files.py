"""Local secret file helpers. The master key never enters the repository."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from engineering_agent.core.errors import ConfigError


def load_or_create_master_key(path: Path) -> bytes:
    if path.exists():
        key = path.read_bytes()
        if len(key) != 32:
            raise ConfigError("master key must be 32 bytes")
        return key
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.urandom(32)
    path.write_bytes(key)
    path.chmod(0o600)
    return key


def load_or_create_api_token(path: Path) -> str:
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o600)
    return token


def read_active_workspace(path: Path) -> str | None:
    if not path.exists():
        return None
    value = path.read_text(encoding="utf-8").strip()
    return value or None


def write_active_workspace(path: Path, workspace_id: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(workspace_id + "\n", encoding="utf-8")
