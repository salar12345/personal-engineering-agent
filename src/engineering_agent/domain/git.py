"""Normalized git records. Provider ids stay prefixed so they cannot be mixed."""

from __future__ import annotations

from pydantic import BaseModel, Field


class Repository(BaseModel):
    id: str
    name: str
    default_branch: str = "main"


class Branch(BaseModel):
    name: str
    commit_sha: str


class Commit(BaseModel):
    sha: str
    message: str
    author: str = ""


class ChangedFile(BaseModel):
    path: str
    status: str = "modified"
    patch: str | None = None
    reviewed: bool = True
    truncated: bool = False


class ChangeRequest(BaseModel):
    id: str
    number: str
    title: str
    body: str = ""
    source_branch: str
    target_branch: str
    head_sha: str = ""
    state: str = "open"
    files: list[ChangedFile] = Field(default_factory=list)


class ReviewComment(BaseModel):
    id: str
    body: str
    author: str = ""


class PipelineCheck(BaseModel):
    name: str
    status: str
    conclusion: str = ""
