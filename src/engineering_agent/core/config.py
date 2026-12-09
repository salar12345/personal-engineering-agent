"""XDG paths and the localhost-only process settings."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from engineering_agent.core.errors import ConfigError


def _xdg(env_name: str, default: str) -> Path:
    raw = os.environ.get(env_name)
    if raw:
        return Path(raw).expanduser()
    return Path.home() / default


class AppPaths:
    """Files that must stay outside the git repository."""

    def __init__(self, config_dir: Path, data_dir: Path, state_dir: Path) -> None:
        self.config_dir = config_dir
        self.data_dir = data_dir
        self.state_dir = state_dir

    @property
    def master_key(self) -> Path:
        return self.config_dir / "master.key"

    @property
    def api_token(self) -> Path:
        return self.config_dir / "api-token"

    @property
    def active_workspace_file(self) -> Path:
        return self.state_dir / "active-workspace"

    @property
    def log_dir(self) -> Path:
        return self.state_dir / "logs"

    def workspace_dir(self, workspace_id: str) -> Path:
        return self.data_dir / "workspaces" / workspace_id

    def personal_knowledge_dir(self) -> Path:
        return self.data_dir / "personal"

    def worktree_root(self, workspace_id: str) -> Path:
        return self.data_dir / "worktrees" / workspace_id

    def ensure(self) -> None:
        for path in (self.config_dir, self.data_dir, self.state_dir, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    """Non-secret process settings. Secrets live in the encrypted store."""

    model_config = SettingsConfigDict(env_prefix="AGENT_", extra="ignore")

    bind_host: str = "127.0.0.1"
    bind_port: int = 8765
    database_url: str = "postgresql+psycopg://agent_app:agent_app@127.0.0.1:5432/engineering_agent"
    migration_database_url: str = (
        "postgresql+psycopg://agent:agent@127.0.0.1:5432/engineering_agent"
    )
    log_level: str = "INFO"
    config_dir: Path = Field(
        default_factory=lambda: _xdg("XDG_CONFIG_HOME", ".config") / "engineering-agent"
    )
    data_dir: Path = Field(
        default_factory=lambda: _xdg("XDG_DATA_HOME", ".local/share") / "engineering-agent"
    )
    state_dir: Path = Field(
        default_factory=lambda: _xdg("XDG_STATE_HOME", ".local/state") / "engineering-agent"
    )

    @field_validator("bind_host")
    @classmethod
    def localhost_only(cls, value: str) -> str:
        if value != "127.0.0.1":
            raise ValueError("bind_host must be 127.0.0.1")
        return value

    @property
    def paths(self) -> AppPaths:
        return AppPaths(self.config_dir, self.data_dir, self.state_dir)


def load_settings() -> Settings:
    """Apply packaged defaults, then the outside-repo toml, then the environment."""
    paths = AppPaths(
        _xdg("XDG_CONFIG_HOME", ".config") / "engineering-agent",
        _xdg("XDG_DATA_HOME", ".local/share") / "engineering-agent",
        _xdg("XDG_STATE_HOME", ".local/state") / "engineering-agent",
    )
    toml_path = paths.config_dir / "config.toml"
    data: dict[str, object] = {}
    if toml_path.exists():
        import tomllib

        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    try:
        return Settings(**cast(dict[str, Any], data))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
