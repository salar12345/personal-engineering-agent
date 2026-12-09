"""Rules that do not need a database."""

from __future__ import annotations

from engineering_agent.core.errors import PermissionDenied, ProviderStorageForbidden
from engineering_agent.domain.enums import PERMISSION_RANK, Permission, WorkspaceKind
from engineering_agent.domain.llm import ModelRef


def permission_allows(ceiling: Permission, requested: Permission) -> bool:
    return PERMISSION_RANK[requested] <= PERMISSION_RANK[ceiling]


def require_permission(ceiling: Permission, requested: Permission) -> None:
    if not permission_allows(ceiling, requested):
        raise PermissionDenied(f"{requested.value} exceeds ceiling {ceiling.value}")


def ensure_model_storage_allowed(
    *, kind: WorkspaceKind, allow_storage: bool, model: ModelRef
) -> None:
    if (
        model.capabilities.requires_server_state
        and kind == WorkspaceKind.company
        and not allow_storage
    ):
        raise ProviderStorageForbidden(
            f"{model.provider}/{model.model_key} requires server-side conversation storage"
        )
    if (
        model.capabilities.requires_server_state
        and not model.allow_server_side_storage
        and not allow_storage
    ):
        raise ProviderStorageForbidden(
            f"{model.provider}/{model.model_key} requires server-side conversation storage"
        )
