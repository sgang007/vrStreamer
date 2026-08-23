"""Shared primitives every CloudLaunch feature module builds on.

Consolidated on purpose: audit logging, notifications, RBAC and deployment-event logging
are used by nearly every feature, so they live here once instead of being re-modelled per
router (see advisor note 4 — overlapping audit/env schemas).

Collections owned here
    projects            {id, owner_id, name, repo_url, branch, region, runtime, created_at}
    project_members     {id, project_id, user_id, role, created_at}
    audit_logs          {id, user_id, actor_email, action, resource_type, resource_id,
                         project_id, ip_address, changes, timestamp, category}
    notifications       {id, user_id, type, severity, title, message, meta, read, created_at}
    deployment_events   {id, deployment_id, project_id, user_id, event_type, details,
                         status, timestamp}

Roles are ranked: viewer(1) < deployer/editor(2) < admin(3). `editor` and `deployer` are
synonyms — the product tree uses both names for the same capability level.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request

from app import db
from app.auth import require_user

# ---------------------------------------------------------------- time helpers

def now() -> int:
    return int(time.time())


def iso(ts: int | float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(),
                                  tz=timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- RBAC

ROLE_RANK = {"viewer": 1, "editor": 2, "deployer": 2, "admin": 3, "owner": 3}
ROLE_LABELS = {
    "viewer": "Read-only access to code, environments and deployment history.",
    "deployer": "Can edit configuration and trigger deployments.",
    "editor": "Can edit configuration and trigger deployments.",
    "admin": "Full control including members, billing and destructive actions.",
}


def rank(role: str | None) -> int:
    return ROLE_RANK.get((role or "").lower(), 0)


def is_platform_admin(user: dict | None) -> bool:
    if not user:
        return False
    return bool(user.get("is_admin")) or bool(user.get("is_demo"))


def role_for(user_id: str, project_id: str) -> str | None:
    """Effective role of `user_id` on `project_id` (owner always resolves to admin)."""
    project = db.find_one("projects", {"id": project_id})
    if project and project.get("owner_id") == user_id:
        return "admin"
    member = db.find_one("project_members", {"project_id": project_id, "user_id": user_id})
    return member.get("role") if member else None


def assert_role(user: dict, project_id: str, minimum: str) -> str:
    """Raise 404/403 unless `user` holds at least `minimum` on `project_id`."""
    if not db.find_one("projects", {"id": project_id}):
        raise HTTPException(404, "project not found")
    role = role_for(user["id"], project_id)
    if role is None and is_platform_admin(user):
        role = "admin"
    if rank(role) < rank(minimum):
        raise HTTPException(
            403,
            f"your role ({role or 'none'}) cannot perform this action — {minimum} required",
        )
    return role


def require_role(minimum: str):
    """Dependency factory for routes with a `{project_id}` path parameter."""

    def dependency(project_id: str, user: dict = Depends(require_user)) -> dict:
        assert_role(user, project_id, minimum)
        return user

    return dependency


def visible_projects(user: dict) -> list[dict]:
    """Projects the user owns or collaborates on (platform admins see everything)."""
    if is_platform_admin(user):
        return db.find("projects", sort=("created_at", -1))
    owned = db.find("projects", {"owner_id": user["id"]}, sort=("created_at", -1))
    member_ids = {m["project_id"] for m in db.find("project_members", {"user_id": user["id"]},
                                                   limit=1000)}
    extra = [p for p in db.find("projects", sort=("created_at", -1))
             if p["id"] in member_ids and p["owner_id"] != user["id"]]
    return owned + extra


def default_project(user: dict) -> dict | None:
    projects = visible_projects(user)
    return projects[0] if projects else None


# ---------------------------------------------------------------- audit trail

AUDIT_CATEGORIES = ("authentication", "deployment", "permission", "environment",
                    "code_share", "integration", "billing", "admin", "system")


def audit(action: str, *, user: dict | None = None, resource_type: str = "",
          resource_id: str = "", project_id: str = "", changes: dict | None = None,
          category: str = "system", request: Request | None = None,
          ip_address: str = "") -> dict:
    """Append one immutable audit row. Never raises — logging must not break a request."""
    try:
        if request is not None and not ip_address:
            ip_address = getattr(request.client, "host", "") or ""
        return db.insert("audit_logs", {
            "user_id": (user or {}).get("id", ""),
            "actor_email": (user or {}).get("email", "system"),
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "project_id": project_id,
            "category": category if category in AUDIT_CATEGORIES else "system",
            "ip_address": ip_address or "127.0.0.1",
            "changes": changes or {},
            "timestamp": now(),
            "created_at": iso(),
        })
    except Exception:  # pragma: no cover - defensive
        return {}


# ---------------------------------------------------------------- notifications

SEVERITIES = ("info", "success", "warning", "error")


def notify(user_id: str, *, type: str, title: str, message: str = "",
           severity: str = "info", meta: dict | None = None) -> dict:
    return db.insert("notifications", {
        "user_id": user_id,
        "type": type,
        "severity": severity if severity in SEVERITIES else "info",
        "title": title,
        "message": message,
        "meta": meta or {},
        "read": False,
        "created_at": now(),
    })


# ---------------------------------------------------------------- deployment events

def log_event(deployment_id: str, event_type: str, *, project_id: str = "",
              user_id: str = "", details: str = "", status: str = "",
              ts: int | None = None) -> dict:
    return db.insert("deployment_events", {
        "deployment_id": deployment_id,
        "project_id": project_id,
        "user_id": user_id,
        "event_type": event_type,
        "details": details,
        "status": status,
        "timestamp": ts if ts is not None else now(),
    })


# ---------------------------------------------------------------- misc helpers

def paginate(items: list, page: int = 1, page_size: int = 25) -> dict:
    page = max(1, int(page or 1))
    page_size = max(1, min(200, int(page_size or 25)))
    total = len(items)
    start = (page - 1) * page_size
    return {
        "items": items[start:start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


# ---------------------------------------------------------------- demo workspace
# Stable ids so every feature module can seed rows against the same demo projects
# without ordering dependencies between seeders.

DEMO_PROJECTS = ("proj-aurora", "proj-inkwell", "proj-relay")
DEMO_EMAIL = "demo@example.com"
TEAMMATE_EMAILS = ("maya@cloudlaunch.dev", "rui@cloudlaunch.dev", "sam@cloudlaunch.dev")


def demo_user() -> dict | None:
    return db.find_one("users", {"email": DEMO_EMAIL})


def demo_user_id() -> str:
    user = demo_user()
    return user["id"] if user else ""


def get_or_404(collection: str, doc_id: str, label: str = "record") -> dict:
    doc = db.find_one(collection, {"id": doc_id})
    if not doc:
        raise HTTPException(404, f"{label} not found")
    return doc
