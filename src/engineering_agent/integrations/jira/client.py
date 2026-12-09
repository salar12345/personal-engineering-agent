"""Jira Server and Data Center adapter. Requests are read-only and project-scoped.

This server disables HTTP Basic and accepts POST /rest/auth/1/session. The password
is used only for that login and is not logged. Tested against jira.mielse.com.
"""

from __future__ import annotations

import re

import httpx

from engineering_agent.core.errors import PolicyError
from engineering_agent.core.redaction import cap_text, redact_text
from engineering_agent.domain.jira import JiraIssue
from engineering_agent.integrations.http import send

_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
_MAX_DESCRIPTION = 2000


class JiraClient:
    def __init__(
        self,
        *,
        username: str,
        password: str,
        base_url: str,
        project_key: str,
        board_id: int,
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._project = project_key.upper()
        self._board_id = board_id
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(
            base_url=self._base_url,
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(timeout),
        )
        self._login(username, password)

    def _login(self, username: str, password: str) -> None:
        payload = send(
            self._client,
            "POST",
            "/rest/auth/1/session",
            json={"username": username, "password": password},
            timeout=self._timeout,
            allow_post=True,
        ).json()
        session = payload.get("session")
        if not isinstance(session, dict) or not session.get("name") or not session.get("value"):
            raise PolicyError("jira did not return a session")
        self._client.cookies.set(str(session["name"]), str(session["value"]))

    def get_issue(self, key: str) -> JiraIssue:
        issue_key = self._require_key(key)
        payload = send(
            self._client,
            "GET",
            f"/rest/api/2/issue/{issue_key}",
            params={
                "fields": "summary,status,assignee,issuetype,priority,updated,description,comment"
            },
            timeout=self._timeout,
        ).json()
        return self._issue(payload)

    def board_issues(self, limit: int = 20) -> list[JiraIssue]:
        bounded = _limit(limit)
        payload = send(
            self._client,
            "GET",
            f"/rest/agile/1.0/board/{self._board_id}/issue",
            params={
                "maxResults": str(bounded),
                "fields": "summary,status,assignee,issuetype,priority,updated",
                "jql": f"project = {self._project} ORDER BY updated DESC",
            },
            timeout=self._timeout,
        ).json()
        return [self._issue(item) for item in payload.get("issues") or []]

    def search(self, text: str, limit: int = 20) -> list[JiraIssue]:
        bounded = _limit(limit)
        query = " ".join(text.split())[:200]
        if not query:
            raise PolicyError("search text is empty")
        jql = f'project = {self._project} AND text ~ "{_jql_quote(query)}" ORDER BY updated DESC'
        payload = send(
            self._client,
            "GET",
            "/rest/api/2/search",
            params={
                "jql": jql,
                "maxResults": str(bounded),
                "fields": "summary,status,assignee,issuetype,priority,updated",
            },
            timeout=self._timeout,
        ).json()
        return [self._issue(item) for item in payload.get("issues") or []]

    def _require_key(self, key: str) -> str:
        issue_key = key.strip().upper()
        if not _KEY.match(issue_key) or not issue_key.startswith(f"{self._project}-"):
            raise PolicyError(f"issue is outside project {self._project}")
        return issue_key

    def _issue(self, payload: dict[str, object]) -> JiraIssue:
        key = str(payload.get("key") or "")
        self._require_key(key)
        fields = payload.get("fields")
        data = fields if isinstance(fields, dict) else {}
        description = redact_text(cap_text(str(data.get("description") or ""), _MAX_DESCRIPTION))
        return JiraIssue(
            key=key,
            summary=str(data.get("summary") or ""),
            status=_name(data.get("status")),
            issue_type=_name(data.get("issuetype")),
            assignee=_person(data.get("assignee")),
            priority=_name(data.get("priority")),
            updated=str(data.get("updated") or ""),
            description=description,
            url=f"{self._base_url}/browse/{key}",
            comments=_comments(data.get("comment")),
        )


def _limit(limit: int) -> int:
    if limit < 1:
        return 1
    return min(limit, 20)


def _jql_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _name(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "")
    return ""


def _person(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("displayName") or value.get("name") or "unassigned")
    return "unassigned"


def _comments(value: object) -> list[str]:
    if not isinstance(value, dict):
        return []
    comments = value.get("comments")
    if not isinstance(comments, list):
        return []
    rendered: list[str] = []
    for item in comments[-5:]:
        if not isinstance(item, dict):
            continue
        author = _person(item.get("author"))
        body = redact_text(cap_text(str(item.get("body") or ""), 500))
        rendered.append(f"{author}: {body}")
    return rendered
