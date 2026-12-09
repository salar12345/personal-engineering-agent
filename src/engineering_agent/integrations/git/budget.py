"""Rank changed files and stop when the review token budget is spent."""

from __future__ import annotations

from engineering_agent.domain.git import ChangedFile


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "/test" in f"/{path}" or name.startswith("test_") or name.endswith("_test.py")


def select_patches(
    files: list[ChangedFile], budget_tokens: int
) -> tuple[list[ChangedFile], list[str]]:
    ranked = sorted(
        files, key=lambda item: (_is_test(item.path), estimate_tokens(item.patch or ""))
    )
    selected: list[ChangedFile] = []
    skipped: list[str] = []
    used = 0
    for item in ranked:
        patch = item.patch or ""
        cost = estimate_tokens(patch)
        if used + cost <= budget_tokens:
            selected.append(item.model_copy(update={"reviewed": True, "truncated": False}))
            used += cost
            continue
        remaining = budget_tokens - used
        if remaining > 200 and not selected:
            keep = remaining * 4
            truncated = item.model_copy(
                update={"patch": patch[:keep], "reviewed": True, "truncated": True}
            )
            selected.append(truncated)
            used = budget_tokens
            continue
        skipped.append(item.path)
    return selected, skipped
