"""Sentry REST adapter. Projects outside the allowlist are not requested.

Tested against the Sentry API shape used by sentry.io and self-hosted Sentry 24.
There is no resolve, ignore, assign, or delete call.
"""

from __future__ import annotations

import re

import httpx

from engineering_agent.core.errors import IntegrationAuthError, PermissionDenied
from engineering_agent.domain.observability import ErrorEvent, ErrorIssue, ReleaseStat, StackFrame
from engineering_agent.integrations.http import send


class SentryClient:
    def __init__(
        self,
        *,
        token: str = "",
        username: str = "",
        password: str = "",
        organization: str,
        project_allowlist: frozenset[str],
        base_url: str = "https://sentry.io",
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._org = organization
        self._allowlist = project_allowlist
        self._timeout = timeout
        headers = {"Accept": "application/json"}
        if token and not (username and password):
            headers["Authorization"] = f"Bearer {token}"
        if client is None:
            self._client = httpx.Client(
                base_url=base_url.rstrip("/"),
                headers=headers,
                timeout=httpx.Timeout(timeout),
                follow_redirects=True,
            )
        else:
            client.headers.update(headers)
            self._client = client
        if username and password:
            self._login(username, password)

    def _login(self, username: str, password: str) -> None:
        page = self._client.get("/auth/login/sentry/", timeout=self._timeout)
        if page.status_code >= 400:
            raise IntegrationAuthError("HTTP 401")
        match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.text)
        if match is None:
            raise IntegrationAuthError("HTTP 401")
        root = str(self._client.base_url).rstrip("/")
        posted = self._client.post(
            "/auth/login/sentry/",
            data={
                "csrfmiddlewaretoken": match.group(1),
                "op": "login",
                "username": username,
                "password": password,
            },
            headers={"Referer": f"{root}/auth/login/sentry/"},
            timeout=self._timeout,
        )
        if posted.status_code >= 400:
            raise IntegrationAuthError("HTTP 401")
        who = send(self._client, "GET", "/api/0/", timeout=self._timeout).json()
        user = who.get("user") if isinstance(who, dict) else None
        if not isinstance(user, dict) or not user.get("email"):
            raise IntegrationAuthError("HTTP 401")

    def organizations(self) -> list[str]:
        payload = send(self._client, "GET", "/api/0/organizations/", timeout=self._timeout).json()
        return [str(item.get("slug")) for item in payload if item.get("slug")]

    def project_slugs(self) -> list[str]:
        payload = send(
            self._client,
            "GET",
            f"/api/0/organizations/{self._org}/projects/",
            timeout=self._timeout,
        ).json()
        return [str(item.get("slug")) for item in payload if item.get("slug")]

    def project_platforms(self) -> dict[str, str]:
        """Slug to Sentry platform (for example python-django) for allowlisted projects."""
        payload = send(
            self._client,
            "GET",
            f"/api/0/organizations/{self._org}/projects/",
            params={"all_projects": "1"},
            timeout=self._timeout,
        ).json()
        return {
            str(item.get("slug")): str(item.get("platform") or "")
            for item in payload
            if item.get("slug") and str(item.get("slug")) in self._allowlist
        }

    def _allowed(self, project: str) -> None:
        if project not in self._allowlist:
            raise PermissionDenied("sentry project is not on the workspace allowlist")

    def list_issues(self, project: str, query: str) -> list[ErrorIssue]:
        self._allowed(project)
        payload = send(
            self._client,
            "GET",
            f"/api/0/projects/{self._org}/{project}/issues/",
            params={"query": query},
            timeout=self._timeout,
        ).json()
        return [
            ErrorIssue(
                id=str(item.get("id")),
                title=str(item.get("title") or ""),
                culprit=str(item.get("culprit") or ""),
                count=int(item.get("count") or 0),
                first_seen=str(item.get("firstSeen") or ""),
                last_seen=str(item.get("lastSeen") or ""),
                project=project,
            )
            for item in payload
        ]

    def get_latest_event(self, issue_id: str) -> ErrorEvent:
        payload = send(
            self._client, "GET", f"/api/0/issues/{issue_id}/events/latest/", timeout=self._timeout
        ).json()
        project = str((payload.get("project") or {}).get("slug") or payload.get("projectID") or "")
        if project and project not in self._allowlist and not project.isdigit():
            raise PermissionDenied("sentry project is not on the workspace allowlist")
        frames: list[StackFrame] = []
        for entry in payload.get("entries") or []:
            if entry.get("type") != "exception":
                continue
            for value in (entry.get("data") or {}).get("values") or []:
                for frame in (value.get("stacktrace") or {}).get("frames") or []:
                    frames.append(
                        StackFrame(
                            filename=str(frame.get("filename") or ""),
                            function=str(frame.get("function") or ""),
                            line_number=frame.get("lineNo"),
                            context=str(frame.get("context_line") or "")[:500],
                        )
                    )
        return ErrorEvent(issue_id=issue_id, title=str(payload.get("title") or ""), frames=frames)

    def releases(self, project: str) -> list[ReleaseStat]:
        self._allowed(project)
        payload = send(
            self._client,
            "GET",
            f"/api/0/projects/{self._org}/{project}/releases/",
            timeout=self._timeout,
        ).json()
        stats: list[ReleaseStat] = []
        for item in payload:
            new_groups = item.get("newGroups")
            count = int(new_groups) if isinstance(new_groups, int) else 0
            stats.append(ReleaseStat(version=str(item.get("version") or ""), issue_count=count))
        return stats
