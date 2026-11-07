"""
Request-scoped access control for retrieval.

The API layer sets the departments the current user may read (via a
ContextVar) before running the pipeline.  Every retriever filters its results
through :func:`filter_visible`, so RBAC is enforced at the data layer rather
than only on the document-listing endpoint.

Fail-closed: if nothing has been set, only "general" documents are visible.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Iterable, TypeVar

ALL_DEPARTMENTS = "all"
GENERAL_DEPARTMENT = "general"

_allowed: ContextVar[frozenset[str] | None] = ContextVar("allowed_departments", default=None)

T = TypeVar("T")


def set_allowed_departments(departments: Iterable[str]) -> Token:
    return _allowed.set(frozenset(d.strip().lower() for d in departments if d))


def reset_allowed_departments(token: Token) -> None:
    _allowed.reset(token)


def get_allowed_departments() -> frozenset[str]:
    value = _allowed.get()
    return value if value is not None else frozenset({GENERAL_DEPARTMENT})


def is_unrestricted() -> bool:
    return ALL_DEPARTMENTS in get_allowed_departments()


def can_view(department: str | None) -> bool:
    allowed = get_allowed_departments()
    if ALL_DEPARTMENTS in allowed:
        return True
    # Chunks without a department (legacy data) are only visible to "all".
    return bool(department) and department.lower() in allowed


def filter_visible(items: Iterable[T], dept_getter) -> list[T]:
    """Keep only items whose department (via ``dept_getter``) the user may see."""
    if is_unrestricted():
        return list(items)
    return [item for item in items if can_view(dept_getter(item))]
