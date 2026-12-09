"""Git hosting port. GitHub and GitLab adapters return these records."""

from __future__ import annotations

from typing import Protocol

from engineering_agent.domain.git import (
    Branch,
    ChangeRequest,
    Commit,
    PipelineCheck,
    Repository,
    ReviewComment,
)


class GitHosting(Protocol):
    def list_repositories(self) -> list[Repository]:
        """Repositories on the local allowlist. This does not fetch each repository."""

    def get_repository(self, external_id: str) -> Repository: ...

    def list_files(self, external_id: str, path: str = "", ref: str = "") -> list[str]: ...

    def read_file(self, external_id: str, path: str, ref: str = "") -> str: ...

    def list_branches(self, external_id: str) -> list[Branch]: ...

    def get_commit(self, external_id: str, sha: str) -> Commit: ...

    def compare(self, external_id: str, base: str, head: str) -> list[str]:
        """Return changed paths between two refs."""

    def get_change_request(self, external_id: str, number: str) -> ChangeRequest: ...

    def list_comments(self, external_id: str, number: str) -> list[ReviewComment]: ...

    def list_checks(self, external_id: str, number: str) -> list[PipelineCheck]: ...

    def publish_review_comment(self, external_id: str, number: str, body: str) -> ReviewComment: ...

    def create_change_request(
        self,
        external_id: str,
        *,
        title: str,
        body: str,
        source_branch: str,
        target_branch: str,
    ) -> ChangeRequest: ...
