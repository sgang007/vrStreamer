"""Project permission service — membership CRUD plus the action -> role matrix.

`app.core` owns role *ranking*; this module owns what a rank is allowed to *do*. The
matrix below is the single place that answers "can this user deploy?" so the API, the UI
tooltips and the audit trail can never disagree.

Storage is the existing `project_members` collection (declared in app.core) — the routes in
`app.routes.access` and `app.routes.permissions` are two surfaces over this one service.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from app import core, db
from app.auth import _hash_password, require_user
from app.models.permissions import (
    ASSIGNABLE_ROLES,
    ROLE_ADMIN,
    ROLE_DEPLOYER,
    ROLE_VIEWER,
    normalize_role,
)

# ---------------------------------------------------------------- action matrix

ACTIONS: dict[str, dict] = {
    "view": {
        "min_role": ROLE_VIEWER,
        "label": "View project",
        "description": "Read projects, environments, deployment history and build logs.",
    },
    "edit": {
        "min_role": ROLE_DEPLOYER,
        "label": "Edit configuration",
        "description": "Change environment variables, runtimes and build settings.",
    },
    "deploy": {
        "min_role": ROLE_DEPLOYER,
        "label": "Deploy & roll back",
        "description": "Trigger deployments, retry them and roll back to a stable release.",
    },
    "manage_members": {
        "min_role": ROLE_ADMIN,
        "label": "Manage team",
        "description": "Invite teammates, change their roles and remove them.",
    },
    "delete_project": {
        "min_role": ROLE_ADMIN,
        "label": "Delete project",
        "description": "Permanently delete the project and everything attached to it.",
    },
}

ACTION_KEYS = tuple(ACTIONS)


def matrix() -> list[dict]:
    """The action -> minimum-role matrix, ready for UI tooltips."""
    rows = []
    for action, spec in ACTIONS.items():
        minimum = spec["min_role"]
        rows.append({
            "action": action,
            "label": spec["label"],
            "description": spec["description"],
            "min_role": minimum,
            "min_rank": core.rank(minimum),
            "allowed_roles": [r for r in ASSIGNABLE_ROLES
                              if core.rank(r) >= core.rank(minimum)],
        })
    return sorted(rows, key=lambda r: (r["min_rank"], r["action"]))


def role_matrix() -> list[dict]:
    """The transpose: one row per role listing everything it may do."""
    rows = []
    for role in (ROLE_VIEWER, ROLE_DEPLOYER, ROLE_ADMIN):
        rows.append({
            "role": role,
            "rank": core.rank(role),
            "description": core.ROLE_LABELS.get(role, ""),
            "actions": [a for a, spec in ACTIONS.items()
                        if core.rank(role) >= core.rank(spec["min_role"])],
        })
    return rows


# ---------------------------------------------------------------- checks

def min_role_for(action: str) -> str:
    spec = ACTIONS.get((action or "").strip().lower())
    if not spec:
        raise HTTPException(422, f"unknown action '{action}' — choose one of "
                                 f"{', '.join(ACTION_KEYS)}")
    return spec["min_role"]


def effective_role(user: dict, project_id: str) -> str | None:
    """The caller's role on a project (owner -> admin, platform admin -> admin)."""
    role = core.role_for(user.get("id", ""), project_id)
    if role is None and core.is_platform_admin(user):
        return ROLE_ADMIN
    return role


def check_permission(user: dict, project_id: str, action: str) -> dict:
    """Answer "may `user` do `action` on `project_id`?" without raising."""
    minimum = min_role_for(action)
    project = db.find_one("projects", {"id": project_id})
    if not project:
        return {"allowed": False, "action": action, "project_id": project_id,
                "user_id": user.get("id", ""), "role": None, "min_role": minimum,
                "reason": "project not found"}
    role = effective_role(user, project_id)
    allowed = core.rank(role) >= core.rank(minimum)
    return {
        "allowed": allowed,
        "action": action,
        "project_id": project_id,
        "user_id": user.get("id", ""),
        "role": role,
        "min_role": minimum,
        "reason": "" if allowed else
                  f"your role ({role or 'none'}) cannot {ACTIONS[action]['label'].lower()} "
                  f"on this project — {minimum} required",
    }


