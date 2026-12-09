"""GitHub REST adapter. The allowlist is checked before any HTTP call."""

from __future__ import annotations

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


class GitHubClient:
    def __init__(
        self,
        *,
        token: str,
        allowlist: frozenset[str],
        base_url: str = "https://api.github.com",
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._allowlist = allowlist
        self._timeout = timeout
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if client is None:
            self._client = httpx.Client(
                base_url=base_url.rstrip("/"),
                headers=headers,
                timeout=httpx.Timeout(timeout),
            )
        else:
            client.headers.update(headers)
            self._client = client

    def _allowed(self, external_id: str) -> None:
        if external_id not in self._allowlist:
            raise PermissionDenied("repository is not on the workspace allowlist")

    def list_repositories(self) -> list[Repository]:
        return [
            Repository(id=f"github:{external_id}", name=external_id)
            for external_id in sorted(self._allowlist)
        ]

    def list_files(self, external_id: str, path: str = "", ref: str = "") -> list[str]:
        self._allowed(external_id)
        location = f"/repos/{external_id}/contents"
        if path:
            location = f"{location}/{path}"
        params = {"ref": ref} if ref else None
        payload = send(
            self._client, "GET", location, params=params, timeout=self._timeout
        ).json()
        if isinstance(payload, dict):
            return [str(payload.get("path") or path)]
        return [str(item.get("path") or "") for item in payload[:100] if isinstance(item, dict)]

    def read_file(self, external_id: str, path: str, ref: str = "") -> str:
        self._allowed(external_id)
        refuse_secret_path(path)
        location = f"/repos/{external_id}/contents/{path}"
        params = {"ref": ref} if ref else None
        payload = send(
            self._client, "GET", location, params=params, timeout=self._timeout
        ).json()
        if not isinstance(payload, dict):
            raise PermissionDenied("path is a directory")
        return decode_file(str(payload.get("content") or ""), str(payload.get("encoding") or ""))

    def get_repository(self, external_id: str) -> Repository:
        self._allowed(external_id)
        payload = send(self._client, "GET", f"/repos/{external_id}", timeout=self._timeout).json()
        return Repository(
            id=f"github:{external_id}",
            name=str(payload.get("full_name") or external_id),
            default_branch=str(payload.get("default_branch") or "main"),
        )

    def list_branches(self, external_id: str) -> list[Branch]:
        self._allowed(external_id)
        payload = send(
            self._client, "GET", f"/repos/{external_id}/branches", timeout=self._timeout
        ).json()
        return [
            Branch(name=str(item["name"]), commit_sha=str(item["commit"]["sha"]))
            for item in payload
        ]

    def get_commit(self, external_id: str, sha: str) -> Commit:
        self._allowed(external_id)
        payload = send(
            self._client, "GET", f"/repos/{external_id}/commits/{sha}", timeout=self._timeout
        ).json()
        commit = payload.get("commit") or {}
        author = commit.get("author") or {}
        return Commit(
            sha=str(payload.get("sha") or sha),
            message=str(commit.get("message") or ""),
            author=str(author.get("name") or ""),
        )

    def compare(self, external_id: str, base: str, head: str) -> list[str]:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/repos/{external_id}/compare/{base}...{head}",
            timeout=self._timeout,
        ).json()
        return [str(item.get("filename")) for item in payload.get("files") or []]

    def get_change_request(self, external_id: str, number: str) -> ChangeRequest:
        self._allowed(external_id)
        payload = send(
            self._client, "GET", f"/repos/{external_id}/pulls/{number}", timeout=self._timeout
        ).json()
        files_payload = send(
            self._client, "GET", f"/repos/{external_id}/pulls/{number}/files", timeout=self._timeout
        ).json()
        files = [
            ChangedFile(
                path=str(item.get("filename")),
                status=str(item.get("status") or "modified"),
                patch=item.get("patch"),
            )
            for item in files_payload
        ]
        head = payload.get("head") or {}
        base = payload.get("base") or {}
        return ChangeRequest(
            id=f"github:{external_id}!{number}",
            number=str(number),
            title=str(payload.get("title") or ""),
            body=str(payload.get("body") or ""),
            source_branch=str(head.get("ref") or ""),
            target_branch=str(base.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            state=str(payload.get("state") or "open"),
            files=files,
        )

    def list_comments(self, external_id: str, number: str) -> list[ReviewComment]:
        self._allowed(external_id)
        payload = send(
            self._client,
            "GET",
            f"/repos/{external_id}/pulls/{number}/comments",
            timeout=self._timeout,
        ).json()
        return [
            ReviewComment(
                id=str(item.get("id")),
                body=str(item.get("body") or ""),
                author=str((item.get("user") or {}).get("login") or ""),
            )
            for item in payload
        ]

    def list_checks(self, external_id: str, number: str) -> list[PipelineCheck]:
        self._allowed(external_id)
        pull = send(
            self._client, "GET", f"/repos/{external_id}/pulls/{number}", timeout=self._timeout
        ).json()
        sha = str((pull.get("head") or {}).get("sha") or "")
        payload = send(
            self._client,
            "GET",
            f"/repos/{external_id}/commits/{sha}/check-runs",
            timeout=self._timeout,
        ).json()
        return [
            PipelineCheck(
                name=str(item.get("name") or ""),
                status=str(item.get("status") or ""),
                conclusion=str(item.get("conclusion") or ""),
            )
            for item in payload.get("check_runs") or []
        ]

    def publish_review_comment(self, external_id: str, number: str, body: str) -> ReviewComment:
        self._allowed(external_id)
        payload = send(
            self._client,
            "POST",
            f"/repos/{external_id}/pulls/{number}/reviews",
            json={"body": body, "event": "COMMENT"},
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
            f"/repos/{external_id}/pulls",
            json={"title": title, "body": body, "head": source_branch, "base": target_branch},
            timeout=self._timeout,
            allow_post=True,
        ).json()
        number = str(payload.get("number") or "")
        return ChangeRequest(
            id=f"github:{external_id}!{number}",
            number=number,
            title=title,
            body=body,
            source_branch=source_branch,
            target_branch=target_branch,
            state="open",
        )
