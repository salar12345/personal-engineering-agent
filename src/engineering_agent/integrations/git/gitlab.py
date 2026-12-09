"""GitLab API v4 adapter. Self-hosted and gitlab.com share this client."""

from __future__ import annotations

from urllib.parse import quote

import httpx

from engineering_agent.core.errors import PermissionDenied
from engineering_agent.domain.git import (
    Branch,
    ChangedFile,
    ChangeRequest,
    Commit,
    PipelineCheck,
    Repository,
    ReviewComment,
)
from engineering_agent.integrations.git.content import decode_file, refuse_secret_path
from engineering_agent.integrations.http import send


class GitLabClient:
    """Token header is PRIVATE-TOKEN. Tested against GitLab API v4."""

    def __init__(
        self,
        *,
        token: str,
        allowlist: frozenset[str],
        base_url: str,
        auth: str = "private-token",
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._allowlist = allowlist
        self._timeout = timeout
        root = base_url.rstrip("/")
        if not root.endswith("/api/v4"):
            root = f"{root}/api/v4"
        headers = {"Accept": "application/json"}
        if auth == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif auth == "cookie":
            headers["Cookie"] = token
        else:
            headers["PRIVATE-TOKEN"] = token
        if client is None:
            self._client = httpx.Client(
                base_url=root, headers=headers, timeout=httpx.Timeout(timeout)
            )
        else:
            client.headers.update(headers)
            self._client = client

    def _allowed(self, external_id: str) -> None:
        if external_id not in self._allowlist:
            raise PermissionDenied("repository is not on the workspace allowlist")

    @staticmethod
    def _project(external_id: str) -> str:
        return quote(external_id, safe="")

    def list_repositories(self) -> list[Repository]:
        return [
            Repository(id=f"gitlab:{external_id}", name=external_id)
            for external_id in sorted(self._allowlist)
        ]

    def list_files(self, external_id: str, path: str = "", ref: str = "") -> list[str]:
        self._allowed(external_id)
        params = {"per_page": "100"}
        if path:
            params["path"] = path
        if ref:
            params["ref"] = ref
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/repository/tree",
            params=params,
            timeout=self._timeout,
        ).json()
        return [str(item.get("path") or "") for item in payload[:100] if isinstance(item, dict)]

    def read_file(self, external_id: str, path: str, ref: str = "") -> str:
        self._allowed(external_id)
        refuse_secret_path(path)
        params = {"ref": ref} if ref else None
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/repository/files/{quote(path, safe='')}",
            params=params,
            timeout=self._timeout,
        ).json()
        return decode_file(str(payload.get("content") or ""), str(payload.get("encoding") or ""))

    def get_repository(self, external_id: str) -> Repository:
        self._allowed(external_id)
        payload = send(
            self._client, "GET", f"/projects/{self._project(external_id)}", timeout=self._timeout
        ).json()
        return Repository(
            id=f"gitlab:{external_id}",
            name=str(payload.get("path_with_namespace") or external_id),
            default_branch=str(payload.get("default_branch") or "main"),
        )

    def list_branches(self, external_id: str) -> list[Branch]:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/repository/branches",
            timeout=self._timeout,
        ).json()
        return [
            Branch(name=str(item["name"]), commit_sha=str(item["commit"]["id"])) for item in payload
        ]

    def get_commit(self, external_id: str, sha: str) -> Commit:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/repository/commits/{sha}",
            timeout=self._timeout,
        ).json()
        return Commit(
            sha=str(payload.get("id") or sha),
            message=str(payload.get("message") or ""),
            author=str(payload.get("author_name") or ""),
        )

    def compare(self, external_id: str, base: str, head: str) -> list[str]:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/repository/compare",
            params={"from": base, "to": head},
            timeout=self._timeout,
        ).json()
        return [
            str(item.get("new_path") or item.get("old_path")) for item in payload.get("diffs") or []
        ]

    def get_change_request(self, external_id: str, number: str) -> ChangeRequest:
        self._allowed(external_id)
        project = self._project(external_id)
        payload = send(
            self._client,
            "GET",
            f"/projects/{project}/merge_requests/{number}",
            timeout=self._timeout,
        ).json()
        changes = send(
            self._client,
            "GET",
            f"/projects/{project}/merge_requests/{number}/changes",
            timeout=self._timeout,
        ).json()
        files = [
            ChangedFile(
                path=str(item.get("new_path") or item.get("old_path")),
                status="modified",
                patch=item.get("diff"),
            )
            for item in changes.get("changes") or []
        ]
        return ChangeRequest(
            id=f"gitlab:{external_id}!{number}",
            number=str(number),
            title=str(payload.get("title") or ""),
            body=str(payload.get("description") or ""),
            source_branch=str(payload.get("source_branch") or ""),
            target_branch=str(payload.get("target_branch") or ""),
            head_sha=str(payload.get("sha") or ""),
            state=str(payload.get("state") or "opened"),
            files=files,
        )

    def list_comments(self, external_id: str, number: str) -> list[ReviewComment]:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/merge_requests/{number}/notes",
            timeout=self._timeout,
        ).json()
        return [
            ReviewComment(
                id=str(item.get("id")),
                body=str(item.get("body") or ""),
                author=str((item.get("author") or {}).get("username") or ""),
            )
            for item in payload
        ]

    def list_checks(self, external_id: str, number: str) -> list[PipelineCheck]:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/projects/{self._project(external_id)}/merge_requests/{number}/pipelines",
            timeout=self._timeout,
        ).json()
        return [
            PipelineCheck(
                name=str(item.get("id") or "pipeline"),
                status=str(item.get("status") or ""),
                conclusion=str(item.get("status") or ""),
            )
            for item in payload
        ]

    def publish_review_comment(self, external_id: str, number: str, body: str) -> ReviewComment:
        self._allowed(external_id)
        payload = send(
            self._client,
            "POST",
            f"/projects/{self._project(external_id)}/merge_requests/{number}/notes",
            json={"body": body},
            timeout=self._timeout,
            allow_post=True,
        ).json()
        return ReviewComment(id=str(payload.get("id") or ""), body=body)

    def create_change_request(
        self,
        external_id: str,
        *,
        title: str,
        body: str,
        source_branch: str,
        target_branch: str,
    ) -> ChangeRequest:
        self._allowed(external_id)
        payload = send(
            self._client,
            "POST",
            f"/projects/{self._project(external_id)}/merge_requests",
            json={
                "title": title,
                "description": body,
                "source_branch": source_branch,
                "target_branch": target_branch,
            },
            timeout=self._timeout,
            allow_post=True,
        ).json()
        number = str(payload.get("iid") or "")
        return ChangeRequest(
            id=f"gitlab:{external_id}!{number}",
            number=number,
            title=title,
            body=body,
            source_branch=source_branch,
            target_branch=target_branch,
            state="opened",
        )
