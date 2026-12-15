"""Argv allowlist for local worktrees. There is no shell and no admin git command."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from engineering_agent.core.errors import PolicyError
from engineering_agent.core.redaction import cap_text, redact_text

ALLOWED_GIT = frozenset(
    {"status", "diff", "checkout", "add", "commit", "push", "clone", "fetch", "rev-parse"}
)
ALLOWED_PROGRAMS = frozenset({"git", "pytest", "ruff", "mypy"})
DEFAULT_BRANCHES = frozenset({"main", "master"})
SECRET_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTHORIZATION")


def scrubbed_env() -> dict[str, str]:
    kept: dict[str, str] = {}
    for name in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"):
        if name in os.environ:
            kept[name] = os.environ[name]
    kept["GIT_AUTHOR_NAME"] = "Engineering Agent"
    kept["GIT_AUTHOR_EMAIL"] = "agent@localhost"
    kept["GIT_COMMITTER_NAME"] = "Engineering Agent"
    kept["GIT_COMMITTER_EMAIL"] = "agent@localhost"
    return kept


def ensure_inside(root: Path, candidate: Path) -> Path:
    root_resolved = root.resolve()
    candidate_resolved = candidate.resolve()
    if not candidate_resolved.is_relative_to(root_resolved):
        raise PolicyError("path escapes the workspace worktree")
    return candidate_resolved


def validate_argv(argv: list[str], extra_commands: frozenset[str]) -> None:
    if not argv:
        raise PolicyError("empty command")
    program = Path(argv[0]).name
    joined = " ".join(argv)
    if program == "git":
        if len(argv) < 2 or argv[1] not in ALLOWED_GIT:
            raise PolicyError("git subcommand is not allowed")
        if "--force" in argv or "-f" in argv or "--force-with-lease" in argv:
            raise PolicyError("forced git operations are refused")
        if argv[1] == "push":
            refs = [arg for arg in argv[2:] if not arg.startswith("-")]
            for ref in refs:
                destination = ref.split(":")[-1]
                if destination in DEFAULT_BRANCHES:
                    raise PolicyError("push to the default branch is refused")
        return
    if program in ALLOWED_PROGRAMS:
        return
    if joined in extra_commands or program in extra_commands:
        return
    raise PolicyError("command is not on the allowlist")


class CommandRunner:
    def __init__(self, runner: object | None = None) -> None:
        self._runner = runner or subprocess.run

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        root: Path,
        extra_commands: frozenset[str] = frozenset(),
        timeout: float = 60.0,
    ) -> str:
        validate_argv(argv, extra_commands)
        safe_cwd = ensure_inside(root, cwd)
        if argv[0] == "git" and len(argv) > 1 and argv[1] == "push":
            self._refuse_default_branch_head(safe_cwd)
        env = scrubbed_env()
        completed = self._runner(  # type: ignore[operator]
            argv,
            cwd=safe_cwd,
            env=env,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        output = cap_text(redact_text((completed.stdout or "") + (completed.stderr or "")), 16_000)
        if completed.returncode != 0:
            raise PolicyError(output or f"command exited {completed.returncode}")
        return output

    def _refuse_default_branch_head(self, cwd: Path) -> None:
        probe = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd,
            env=scrubbed_env(),
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        branch = (probe.stdout or "").strip()
        if branch in DEFAULT_BRANCHES:
            raise PolicyError("push to the default branch is refused")
