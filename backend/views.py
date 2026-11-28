"""Thread-safe, in-memory saved views with deny-by-default ownership checks.

A saved view captures the name, analytics filters and selected chart of a
dashboard configuration. The owner key comes from ``sessions.current_owner``:
the verified identity subject when ``AUTH_ENABLED=true``, otherwise the
provisional ``X-User-ID`` header (default ``"anonymous"``). A spoofed header is
therefore ignored for ownership decisions whenever verified identity is on.

Object-level decisions use ``authorization.enforce`` in ownership-only mode:
the stored owner, or a verified administrator, may read/mutate. No unverified
role header can elevate a caller. Permission gating remains opt-in (D2) and
this module never enables ``AUTH_ENABLED`` or ``AUTHORIZATION_ENFORCED``.

Reads are limited to the owner's own views plus shared views; every mutation
(rename/update, duplicate, share toggle, delete) requires ownership. Unknown or
unreadable views return ``404`` and mutations by another owner return ``403``
so existence is never inferred from a successful write.
"""

import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import abuse
import authorization as authz
import identity
from fastapi import APIRouter, Body, Header, HTTPException

from config import settings
from schemas import (
    DeleteViewResponse,
    ErrorResponse,
    SavedViewCreate,
    SavedViewListResponse,
    SavedViewResponse,
    SavedViewUpdate,
    ShareResponse,
)
from sessions import current_owner

router = APIRouter()

DEFAULT_OWNER = "anonymous"
MAX_NAME_LENGTH = 100
# Unverified callers are pinned to viewer for object decisions; X-User-Role is
# never trusted here. Verified roles are supplied by _caller_roles().
DEFAULT_ROLES: tuple[authz.Role | str, ...] = (authz.Role.VIEWER,)

_NOT_FOUND_DETAIL = "View not found"
_FORBIDDEN_DETAIL = "Only the owner can modify this view"

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
}


class ViewNotFoundError(Exception):
    """The view does not exist or is not visible to the caller."""


class ViewForbiddenError(Exception):
    """The view exists but the caller is not its owner."""


def _utcnow() -> datetime:
    """Return the current UTC time; kept separate so tests can control clocks."""
    return datetime.now(UTC)


def owner_from_header(user_id: str | None) -> str:
    """Normalize the provisional identity header, defaulting to ``anonymous``."""
    normalized = (user_id or "").strip()
    return normalized or DEFAULT_OWNER


