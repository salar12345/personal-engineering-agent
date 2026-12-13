"""Send a Teams chat through the signed-in Chrome window. No admin app is required."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from hashlib import sha1
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from engineering_agent.core.errors import IntegrationError

DEBUG_PORT = 9333
SECTION_NAMES = {
    "copilot",
    "quick views",
    "mentions",
    "followed threads",
    "discover",
    "drafts",
    "favorites",
    "chats",
    "channels",
    "teams",
    "meeting chats",
    "communities",
    "unread",
    "more filters",
    "new message",
    "see more",
    "see all channels",
    "see all your teams",
    "join communities",
}


# Teams renames these from time to time; the first one that exists is clicked.
SEND_BUTTON_IDS = ("newMessageCommands-send", "sendMessageCommands-send")
_CLICK_SEND = (
    """
    (() => {
      const ids = __SEND_IDS__;
      let button = ids.map(id => document.querySelector(`[data-tid='${id}']`)).find(Boolean);
      if (!button) {
        const editor = document.querySelector("[aria-label='Type a message']");
        let box = editor;
        for (let i = 0; i < 10 && box && !button; i++) {
          box = box.parentElement;
          button = box && box.querySelector("button[aria-label='Send'], button[title='Send']");
        }
      }
      if (!button) return "missing";
      if (button.disabled || button.getAttribute("aria-disabled") === "true") return "disabled";
      button.click();
      return "sent";
    })()
    """.replace("__SEND_IDS__", json.dumps(list(SEND_BUTTON_IDS)))
)


_FOCUS_EDITOR = """
(() => {
  const editor = document.querySelector("[aria-label='Type a message']");
  if (!editor) return false;
  editor.focus();
  return true;
})()
"""
_CHAT_TITLE = "(document.querySelector(\"[data-tid='chat-title']\") || {}).innerText || ''"
_CLICK_CHAT = """
(() => {
  const wanted = __NAME__;
  const item = [...document.querySelectorAll("[role='treeitem']")].find(el => {
    const first = (el.innerText || "").split("\\n").map(line => line.trim()).filter(Boolean)[0] || "";
    return el.getAttribute("data-item-type") === "chat" && first.toLowerCase() === wanted;
  });
  if (!item) return "missing";
  item.click();
  return "clicked";
})()
"""


_LAST_MESSAGE = """
(() => {
  const nodes = document.querySelectorAll("[data-tid='chat-pane-message']");
  const node = nodes[nodes.length - 1];
  if (!node) return null;
  const content = node.querySelector("[id^='content-']") || node;
  return {mine: String(node.className || "").includes("ChatMyMessage"), text: content.innerText || ""};
})()
"""


def reply_posted(shown: str, body: str) -> bool:
    """Teams re-wraps whitespace and renders markdown, so compare the start of the plain text."""

    def plain(text: str) -> str:
        return "".join(ch for ch in text if not ch.isspace() and ch not in "*_`#>~[]()")

    wanted = plain(body)[:60]
    return bool(wanted) and plain(shown).startswith(wanted)


def chat_title_matches(title: object, name: str) -> bool:
    first = str(title or "").strip().split("\n")[0].strip()
    return bool(first) and first.casefold() == name.strip().casefold()


def _one_copy(draft: str) -> bool:
    """The box holds the reply exactly once (no leftover draft in front of it)."""
    return draft.count(GHOLAM_INTRO) == 1 and _OLD_INTRO not in draft.replace(GHOLAM_INTRO, "")


GHOLAM_INTRO = "من غلام سالار هستم"
_OLD_INTRO = "من غلام هستم"
_OWN_INTROS = (GHOLAM_INTRO, _OLD_INTRO)


def gholam_message(answer: str) -> str:
    cleaned = answer.replace(_OLD_INTRO, "").strip()
    if cleaned.startswith(GHOLAM_INTRO):
        cleaned = cleaned[len(GHOLAM_INTRO) :].lstrip("\n").strip()
    if not cleaned:
        return GHOLAM_INTRO
    return GHOLAM_INTRO + "\n" + cleaned


def should_answer_private(
    *,
    first_run: bool,
    unread: bool,
    ignored: bool,
    mine: bool,
    message_id: str,
    seen: set[str],
    text: str,
) -> bool:
    if first_run or not unread or ignored or mine or not message_id or message_id in seen:
        return False
    cleaned = text.strip()
    return not any(cleaned.startswith(intro) for intro in _OWN_INTROS)


def chat_names(rows: list[str]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for row in rows:
        name = row.strip()
        if not name or "\n" in name or name.casefold() in SECTION_NAMES or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        names.append(name)
    return names


class ChromeTeams:
    """The chats already visible in the local Teams window."""

    def __init__(self, profile_dir: Path) -> None:
        self._profile = profile_dir

    def me(self) -> str:
        return "browser"

    def chats_with_members(self) -> list[dict[str, Any]]:
        self._ensure_window()
        rows = self._eval(
            """
            JSON.stringify([...document.querySelectorAll("[role='treeitem']")]
              .map(el => el.innerText || ""))
            """
        )
        loaded = json.loads(rows) if isinstance(rows, str) else []
        chats: list[dict[str, Any]] = []
        for name in chat_names([str(item) for item in loaded]):
            chats.append(
                {
                    "id": name,
                    "chatType": "oneOnOne",
                    "members": [
                        {"userId": "browser", "displayName": "me"},
                        {"userId": name, "displayName": name, "email": ""},
                    ],
                }
            )
        return chats

    def private_chats(self) -> list[dict[str, Any]]:
        self._ensure_window()
        raw = self._eval(
            """
            JSON.stringify([...document.querySelectorAll("[role='treeitem']")]
              .filter(el => el.getAttribute("data-item-type") === "chat")
              .map(el => {
                const name = (el.innerText || "").trim().split("\\n")[0];
                const labels = (el.getAttribute("aria-labelledby") || "").split(" ")
                  .map(id => (document.getElementById(id) || {}).innerText || "").join(" ");
                const nameNode = (el.getAttribute("aria-labelledby") || "").split(" ")
                  .map(id => document.getElementById(id))
                  .find(node => node && (node.innerText || "").trim() === name);
                const weight = nameNode ? Number(getComputedStyle(nameNode).fontWeight) : 400;
                const flagged = labels.includes("Unread message");
                return {name, group: labels.includes("Group chat"), unread: flagged || weight >= 600};
              }))
            """
        )
        loaded = json.loads(raw) if isinstance(raw, str) else []
        chats: list[dict[str, Any]] = []
        for item in loaded:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name == "New message" or item.get("group"):
                continue
            chats.append({"name": name, "unread": bool(item.get("unread"))})
        return chats

    def latest_message(self, name: str) -> dict[str, Any]:
        self._ensure_window()
        if not self._open_chat(name):
            return {"id": "", "mine": True, "text": "", "history": []}
        raw = self._eval(
            """
            (async () => {
              const nodes = [...document.querySelectorAll("[data-tid='chat-pane-message']")].slice(-6);
              if (!nodes.length) return JSON.stringify({id: "", mine: true, text: "", history: []});
              const packed = nodes.map(node => {
                const content = node.querySelector("[id^='content-']") || node;
                return {
                  id: node.getAttribute("data-mid") || "",
                  mine: String(node.className || "").includes("ChatMyMessage"),
                  text: (content.innerText || "").trim().slice(0, 500)
                };
              });
              const last = packed[packed.length - 1];
              return JSON.stringify({id: last.id, mine: last.mine, text: last.text, history: packed});
            })()
            """,
            await_promise=True,
        )
        loaded = json.loads(raw) if isinstance(raw, str) else {}
        if not isinstance(loaded, dict):
            return {"id": "", "mine": True, "text": "", "history": []}
        history = loaded.get("history")
        return {
            "id": str(loaded.get("id") or ""),
            "mine": bool(loaded.get("mine")),
            "text": str(loaded.get("text") or ""),
            "history": history if isinstance(history, list) else [],
        }

    def send_chat(self, chat_id: str, text: str) -> None:
        self._ensure_window()
        if not self._open_chat(chat_id):
            raise IntegrationError(f"No open Teams chat is named {chat_id}.")
        if not self._eval(_FOCUS_EDITOR):
            raise IntegrationError(f"The Teams chat {chat_id} has no message box.")
        body = gholam_message(text)
        existing = self._draft_text().strip()
        if existing and not any(intro in existing for intro in _OWN_INTROS):
            raise IntegrationError(
                "You have an unsent draft in this chat; غلام left it alone and did not reply."
            )
        # Start from an empty box so a draft left by an earlier attempt is never sent with it.
        self._replace_draft(body)
        if not _one_copy(self._draft_text()):
            self._replace_draft(body.replace("\n", " "))
        if not _one_copy(self._draft_text()):
            raise IntegrationError("Teams did not accept the message text.")
        clicked = self._eval(_CLICK_SEND)
        if clicked != "sent":
            self._press_enter()
        if not self._wait_for_empty_draft():
            raise IntegrationError(
                f"Teams kept the reply as a draft (send button: {clicked}); it was not sent."
            )
        if not self._wait_for_posted(body):
            raise IntegrationError(
                "Teams emptied the message box but the reply never appeared in the chat."
            )

    def _wait_for_posted(self, body: str, seconds: float = 8.0) -> bool:
        """An empty box is not proof: confirm the reply is now the newest message of the chat."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            last = self._eval(_LAST_MESSAGE)
            if not isinstance(last, dict) or not last.get("mine"):
                time.sleep(0.5)
                continue
            if reply_posted(str(last.get("text") or ""), body):
                return True
            time.sleep(0.5)
        return False

    def _draft_text(self) -> str:
        return str(
            self._eval(
                """
                (document.querySelector("[aria-label='Type a message']") || {}).innerText || ""
                """
            )
            or ""
        )

    def _wait_for_empty_draft(self, seconds: float = 4.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if GHOLAM_INTRO not in self._draft_text():
                return True
            time.sleep(0.4)
        return False

    def _press_enter(self) -> None:
        for event_type in ("keyDown", "keyUp"):
            params: dict[str, Any] = {
                "type": event_type,
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            }
            if event_type == "keyDown":
                params["text"] = "\r"
            self._cdp("Input.dispatchKeyEvent", params)

    def _insert_message(self, body: str) -> None:
        self._cdp("Input.insertText", {"text": body})

    def _replace_draft(self, body: str) -> None:
        self._eval(_FOCUS_EDITOR)
        self._key("a", "KeyA", 65, modifiers=2)
        self._key("Backspace", "Backspace", 8)
        # Typing into a box that still holds text would glue the reply to it.
        if self._draft_text().strip():
            raise IntegrationError("Teams did not clear the message box, so nothing was typed.")
        self._cdp("Input.insertText", {"text": body})

    def _key(self, key: str, code: str, keycode: int, *, modifiers: int = 0) -> None:
        for event_type in ("keyDown", "keyUp"):
            self._cdp(
                "Input.dispatchKeyEvent",
                {
                    "type": event_type,
                    "key": key,
                    "code": code,
                    "windowsVirtualKeyCode": keycode,
                    "nativeVirtualKeyCode": keycode,
                    "modifiers": modifiers,
                },
            )

    def _open_chat(self, name: str, seconds: float = 6.0) -> bool:
        """Open the chat and confirm Teams switched to it; never act on another chat."""
        self._make_visible()
        clicked = self._eval(_CLICK_CHAT.replace("__NAME__", json.dumps(name.casefold())))
        if clicked != "clicked":
            return False
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if chat_title_matches(self._eval(_CHAT_TITLE), name):
                time.sleep(0.5)  # let the messages of the new chat render
                return True
            time.sleep(0.3)
        raise IntegrationError(
            f"Teams did not switch to the chat with {name}, so غلام did not read or reply."
        )

    def _make_visible(self) -> None:
        # A hidden page (window covered or minimised) ignores clicks and key presses.
        if self._eval("document.visibilityState") == "visible":
            return
        self._cdp("Page.bringToFront", {})
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self._eval("document.visibilityState") == "visible":
                return
            time.sleep(0.2)

    def _ensure_window(self) -> None:
        if _teams_tab() is not None:
            return
        self._profile.mkdir(parents=True, exist_ok=True)
        if not (self._profile / "Default" / "Cookies").exists():
            _copy_signed_in_profile(self._profile)
        subprocess.Popen(
            [
                "google-chrome",
                f"--user-data-dir={self._profile}",
                f"--remote-debugging-port={DEBUG_PORT}",
                "--remote-allow-origins=*",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                # Keep the page live when another window covers it, so replies still go out.
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling",
                "https://teams.cloud.microsoft/",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            tab = _teams_tab()
            if tab is not None and "sign in" not in str(tab.get("title") or "").lower():
                return
            time.sleep(1)
        raise IntegrationError("Teams is not signed in inside the local Chrome window.")

    def _eval(self, expression: str, *, await_promise: bool = False) -> Any:
        tab = _teams_tab()
        if tab is None:
            raise IntegrationError("The Teams window is not open.")
        message = self._cdp(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
            },
            websocket_url=str(tab["webSocketDebuggerUrl"]),
        )
        if message.get("exceptionDetails"):
            raise IntegrationError("Teams could not run that action.")
        value = message.get("result", {})
        if isinstance(value, dict):
            return value.get("value")
        return None

    def _cdp(
        self,
        method: str,
        params: dict[str, Any],
        *,
        websocket_url: str | None = None,
    ) -> dict[str, Any]:
        tab = _teams_tab()
        url = websocket_url or (str(tab["webSocketDebuggerUrl"]) if tab else "")
        if not url:
            raise IntegrationError("The Teams window is not open.")
        return _websocket_call(url, method, params)


def _teams_tab() -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{DEBUG_PORT}/json/list", timeout=2) as response:
            tabs = json.loads(response.read().decode())
    except (OSError, json.JSONDecodeError):
        return None
    for tab in tabs:
        if tab.get("type") == "page" and "teams.cloud.microsoft" in str(tab.get("url") or ""):
            title = str(tab.get("title") or "").lower()
            if "sign in" in title:
                continue
            return tab if isinstance(tab, dict) else None
    return None


def _copy_signed_in_profile(profile: Path) -> None:
    source = Path.home() / ".config" / "google-chrome"
    default = source / "Default"
    if not (default / "Cookies").exists():
        raise IntegrationError("Chrome has no Teams login on this computer.")
    profile.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / "Local State", profile / "Local State")
    destination = profile / "Default"
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copy2(default / "Preferences", destination / "Preferences")
    _backup_cookies(default / "Cookies", destination / "Cookies")
    storage = default / "Local Storage" / "leveldb"
    if storage.exists():
        shutil.copytree(storage, destination / "Local Storage" / "leveldb", dirs_exist_ok=True)
    indexed = default / "IndexedDB"
    for name in (
        "https_teams.cloud.microsoft_0.indexeddb.leveldb",
        "https_teams.cloud.microsoft_0.indexeddb.blob",
    ):
        folder = indexed / name
        if folder.exists():
            shutil.copytree(folder, destination / "IndexedDB" / name, dirs_exist_ok=True)


def _backup_cookies(source: Path, destination: Path) -> None:
    import sqlite3

    snapshot = destination.parent / "cookie-snapshot"
    if snapshot.exists():
        shutil.rmtree(snapshot)
    snapshot.mkdir()
    for name in ("Cookies", "Cookies-wal", "Cookies-journal"):
        path = source.parent / name
        if path.exists():
            shutil.copy2(path, snapshot / name)
    src = sqlite3.connect(snapshot / "Cookies")
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
        shutil.rmtree(snapshot, ignore_errors=True)


def _websocket_call(url: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    sock = _open_socket(url)
    try:
        _send_text(sock, json.dumps({"id": 1, "method": method, "params": params}))
        while True:
            message = json.loads(_recv_text(sock))
            if isinstance(message, dict) and message.get("id") == 1:
                result = message.get("result", {})
                return result if isinstance(result, dict) else {}
    finally:
        sock.close()


def _open_socket(url: str) -> socket.socket:
    parsed = urlparse(url)
    port = parsed.port or 80
    sock = socket.create_connection((parsed.hostname or "127.0.0.1", port), timeout=20)
    key = base64.b64encode(os.urandom(16)).decode()
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    host = f"{parsed.hostname}:{port}"
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(request.encode())
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buffer += chunk
    if b" 101 " not in buffer.split(b"\r\n", 1)[0]:
        sock.close()
        raise IntegrationError("Could not connect to the Teams window.")
    accept_key = base64.b64encode(sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
    if accept_key not in buffer:
        sock.close()
        raise IntegrationError("Could not connect to the Teams window.")
    return sock


def _send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode()
    mask = os.urandom(4)
    header = bytearray([0x81])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(length.to_bytes(2, "big"))
    else:
        header.append(0x80 | 127)
        header.extend(length.to_bytes(8, "big"))
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _recv_text(sock: socket.socket) -> str:
    parts: list[bytes] = []
    while True:
        header = _read_exact(sock, 2)
        opcode = header[0] & 0x0F
        length = header[1] & 0x7F
        if length == 126:
            length = int.from_bytes(_read_exact(sock, 2), "big")
        elif length == 127:
            length = int.from_bytes(_read_exact(sock, 8), "big")
        payload = _read_exact(sock, length)
        if opcode == 8:
            raise IntegrationError("The Teams window closed the connection.")
        if opcode == 1:
            parts.append(payload)
        if header[0] & 0x80:
            break
    return b"".join(parts).decode()


def _read_exact(sock: socket.socket, count: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < count:
        piece = sock.recv(count - len(chunks))
        if not piece:
            raise IntegrationError("The Teams window closed the connection.")
        chunks.extend(piece)
    return bytes(chunks)