def assert_permission(user: dict, project_id: str, action: str) -> str:
    """check_permission, but 404 on an unknown project and 403 when refused."""
    verdict = check_permission(user, project_id, action)
    if verdict["reason"] == "project not found":
        raise HTTPException(404, "project not found")
    if not verdict["allowed"]:
        raise HTTPException(403, verdict["reason"])
    return verdict["role"] or ROLE_VIEWER


def require_permission(action: str):
    """Dependency factory for routes with a `{project_id}` path parameter.

        @router.post("/api/projects/{project_id}/permissions")
        def add(..., user: dict = Depends(require_permission("manage_members"))): ...
    """
    minimum = min_role_for(action)  # fail fast at import time on a typo

    def dependency(project_id: str, user: dict = Depends(require_user)) -> dict:
        assert_permission(user, project_id, action)
        return user

    dependency.__name__ = f"require_{action}"
    dependency.min_role = minimum
    return dependency


# ---------------------------------------------------------------- membership CRUD

def _user_by_id(user_id: str) -> dict:
    return db.find_one("users", {"id": user_id}) or {}


def _project_or_404(project_id: str) -> dict:
    return core.get_or_404("projects", project_id, "project")


def _validate_role(role: str) -> str:
    value = (role or "").strip().lower()
    if value not in ASSIGNABLE_ROLES:
        raise HTTPException(422, f"unknown role '{role}' — choose one of "
                                 f"{', '.join(ASSIGNABLE_ROLES)}")
    return value


def list_members(project_id: str) -> list[dict]:
    """Every member of a project, owner first (the owner has no membership row)."""
    project = _project_or_404(project_id)
    owner = _user_by_id(project.get("owner_id", ""))
    rows = [{
        "user_id": project.get("owner_id", ""),
        "project_id": project_id,
        "email": owner.get("email", "owner@cloudlaunch.dev"),
        "name": owner.get("name") or "Project owner",
        "role": ROLE_ADMIN,
        "is_owner": True,
        "invited_by": "",
        "created_at": int(project.get("created_at") or 0),
        "updated_at": int(project.get("updated_at") or 0),
    }]
    memberships = db.find("project_members", {"project_id": project_id},
                          sort=("created_at", 1), limit=1000)
    for row in memberships:
        if row.get("user_id") == project.get("owner_id"):
            continue
        member = _user_by_id(row.get("user_id", ""))
        email = member.get("email") or row.get("email", "")
        rows.append({
            "user_id": row.get("user_id", ""),
            "project_id": project_id,
            "email": email,
            "name": member.get("name") or row.get("name") or email.split("@")[0],
            "role": row.get("role", ROLE_VIEWER),
            "is_owner": False,
            "invited_by": row.get("invited_by", ""),
            "created_at": int(row.get("created_at") or 0),
            "updated_at": int(row.get("updated_at") or 0),
        })
    return rows


def _admin_count(project_id: str) -> int:
    return sum(1 for m in list_members(project_id) if m["role"] == ROLE_ADMIN)