@dataclass
class SavedView:
    """One named dashboard configuration and its ownership metadata."""

    id: str
    name: str
    owner: str
    filters: dict[str, object] = field(default_factory=dict)
    selected_chart: str | None = None
    shared: bool = False
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)

    def snapshot(self) -> dict[str, object]:
        """Return a serializable copy so callers cannot mutate stored state."""
        return {
            "id": self.id,
            "name": self.name,
            "owner": self.owner,
            "filters": deepcopy(self.filters),
            "selected_chart": self.selected_chart,
            "shared": self.shared,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ViewStore:
    """Bounded-by-caller collection of independent saved views."""

    def __init__(self) -> None:
        self._views: dict[str, SavedView] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _owns(view: SavedView, user: str, roles: tuple[authz.Role | str, ...]) -> bool:
        """Apply the approved owner-or-administrator rule to one stored view."""
        return any(
            authz.enforce(role, None, resource_owner=view.owner, caller_id=user) for role in roles
        )

    @classmethod
    def _visible(
        cls, view: SavedView, user: str, roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES
    ) -> bool:
        """True when the caller owns the view, it is shared, or they are an admin."""
        return view.shared or cls._owns(view, user, roles)

    def _require_visible(
        self,
        view_id: str,
        user: str,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> SavedView:
        """Return a view the caller may read; hide unknown/private views as 404."""
        view = self._views.get((view_id or "").strip())
        if view is None or not self._visible(view, user, roles):
            raise ViewNotFoundError
        return view

    def _require_owner(
        self,
        view_id: str,
        user: str,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> SavedView:
        """Return a view the caller owns; deny other owners with 403."""
        view = self._views.get((view_id or "").strip())
        if view is None:
            raise ViewNotFoundError
        if not self._owns(view, user, roles):
            raise ViewForbiddenError
        return view

    def create(
        self,
        name: str,
        owner: str | None,
        filters: dict[str, object] | None = None,
        selected_chart: str | None = None,
    ) -> dict[str, object]:
        """Create a private view owned by ``owner`` and return its snapshot."""
        now = _utcnow()
        with self._lock:
            view = SavedView(
                id=uuid4().hex,
                name=name.strip()[:MAX_NAME_LENGTH],
                owner=owner_from_header(owner),
                filters=deepcopy(filters or {}),
                selected_chart=selected_chart,
                created_at=now,
                updated_at=now,
            )
            self._views[view.id] = view
            return view.snapshot()

    def list_for(
        self,
        user: str | None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> list[dict[str, object]]:
        """Return snapshots of the caller's own views plus all shared views."""
        owner = owner_from_header(user)
        with self._lock:
            visible = [view for view in self._views.values() if self._visible(view, owner, roles)]
            visible.sort(key=lambda view: (view.updated_at, view.id), reverse=True)
            return [view.snapshot() for view in visible]

    def get(
        self,
        view_id: str,
        user: str | None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> dict[str, object]:
        """Return one own-or-shared view, or raise ``ViewNotFoundError``."""
        with self._lock:
            return self._require_visible(view_id, owner_from_header(user), roles).snapshot()

    def update(
        self,
        view_id: str,
        user: str | None,
        name: str | None = None,
        filters: dict[str, object] | None = None,
        selected_chart: str | None = None,
        fields_set: set[str] | None = None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> dict[str, object]:
        """Apply requested fields; an explicit null clears where allowed.

        When ``fields_set`` is supplied by the request model, a field is applied
        only when it was present in the body, even when its value is null:
        ``filters`` becomes an empty dict and ``selected_chart`` becomes None.
        Callers that omit ``fields_set`` keep the "non-None means set" behaviour.
        """
        with self._lock:
            view = self._require_owner(view_id, owner_from_header(user), roles)
            if fields_set is None:
                fields_set = {
                    field
                    for field, value in (
                        ("name", name),
                        ("filters", filters),
                        ("selected_chart", selected_chart),
                    )
                    if value is not None
                }
            if "name" in fields_set:
                # Names are never nullable; SavedViewUpdate rejects null first.
                if name is None:
                    raise ValueError("name cannot be null")
                view.name = name.strip()[:MAX_NAME_LENGTH]
            if "filters" in fields_set:
                view.filters = deepcopy(filters or {})
            if "selected_chart" in fields_set:
                view.selected_chart = (
                    selected_chart.strip() or None if isinstance(selected_chart, str) else None
                )
            view.updated_at = _utcnow()
            return view.snapshot()

    def duplicate(
        self,
        view_id: str,
        user: str | None,
        name: str | None = None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> dict[str, object]:
        """Copy an own-or-shared view under a new id owned by the caller."""
        with self._lock:
            source = self._require_visible(view_id, owner_from_header(user), roles)
            requested = (name or "").strip()
            copy_name = (requested or f"Copy of {source.name}")[:MAX_NAME_LENGTH]
            now = _utcnow()
            duplicate = SavedView(
                id=uuid4().hex,
                name=copy_name,
                owner=owner_from_header(user),
                filters=deepcopy(source.filters),
                selected_chart=source.selected_chart,
                # A copy is private until its new owner explicitly shares it.
                shared=False,
                created_at=now,
                updated_at=now,
            )
            self._views[duplicate.id] = duplicate
            return duplicate.snapshot()

    def delete(
        self,
        view_id: str,
        user: str | None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> bool:
        """Delete an owned view; other owners cannot remove it."""
        with self._lock:
            view = self._require_owner(view_id, owner_from_header(user), roles)
            del self._views[view.id]
            return True

    def set_shared(
        self,
        view_id: str,
        user: str | None,
        shared: bool,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> dict[str, object]:
        """Toggle sharing on an owned view."""
        with self._lock:
            view = self._require_owner(view_id, owner_from_header(user), roles)
            view.shared = bool(shared)
            view.updated_at = _utcnow()
            return view.snapshot()

    def clear(self) -> None:
        """Drop every view (used when resetting in-process state in tests)."""
        with self._lock:
            self._views.clear()


view_store = ViewStore()


@contextmanager
def _view_errors():
    """Translate store ownership failures into safe, unified HTTP errors."""
    try:
        yield
    except ViewNotFoundError:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL) from None
    except ViewForbiddenError:
        raise HTTPException(status_code=403, detail=_FORBIDDEN_DETAIL) from None


async def _caller_roles(authorization: str | None) -> tuple[authz.Role | str, ...]:
    """Return roles for object decisions; unverified headers never elevate.

    With auth off every caller is pinned to viewer, so ``X-User-Role`` cannot
    grant an administrator override over another user's view. With auth on the
    roles come only from the verified identity context.
    """
    if not settings.auth_enabled:
        return DEFAULT_ROLES
    context = await identity.current_identity(authorization)
    roles = tuple(role for role in getattr(context, "roles", ()) if isinstance(role, str))
    return roles or DEFAULT_ROLES


@router.post(
    "/views",
    response_model=SavedViewResponse,
    responses=_ERROR_RESPONSES,
)
async def create_view(
    request: SavedViewCreate,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Save a new private view for the resolved caller."""
    owner = await current_owner(user_id, authorization)
    with _view_errors():
        snapshot = view_store.create(
            request.name,
            owner,
            request.filters.model_dump(),
            request.selected_chart,
        )
    abuse.audit_action("create", target_id=cast(str, snapshot["id"]), caller=owner)
    return snapshot


@router.get(
    "/views",
    response_model=SavedViewListResponse,
    responses=_ERROR_RESPONSES,
)
async def list_views(
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """List the caller's views plus every view shared with them."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _view_errors():
        return {"views": view_store.list_for(owner, roles)}


@router.get(
    "/views/{view_id}",
    response_model=SavedViewResponse,
    responses=_ERROR_RESPONSES,
)
async def get_view(
    view_id: str,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Return one own-or-shared view; private views look like 404 to others."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _view_errors():
        return view_store.get(view_id, owner, roles)


@router.put(
    "/views/{view_id}",
    response_model=SavedViewResponse,
    responses=_ERROR_RESPONSES,
)
async def update_view(
    view_id: str,
    request: SavedViewUpdate,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Rename or reconfigure a view; ownership is required."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _view_errors():
        snapshot = view_store.update(
            view_id,
            owner,
            request.name,
            request.filters.model_dump() if request.filters is not None else None,
            request.selected_chart,
            fields_set=set(request.model_fields_set),
            roles=roles,
        )
    abuse.audit_action("update", target_id=cast(str, snapshot["id"]), caller=owner)
    return snapshot


@router.post(
    "/views/{view_id}/duplicate",
    response_model=SavedViewResponse,
    responses=_ERROR_RESPONSES,
)
async def duplicate_view(
    view_id: str,
    name: str | None = Body(default=None, max_length=MAX_NAME_LENGTH, embed=True),
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Copy an own-or-shared view; the copy is new, private and caller-owned."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _view_errors():
        snapshot = view_store.duplicate(view_id, owner, name, roles)
    # A duplicate creates a new view; "create" is the allowlisted audit action.
    abuse.audit_action("create", target_id=cast(str, snapshot["id"]), caller=owner)
    return snapshot


@router.patch(
    "/views/{view_id}/share",
    response_model=ShareResponse,
    responses=_ERROR_RESPONSES,
)
async def set_view_shared(
    view_id: str,
    shared: bool = Body(..., embed=True),
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Change an owned view's sharing flag."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _view_errors():
        snapshot = view_store.set_shared(view_id, owner, shared, roles)
    abuse.audit_action("share", target_id=cast(str, snapshot["id"]), caller=owner)
    return {"id": snapshot["id"], "shared": snapshot["shared"]}


@router.delete(
    "/views/{view_id}",
    response_model=DeleteViewResponse,
    responses=_ERROR_RESPONSES,
)
async def delete_view(
    view_id: str,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Delete a view; ownership is required."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _view_errors():
        deleted = view_store.delete(view_id, owner, roles)
    abuse.audit_action("delete", target_id=view_id, caller=owner)
    return {"deleted": deleted}
