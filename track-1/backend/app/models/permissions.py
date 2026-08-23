"""Role + project-membership types shared by the permission service and its routes.

Role ranking is NOT re-implemented here: `app.core.ROLE_RANK` stays the single source of
truth (viewer 1 < editor/deployer 2 < admin/owner 3) and everything below re-exports or
derives from it.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.core import ROLE_LABELS, ROLE_RANK, rank

# ---------------------------------------------------------------- role constants

ROLE_VIEWER = "viewer"
ROLE_DEPLOYER = "deployer"
ROLE_EDITOR = "editor"      # synonym of deployer (same rank in app.core)
ROLE_ADMIN = "admin"
ROLE_OWNER = "owner"        # implicit: the project owner always resolves to admin

# Roles a member may actually be assigned (owner is implied by `projects.owner_id`).
ASSIGNABLE_ROLES = (ROLE_VIEWER, ROLE_EDITOR, ROLE_DEPLOYER, ROLE_ADMIN)

# Canonical spelling used when we display or store a normalised role.
ROLE_ALIASES = {"editor": ROLE_DEPLOYER, "deploy": ROLE_DEPLOYER, "read": ROLE_VIEWER,
                "read-only": ROLE_VIEWER, "owner": ROLE_ADMIN, "administrator": ROLE_ADMIN}

__all__ = [
    "ROLE_VIEWER", "ROLE_DEPLOYER", "ROLE_EDITOR", "ROLE_ADMIN", "ROLE_OWNER",
    "ASSIGNABLE_ROLES", "ROLE_ALIASES", "ROLE_RANK", "ROLE_LABELS", "rank",
    "normalize_role", "ProjectMember", "ProjectMemberIn", "ProjectMemberRoleIn",
    "PermissionCheck", "PermissionMatrixEntry",
]


def normalize_role(role: str | None) -> str:
    """Lower-case a role and collapse synonyms ("editor" -> "deployer")."""
    key = (role or "").strip().lower()
    return ROLE_ALIASES.get(key, key)


# ---------------------------------------------------------------- pydantic models

class ProjectMember(BaseModel):
    """A row of `project_members`, enriched with the owner-implied membership."""

    user_id: str = ""
    project_id: str = ""
    email: str = ""
    name: str = ""
    role: str = ROLE_VIEWER
    is_owner: bool = False
    invited_by: str = ""
    created_at: int = 0
    updated_at: int = 0


class ProjectMemberIn(BaseModel):
    """Invite/assign body — email so a teammate can be added before they sign up."""

    email: str = Field(min_length=3)
    role: str = ROLE_VIEWER


class ProjectMemberRoleIn(BaseModel):
    """Role-change body."""

    role: str = Field(min_length=1)


class PermissionCheck(BaseModel):
    """Answer returned by `services.permissions.check_permission`."""

    allowed: bool = False
    action: str = ""
    project_id: str = ""
    user_id: str = ""
    role: str | None = None
    min_role: str = ROLE_VIEWER
    reason: str = ""


class PermissionMatrixEntry(BaseModel):
    """One row of the action -> minimum-role matrix used for UI tooltips."""

    action: str
    label: str = ""
    description: str = ""
    min_role: str = ROLE_VIEWER
    min_rank: int = 1
    allowed_roles: list[str] = Field(default_factory=list)