def assign_role(actor: dict, project_id: str, email: str, role: str, *,
                request: Request | None = None) -> dict:
    """Invite (or re-role) a teammate by email. Unknown emails get a placeholder user."""
    import secrets

    project = _project_or_404(project_id)
    role = _validate_role(role)
    email = (email or "").strip().lower()
    if "@" not in email:
        raise HTTPException(422, "enter a valid email address")

    invitee = db.find_one("users", {"email": email})
    created_placeholder = False
    if not invitee:
        invitee = db.insert("users", {
            "email": email,
            "name": email.split("@")[0].replace(".", " ").title(),
            "is_demo": False,
            "is_admin": False,
            "is_placeholder": True,
            "password_hash": _hash_password(secrets.token_urlsafe(16)),
            "created_at": core.now(),
        })
        created_placeholder = True

    if invitee["id"] == project.get("owner_id"):
        raise HTTPException(400, "the project owner already has admin access")

    existing = db.find_one("project_members", {"project_id": project_id,
                                               "user_id": invitee["id"]})
    if existing:
        db.update("project_members", {"id": existing["id"]},
                  {"role": role, "updated_at": core.now()})
        action = "permission.role_changed"
    else:
        db.insert("project_members", {
            "project_id": project_id,
            "user_id": invitee["id"],
            "email": email,
            "name": invitee.get("name", ""),
            "role": role,
            "invited_by": actor.get("id", ""),
            "created_at": core.now(),
        })
        action = "permission.granted"

    core.audit(action, user=actor, resource_type="project_member",
               resource_id=invitee["id"], project_id=project_id,
               changes={"email": email, "role": role,
                        "placeholder_created": created_placeholder},
               category="permission", request=request)
    core.notify(invitee["id"], type="permission", severity="info",
                title=f"Added to {project.get('name', 'a project')}",
                message=f"{actor.get('email', 'An admin')} gave you the {role} role.",
                meta={"project_id": project_id, "role": role})
    return {
        "user_id": invitee["id"],
        "project_id": project_id,
        "email": email,
        "name": invitee.get("name", ""),
        "role": role,
        "is_owner": False,
        "created_at": core.now(),
        "placeholder_created": created_placeholder,
    }


def update_role(actor: dict, project_id: str, user_id: str, role: str, *,
                request: Request | None = None) -> dict:
    """Change an existing member's role, keeping at least one admin on the project."""
    project = _project_or_404(project_id)
    role = _validate_role(role)
    if user_id == project.get("owner_id"):
        raise HTTPException(400, "the project owner is permanently an admin")

    membership = db.find_one("project_members", {"project_id": project_id,
                                                 "user_id": user_id})
    if not membership:
        raise HTTPException(404, "member not found on this project")
    if membership.get("role") == ROLE_ADMIN and role != ROLE_ADMIN \
            and _admin_count(project_id) <= 1:
        raise HTTPException(400, "a project must keep at least one admin")

    db.update("project_members", {"id": membership["id"]},
              {"role": role, "updated_at": core.now()})
    core.audit("permission.role_changed", user=actor, resource_type="project_member",
               resource_id=user_id, project_id=project_id,
               changes={"from": membership.get("role"), "to": role},
               category="permission", request=request)
    core.notify(user_id, type="permission", severity="info", title="Your role changed",
                message=f"You are now {role} on {project.get('name', 'a project')}.",
                meta={"project_id": project_id, "role": role})
    return {**membership, "role": role, "user_id": user_id, "project_id": project_id,
            "is_owner": False}


def remove_member(actor: dict, project_id: str, user_id: str, *,
                  request: Request | None = None) -> dict:
    """Revoke a member's access. The owner and the last admin cannot be removed."""
    project = _project_or_404(project_id)
    if user_id == project.get("owner_id"):
        raise HTTPException(400, "the project owner cannot be removed — transfer "
                                 "ownership first")
    membership = db.find_one("project_members", {"project_id": project_id,
                                                 "user_id": user_id})
    if not membership:
        raise HTTPException(404, "member not found on this project")
    if membership.get("role") == ROLE_ADMIN and _admin_count(project_id) <= 1:
        raise HTTPException(400, "a project must keep at least one admin")

    db.delete("project_members", {"id": membership["id"]})
    core.audit("permission.revoked", user=actor, resource_type="project_member",
               resource_id=user_id, project_id=project_id,
               changes={"role": membership.get("role")}, category="permission",
               request=request)
    core.notify(user_id, type="permission", severity="warning",
                title="Project access removed",
                message=f"You no longer have access to "
                        f"{project.get('name', 'a project')}.",
                meta={"project_id": project_id})
    return {"removed": user_id, "project_id": project_id,
            "role": membership.get("role", ROLE_VIEWER)}


__all__ = ["ACTIONS", "ACTION_KEYS", "matrix", "role_matrix", "min_role_for",
           "effective_role", "check_permission", "assert_permission", "require_permission",
           "list_members", "assign_role", "update_role", "remove_member", "normalize_role"]
