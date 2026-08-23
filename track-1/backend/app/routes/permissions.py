"""Permission API — the `/permissions` surface over `app.services.permissions`.

`app.routes.access` already exposes the same membership operations under
`/api/projects/{id}/members`; these aliases are what the permissions screens call, and both
surfaces now delegate to one service so they can never drift apart.

Mutations are admin-only (enforced by `services.permissions.require_permission
("manage_members")`) and every one of them writes a `category="permission"` audit row.

Endpoints
    GET    /api/projects/{project_id}/permissions
    POST   /api/projects/{project_id}/permissions
    PUT    /api/projects/{project_id}/permissions/{user_id}
    DELETE /api/projects/{project_id}/permissions/{user_id}
    GET    /api/permissions/matrix
    GET    /api/permissions/check
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app import core, db
from app.auth import require_user
from app.models.permissions import (
    ASSIGNABLE_ROLES,
    ProjectMemberIn,
    ProjectMemberRoleIn,
)
from app.services import permissions as service

router = APIRouter(tags=["permissions"])


# ================================================================ project permissions

@router.get("/api/projects/{project_id}/permissions")
def list_permissions(project_id: str, user: dict = Depends(service.require_permission("view"))):
    """Everyone with access to the project plus what the caller may do."""
    project = core.get_or_404("projects", project_id, "project")
    members = service.list_members(project_id)
    role = service.effective_role(user, project_id)
    return {
        "project_id": project_id,
        "project_name": project.get("name", ""),
        "owner_id": project.get("owner_id", ""),
        "your_role": role,
        "your_permissions": {action: core.rank(role) >= core.rank(spec["min_role"])
                             for action, spec in service.ACTIONS.items()},
        "members": members,
        "member_count": len(members),
        "assignable_roles": list(ASSIGNABLE_ROLES),
        "matrix": service.matrix(),
    }


@router.post("/api/projects/{project_id}/permissions")
def grant_permission(project_id: str, body: ProjectMemberIn, request: Request,
                     user: dict = Depends(service.require_permission("manage_members"))):
    """Grant a teammate a role on this project (invites unknown emails)."""
    return service.assign_role(user, project_id, body.email, body.role, request=request)


@router.put("/api/projects/{project_id}/permissions/{user_id}")
def change_permission(project_id: str, user_id: str, body: ProjectMemberRoleIn,
                      request: Request,
                      user: dict = Depends(service.require_permission("manage_members"))):
    """Change an existing member's role."""
    return service.update_role(user, project_id, user_id, body.role, request=request)


@router.delete("/api/projects/{project_id}/permissions/{user_id}")
def revoke_permission(project_id: str, user_id: str, request: Request,
                      user: dict = Depends(service.require_permission("manage_members"))):
    """Revoke a member's access to this project."""
    return service.remove_member(user, project_id, user_id, request=request)


# ================================================================ matrix + checks

@router.get("/api/permissions/matrix")
def permission_matrix(user: dict = Depends(require_user)):
    """The action -> minimum-role matrix the UI renders as tooltips."""
    return {
        "actions": service.matrix(),
        "roles": service.role_matrix(),
        "role_ranks": {role: core.rank(role) for role in ASSIGNABLE_ROLES},
        "role_descriptions": core.ROLE_LABELS,
        "assignable_roles": list(ASSIGNABLE_ROLES),
    }


@router.get("/api/permissions/check")
def permission_check(project_id: str = Query(default=""), action: str = Query(default="view"),
                     user: dict = Depends(require_user)):
    """Ask whether the caller may perform `action` on `project_id` (never raises 403)."""
    if not project_id:
        raise HTTPException(422, "project_id is required")
    return service.check_permission(user, project_id, action)


# ================================================================ seed data

def seed() -> None:
    """Idempotent boot seeding.

    The shared workspace seeder in `app.seed` already grants Maya/Rui/Sam their roles, so
    this only backfills the denormalised email/name on membership rows written before
    those columns existed and guarantees every demo project keeps an admin.
    """
    users = {u["id"]: u for u in db.find("users", limit=10_000)}
    for project_id in core.DEMO_PROJECTS:
        project = db.find_one("projects", {"id": project_id})
        if not project:
            continue
        for row in db.find("project_members", {"project_id": project_id}, limit=1000):
            member = users.get(row.get("user_id", ""), {})
            changes = {}
            if not row.get("email") and member.get("email"):
                changes["email"] = member["email"]
            if not row.get("name") and member.get("name"):
                changes["name"] = member["name"]
            if row.get("role") not in ASSIGNABLE_ROLES:
                changes["role"] = "viewer"
            if changes:
                db.update("project_members", {"id": row["id"]}, changes)
