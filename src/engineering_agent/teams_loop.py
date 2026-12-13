"""Background Teams poller. Localhost cannot receive Microsoft webhooks."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx
import structlog

from engineering_agent.application.teams_policy import (
    AGENT_PREFIX,
    channel_questions,
    plain_text,
    private_unanswered,
)
from engineering_agent.core.errors import IntegrationAuthError
from engineering_agent.integrations.teams.client import (
    PUBLIC_CLIENT,
    SCOPES,
    TeamsClient,
    TeamsTokens,
    begin_device_login,
    poll_device_login,
    tokens_from_json,
    tokens_to_json,
)

log = structlog.get_logger(__name__)
CHAT_SCOPES = " ".join(
    [
        "offline_access",
        "https://graph.microsoft.com/User.Read",
        "https://graph.microsoft.com/Chat.ReadWrite",
    ]
)
STEADY = (
    "Watching team questions and private chats. "
    "A private chat is answered after five minutes with no reply from you."
)
CHANNELS_BLOCKED = (
    "Private chats are watched. Team channels need an admin to allow channel access."
)


class TeamsGraph(Protocol):
    def me(self) -> str: ...

    def chats(self) -> list[dict[str, Any]]: ...

    def chat_messages(self, chat_id: str) -> list[dict[str, Any]]: ...

    def send_chat(self, chat_id: str, text: str) -> None: ...

    def joined_teams(self) -> list[dict[str, Any]]: ...

    def channels(self, team_id: str) -> list[dict[str, Any]]: ...

    def channel_messages(self, team_id: str, channel_id: str) -> list[dict[str, Any]]: ...

    def reply_channel(
        self, team_id: str, channel_id: str, message_id: str, text: str
    ) -> None: ...


class StoredMailbox:
    """A Teams client that writes a refreshed sign-in back to the secret store."""

    def __init__(self, client: TeamsClient, save: Callable[[str], None]) -> None:
        self._client = client
        self._save = save

    def me(self) -> str:
        return self._client.me()

    def chats_with_members(self) -> list[dict[str, Any]]:
        return self._client.chats_with_members()

    def send_chat(self, chat_id: str, text: str) -> None:
        before = self._client.tokens
        self._client.send_chat(chat_id, text)
        _save_if_refreshed(self._save, before, self._client.tokens)


def open_mailbox(raw: str, save: Callable[[str], None]) -> StoredMailbox:
    return StoredMailbox(TeamsClient(tokens_from_json(raw)), save)


def start_teams(
    *,
    load_secret: Callable[[], str | None],
    save_secret: Callable[[str], None],
    answer: Callable[[str], str],
    state_path: Path,
) -> tuple[Callable[[], dict[str, object]], Callable[[bool], dict[str, object]]]:
    watching = read_watch_enabled(state_path)
    status: dict[str, object] = {
        "connected": False,
        "watching": watching,
        "user_code": "",
        "verification_uri": "https://login.microsoft.com/device",
        "detail": "Teams watcher is off." if not watching else "Starting Microsoft sign-in.",
    }
    lock = threading.Lock()

    def snapshot() -> dict[str, object]:
        with lock:
            return dict(status)

    def set_watching(enabled: bool) -> dict[str, object]:
        write_watch_enabled(state_path, enabled)
        with lock:
            status["watching"] = enabled
            status["user_code"] = ""
            if not enabled:
                status["detail"] = "Teams watcher is off."
            elif status["detail"] == "Teams watcher is off.":
                status["detail"] = "Teams watcher is on. The next check starts shortly."
            return dict(status)

    def progress(detail: str) -> None:
        with lock:
            status["detail"] = detail

    threading.Thread(
        target=_loop,
        args=(load_secret, save_secret, answer, state_path, status, lock, progress),
        name="teams-watch",
        daemon=True,
    ).start()
    return snapshot, set_watching


def watch_flag_path(state_path: Path) -> Path:
    return state_path.with_name("teams-watch.json")


def read_watch_enabled(state_path: Path) -> bool:
    path = watch_flag_path(state_path)
    if not path.exists():
        return True
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return True
    if isinstance(loaded, dict):
        return bool(loaded.get("enabled", True))
    return True


def write_watch_enabled(state_path: Path, enabled: bool) -> None:
    path = watch_flag_path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"enabled": enabled}), encoding="utf-8")
    temporary.replace(path)


def run_cycle(
    graph: TeamsGraph,
    answer: Callable[[str], str],
    state: dict[str, Any],
    state_path: Path,
    now: datetime,
    progress: Callable[[str], None] | None = None,
) -> str:
    me = graph.me()
    if _answer_private(graph, answer, state, state_path, me, now, progress):
        return "Answered a private chat that had been waiting five minutes."
    try:
        sent, blocked = _answer_channel(graph, answer, state, state_path, me, now, progress)
    except IntegrationAuthError:
        return CHANNELS_BLOCKED
    if sent:
        return "Answered a question in a team channel."
    if blocked:
        return CHANNELS_BLOCKED
    return STEADY


def _loop(
    load_secret: Callable[[], str | None],
    save_secret: Callable[[str], None],
    answer: Callable[[str], str],
    state_path: Path,
    status: dict[str, object],
    lock: threading.Lock,
    progress: Callable[[str], None],
) -> None:
    while True:
        if not read_watch_enabled(state_path):
            with lock:
                status["watching"] = False
                status["user_code"] = ""
                status["detail"] = "Teams watcher is off."
            time.sleep(2)
            continue
        with lock:
            status["watching"] = True
        try:
            raw = load_secret()
            if not raw:
                detail = _watch_private_chats(answer, state_path, progress)
                with lock:
                    status["connected"] = True
                    status["user_code"] = ""
                    status["detail"] = detail
                _pause(state_path, 20)
                continue
            tokens = tokens_from_json(raw)
            client = TeamsClient(tokens, client_id=PUBLIC_CLIENT)
            try:
                detail = run_cycle(
                    client,
                    answer,
                    _read_state(state_path),
                    state_path,
                    datetime.now(UTC),
                    progress,
                )
                _save_if_refreshed(save_secret, tokens, client.tokens)
            finally:
                client.close()
            with lock:
                status["connected"] = True
                status["user_code"] = ""
                status["detail"] = detail
        except IntegrationAuthError as exc:
            if "401" in str(exc):
                log.warning("teams_sign_in_rejected")
                try:
                    save_secret("")
                except Exception as clear_exc:
                    log.warning("teams_secret_clear_failed", error=type(clear_exc).__name__)
                with lock:
                    status["connected"] = False
                    status["detail"] = "Microsoft rejected the saved sign-in. Starting again."
            else:
                log.warning("teams_forbidden")
                with lock:
                    status["detail"] = CHANNELS_BLOCKED
        except Exception as exc:
            log.warning("teams_cycle_failed", error=type(exc).__name__, reason=str(exc)[:200])
            with lock:
                status["detail"] = "Teams check failed. It will try again."
        _pause(state_path, 20)


def _pause(state_path: Path, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not read_watch_enabled(state_path):
            return
        time.sleep(1)


def _colleague_request(name: str, text: str, history: object) -> str:
    lines: list[str] = []
    if isinstance(history, list):
        for item in history[-6:]:
            if not isinstance(item, dict):
                continue
            body = str(item.get("text") or "").strip()
            if not body:
                continue
            speaker = "غلام" if item.get("mine") else name
            lines.append(f"{speaker}: {body}")
    transcript = "\n".join(lines) if lines else f"{name}: {text.strip()}"
    return (
        "گفتگوی خصوصی تیمز، از قدیم به جدید:\n"
        f"{transcript}\n\n"
        f"فقط به آخرین پیام {name} جواب بده. جواب باید درست و کامل به فارسی باشد."
    )


def _watch_private_chats(
    answer: Callable[[str], str],
    state_path: Path,
    progress: Callable[[str], None],
) -> str:
    from engineering_agent.integrations.teams.chrome_ui import (
        ChromeTeams,
        gholam_message,
        should_answer_private,
    )

    window = ChromeTeams(state_path.parent / "teams-chrome")
    state = _read_state(state_path)
    seen = {str(item) for item in state.get("private_seen") or []}
    ignored = {str(item) for item in state.get("ignored_unread") or []}
    first_run = not bool(state.get("private_seeded"))
    chats = window.private_chats()
    unread_names = {str(chat["name"]) for chat in chats if chat.get("unread")}
    if first_run:
        state["private_seeded"] = True
        state["ignored_unread"] = sorted(unread_names)
        _write_state(state_path, state)
        return (
            "غلام is watching private chats. A new private message is answered automatically. "
            "Team channels are left alone."
        )
    pending = _pending(state)
    names = [str(chat["name"]) for chat in chats]
    candidates = [name for name in names if name in unread_names and name not in ignored]
    candidates += [name for name in pending if name not in candidates]
    for name in candidates:
        latest = window.latest_message(name)
        message_id = str(latest.get("id") or "")
        text = str(latest.get("text") or "")
        waiting = pending.get(name)
        if waiting and (bool(latest.get("mine")) or not message_id):
            # Someone (you) already answered in this chat, or it is gone: stop retrying.
            pending.pop(name, None)
            _save_private(state_path, state, seen, pending)
            continue
        if not text.strip() or not should_answer_private(
            first_run=False,
            unread=True,
            ignored=False,
            mine=bool(latest.get("mine")),
            message_id=message_id,
            seen=seen,
            text=text,
        ):
            if message_id:
                seen.add(message_id)
            pending.pop(name, None)
            continue
        attempts = int(waiting["attempts"]) if waiting and waiting.get("id") == message_id else 0
        progress(f"غلام is answering {name}.")
        try:
            reply = gholam_message(answer(_colleague_request(name, text, latest.get("history"))))
            window.send_chat(name, reply)
        except Exception as exc:
            attempts += 1
            reason = str(exc)[:200] or type(exc).__name__
            log.warning(
                "gholam_private_reply_failed",
                error=type(exc).__name__,
                reason=reason,
                attempt=attempts,
            )
            if attempts >= MAX_REPLY_ATTEMPTS:
                pending.pop(name, None)
                seen.add(message_id)
                _save_private(state_path, state, seen, pending)
                return (
                    f"غلام could not answer {name} after {attempts} attempts ({reason}). "
                    "Please answer this message yourself."
                )
            pending[name] = {"id": message_id, "attempts": attempts}
            _save_private(state_path, state, seen, pending)
            return f"غلام could not answer {name} yet ({reason}). It will try again."
        seen.add(message_id)
        pending.pop(name, None)
        _save_private(state_path, state, seen, pending)
        log.info("gholam_private_reply")
        return f"غلام answered a private message from {name}."
    state["ignored_unread"] = sorted(name for name in ignored if name in unread_names)
    _save_private(state_path, state, seen, pending)
    return (
        "غلام is watching private chats. A new private message is answered automatically. "
        "Team channels are left alone."
    )


MAX_REPLY_ATTEMPTS = 3


def _pending(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = state.get("private_pending")
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): {"id": str(item.get("id") or ""), "attempts": int(item.get("attempts") or 0)}
        for name, item in raw.items()
        if isinstance(item, dict)
    }


def _save_private(
    state_path: Path,
    state: dict[str, Any],
    seen: set[str],
    pending: dict[str, dict[str, Any]],
) -> None:
    state["private_seen"] = list(seen)[-500:]
    state["private_pending"] = pending
    _write_state(state_path, state)


def _sign_in(
    http: httpx.Client,
    save_secret: Callable[[str], None],
    status: dict[str, object],
    lock: threading.Lock,
) -> None:
    attempts = (
        (SCOPES, "Enter this code on the Microsoft page and approve the request."),
        (CHAT_SCOPES, "Channel access needs an admin. This code is for private chats only."),
    )
    for scope, note in attempts:
        try:
            if _one_code(http, save_secret, status, lock, scope, note):
                return
        except IntegrationAuthError as exc:
            reason = str(exc).lower()
            if any(part in reason for part in ("consent", "65001", "access_denied")):
                log.info("teams_channel_consent_unavailable")
                continue
            with lock:
                status["user_code"] = ""
                status["detail"] = "Sign-in was declined. It will try again shortly."
            time.sleep(60)
            return
    with lock:
        status["user_code"] = ""
        status["detail"] = "Microsoft did not accept the sign-in. It will try again shortly."
    time.sleep(60)


def _one_code(
    http: httpx.Client,
    save_secret: Callable[[str], None],
    status: dict[str, object],
    lock: threading.Lock,
    scope: str,
    note: str,
) -> bool:
    login = begin_device_login(http, scope=scope)
    with lock:
        status["connected"] = False
        status["user_code"] = login.user_code
        status["verification_uri"] = login.verification_uri
        status["detail"] = note
    log.info("teams_code_ready", user_code=login.user_code)
    deadline = time.time() + login.expires_in
    while time.time() < deadline:
        time.sleep(max(login.interval, 5))
        tokens = poll_device_login(http, login, scope=scope)
        if tokens is None:
            continue
        save_secret(tokens_to_json(tokens))
        with lock:
            status["connected"] = True
            status["user_code"] = ""
            status["detail"] = "Signed in. Team questions and private chats are being watched."
        return True
    return False


def _answer_private(
    graph: TeamsGraph,
    answer: Callable[[str], str],
    state: dict[str, Any],
    state_path: Path,
    me: str,
    now: datetime,
    progress: Callable[[str], None] | None,
) -> bool:
    answered = {str(item) for item in state.get("private") or []}
    for chat in graph.chats():
        if str(chat.get("chatType") or "") != "oneOnOne":
            continue
        if _stale_chat(chat, now):
            continue
        chat_id = str(chat.get("id") or "")
        if not chat_id:
            continue
        target = private_unanswered(graph.chat_messages(chat_id), me, now)
        if target is None:
            continue
        message_id = str(target.get("id") or "")
        text = plain_text(target)
        if not message_id or message_id in answered or not text:
            continue
        if progress is not None:
            progress("Answering a private chat that has been waiting.")
        reply = _prefixed(answer(text))
        if reply == AGENT_PREFIX:
            continue
        graph.send_chat(chat_id, reply)
        answered.add(message_id)
        state["private"] = list(answered)[-500:]
        _write_state(state_path, state)
        log.info("teams_private_reply")
        return True
    return False


def _answer_channel(
    graph: TeamsGraph,
    answer: Callable[[str], str],
    state: dict[str, Any],
    state_path: Path,
    me: str,
    now: datetime,
    progress: Callable[[str], None] | None,
) -> tuple[bool, bool]:
    seeded = {str(item) for item in state.get("seeded") or []}
    seen = {str(item) for item in state.get("seen") or []}
    blocked = False
    changed = False
    for team in graph.joined_teams():
        team_id = str(team.get("id") or "")
        if not team_id:
            continue
        try:
            channels = graph.channels(team_id)
        except IntegrationAuthError:
            blocked = True
            continue
        for channel in channels:
            channel_id = str(channel.get("id") or "")
            if not channel_id:
                continue
            key = f"{team_id}:{channel_id}"
            try:
                messages = graph.channel_messages(team_id, channel_id)
            except IntegrationAuthError:
                blocked = True
                continue
            if key not in seeded:
                seen.update(str(item.get("id") or "") for item in messages if item.get("id"))
                seeded.add(key)
                changed = True
                continue
            questions = channel_questions(messages, me, seen, now)
            if not questions:
                continue
            message = questions[0]
            message_id = str(message.get("id") or "")
            text = plain_text(message)
            if not message_id or not text:
                continue
            if progress is not None:
                progress("Answering a question in a team channel.")
            reply = _prefixed(answer(text))
            if reply == AGENT_PREFIX:
                continue
            graph.reply_channel(team_id, channel_id, message_id, reply)
            seen.add(message_id)
            state["seen"] = list(seen)[-2000:]
            state["seeded"] = sorted(seeded)
            _write_state(state_path, state)
            log.info("teams_channel_reply")
            return True, blocked
    if changed:
        state["seen"] = list(seen)[-2000:]
        state["seeded"] = sorted(seeded)
        _write_state(state_path, state)
    return False, blocked


def _prefixed(reply: str) -> str:
    cleaned = reply.strip()
    if len(cleaned) > 3500:
        cleaned = cleaned[:3500].rstrip() + "…"
    if not cleaned:
        return AGENT_PREFIX
    if cleaned.startswith(AGENT_PREFIX):
        return cleaned
    return AGENT_PREFIX + cleaned


def _stale_chat(chat: dict[str, Any], now: datetime) -> bool:
    raw = str(chat.get("lastUpdatedDateTime") or "")
    if not raw:
        return False
    try:
        updated = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    return now - updated > timedelta(hours=24)


def _save_if_refreshed(
    save_secret: Callable[[str], None], before: TeamsTokens, after: TeamsTokens
) -> None:
    if before.access_token != after.access_token or before.refresh_token != after.refresh_token:
        save_secret(tokens_to_json(after))


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"private": [], "seen": [], "seeded": []}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"private": [], "seen": [], "seeded": []}
    if not isinstance(loaded, dict):
        return {"private": [], "seen": [], "seeded": []}
    return loaded


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(path)
