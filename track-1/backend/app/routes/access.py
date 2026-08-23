"""Access layer — projects, team permissions, authentication hub and IDE plugin sync.

This module owns the "who can touch what" half of CloudLaunch Studio plus the transparent
authentication hub (providers, SLA metrics, pricing, roadmap, API keys, auth event log)
that the product promises indie developers up front.

Collections owned here
    auth_providers      {id, name, type, status, enabled, description, logo, setup_steps,
                         pricing_note, sla_uptime_percent, sla_response_time_minutes,
                         docs_url, pricing_url}
    auth_events         {id, user_id, event_type, provider, ip_address, user_agent,
                         status, timestamp, created_at}
    sla_metrics         {id, provider_id, name, uptime_percentage,
                         incident_response_time_minutes, events_24h, failed_events_24h,
                         last_updated}
    pricing_tiers       {id, name, price_monthly, price_annual, deployment_limit,
                         seat_limit, build_minutes, support_level, auth_mau_included,
                         overage_fee, features, highlighted}
    sla_documents       {id, name, uptime_guarantee, support_response, credit_policy,
                         scope, updated_at}
    integration_roadmap {id, name, category, status, eta, description, logo, votes}
    oauth_states        {id, state, provider, redirect_uri, used, created_at, expires_at}
    api_keys            {id, user_id, name, scopes, prefix, last_four, key_hash,
                         created_at, last_used_at}
    ide_plugins         {id, name, type, version, status, config_schema, last_sync_at,
                         docs_url}
    ide_plugin_sync     {id, plugin_id, user_id, synced_at, permissions, provider}

`projects` / `project_members` are declared in app.core; this module is their CRUD surface.

Every OAuth adapter here is a MOCK: no outbound network call is ever made, states are
minted and validated locally so the flow is demonstrable end to end offline.
"""

from __future__ import annotations

import hashlib
import random
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import core, db
from app.auth import TOKEN_TTL_SECONDS, _hash_password, _issue_token, _public_user, require_user

router = APIRouter(tags=["access"])

# Roles that may be assigned to a member. `editor` and `deployer` are synonyms (see core).
ASSIGNABLE_ROLES = ("viewer", "editor", "deployer", "admin")

ROLE_CAPABILITIES = {
    "viewer": [
        "Browse projects and deployment history",
        "Read build logs and environment variable keys",
        "Comment on shared code snippets",
    ],
    "deployer": [
        "Everything a viewer can do",
        "Trigger and roll back deployments",
        "Edit environment variables and build settings",
        "Connect integrations to a project",
    ],
    "editor": [
        "Everything a viewer can do",
        "Trigger and roll back deployments",
        "Edit environment variables and build settings",
        "Connect integrations to a project",
    ],
    "admin": [
        "Everything a deployer can do",
        "Invite, remove and re-role teammates",
        "Manage billing, plans and API keys",
        "Rename, transfer and delete the project",
    ],
}

OAUTH_AUTHORIZE_BASE = "https://auth.cloudlaunch.dev/mock"
OAUTH_STATE_TTL_SECONDS = 10 * 60
API_KEY_PREFIX_LENGTH = 12


# ================================================================ pydantic bodies

class ProjectIn(BaseModel):
    name: str = Field(min_length=1)
    repo_url: str = ""
    provider: str = "github"
    branch: str = "main"
    region: str = "us-east-1"
    runtime: str = "node-20"
    description: str = ""


class ProjectUpdateIn(BaseModel):
    name: str | None = None
    repo_url: str | None = None
    provider: str | None = None
    branch: str | None = None
    region: str | None = None
    runtime: str | None = None
    description: str | None = None
    status: str | None = None


class MemberIn(BaseModel):
    email: str = Field(min_length=3)
    role: str = "viewer"


class MemberRoleIn(BaseModel):
    role: str


class ProviderToggleIn(BaseModel):
    enabled: bool


class OAuthAuthorizeIn(BaseModel):
    provider: str
    redirect_uri: str = "http://localhost:5173/auth/callback"


class OAuthCallbackIn(BaseModel):
    provider: str
    state: str
    code: str = ""


class SwitchProviderIn(BaseModel):
    provider: str


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1)
    scopes: list[str] = Field(default_factory=lambda: ["deploy:read"])


class PluginSyncIn(BaseModel):
    plugin_id: str


# ================================================================ shared helpers

def _effective_role(user: dict, project: dict) -> str:
    """Caller's role on a project — owners and platform admins always resolve to admin."""
    role = core.role_for(user["id"], project["id"])
    if role is None and core.is_platform_admin(user):
        role = "admin"
    return role or "none"


def _user_by_id(user_id: str) -> dict:
    return db.find_one("users", {"id": user_id}) or {}


def _members(project: dict) -> list[dict]:
    """Members of a project, owner first (always reported as admin)."""
    owner = _user_by_id(project.get("owner_id", ""))
    rows = [{
        "user_id": project.get("owner_id", ""),
        "email": owner.get("email", "owner@cloudlaunch.dev"),
        "name": owner.get("name") or "Project owner",
        "role": "admin",
        "is_owner": True,
        "created_at": project.get("created_at", core.now()),
    }]
    memberships = db.find("project_members", {"project_id": project["id"]},
                          sort=("created_at", 1), limit=500)
    for row in memberships:
        if row.get("user_id") == project.get("owner_id"):
            continue  # the owner is already listed first
        member = _user_by_id(row.get("user_id", ""))
        rows.append({
            "user_id": row.get("user_id", ""),
            "email": member.get("email") or row.get("email", ""),
            "name": member.get("name") or row.get("name") or (
                (member.get("email") or row.get("email", "")).split("@")[0]),
            "role": row.get("role", "viewer"),
            "is_owner": False,
            "created_at": row.get("created_at", core.now()),
        })
    return rows


def _admin_count(project: dict) -> int:
    return sum(1 for m in _members(project) if m["role"] == "admin")


def _validate_role(role: str) -> str:
    role = (role or "").strip().lower()
    if role not in ASSIGNABLE_ROLES:
        raise HTTPException(
            422, f"unknown role '{role}' — choose one of {', '.join(ASSIGNABLE_ROLES)}")
    return role


def _project_view(user: dict, project: dict) -> dict:
    """A project enriched with the caller's role and its member count."""
    return {**project, "role": _effective_role(user, project),
            "member_count": len(_members(project))}


def _client_ip(request: Request | None) -> str:
    if request is None:
        return "127.0.0.1"
    return getattr(request.client, "host", "") or "127.0.0.1"


# ================================================================ projects

@router.get("/api/projects")
def list_projects(user: dict = Depends(require_user)):
    """Projects visible to the caller, each with their effective role + member count."""
    return [_project_view(user, p) for p in core.visible_projects(user)]


@router.post("/api/projects")
def create_project(body: ProjectIn, request: Request, user: dict = Depends(require_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "project name must not be empty")
    project = db.insert("projects", {
        "name": name,
        "description": body.description.strip(),
        "repo_url": body.repo_url.strip(),
        "provider": (body.provider or "github").strip().lower(),
        "branch": (body.branch or "main").strip(),
        "region": (body.region or "us-east-1").strip(),
        "runtime": (body.runtime or "node-20").strip(),
        "owner_id": user["id"],
        "status": "active",
        "created_at": core.now(),
    })
    core.audit("project.created", user=user, resource_type="project",
               resource_id=project["id"], project_id=project["id"],
               changes={"name": name, "provider": project["provider"]},
               category="admin", request=request)
    return _project_view(user, project)


@router.get("/api/projects/{project_id}")
def get_project(project_id: str, user: dict = Depends(require_user)):
    core.assert_role(user, project_id, "viewer")
    project = core.get_or_404("projects", project_id, "project")
    return {**_project_view(user, project), "members": _members(project)}


@router.put("/api/projects/{project_id}")
def update_project(project_id: str, body: ProjectUpdateIn, request: Request,
                   user: dict = Depends(core.require_role("admin"))):
    project = core.get_or_404("projects", project_id, "project")
    changes = {k: (v.strip() if isinstance(v, str) else v)
               for k, v in body.model_dump(exclude_none=True).items()}
    if not changes:
        raise HTTPException(422, "supply at least one field to update")
    if "name" in changes and not changes["name"]:
        raise HTTPException(422, "project name must not be empty")
    changes["updated_at"] = core.now()
    db.update("projects", {"id": project_id}, changes)
    core.audit("project.updated", user=user, resource_type="project", resource_id=project_id,
               project_id=project_id, changes=changes, category="admin", request=request)
    return _project_view(user, db.find_one("projects", {"id": project_id}) or project)


@router.delete("/api/projects/{project_id}")
def delete_project(project_id: str, request: Request,
                   user: dict = Depends(core.require_role("admin"))):
    project = core.get_or_404("projects", project_id, "project")
    db.delete("projects", {"id": project_id})
    removed = db.delete("project_members", {"project_id": project_id})
    core.audit("project.deleted", user=user, resource_type="project", resource_id=project_id,
               project_id=project_id, changes={"name": project.get("name", ""),
                                               "members_removed": removed},
               category="admin", request=request)
    return {"deleted": project_id, "members_removed": removed}


# ================================================================ team & permissions

@router.get("/api/projects/{project_id}/members")
def list_members(project_id: str, user: dict = Depends(core.require_role("viewer"))):
    project = core.get_or_404("projects", project_id, "project")
    return _members(project)


@router.post("/api/projects/{project_id}/members")
def add_member(project_id: str, body: MemberIn, request: Request,
               user: dict = Depends(core.require_role("admin"))):
    """Invite a teammate by email — unknown emails get a placeholder user row."""
    project = core.get_or_404("projects", project_id, "project")
    role = _validate_role(body.role)
    email = body.email.strip().lower()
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
            "is_placeholder": True,  # activates when they accept the invite and set a password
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
        action = "member.role_changed"
    else:
        db.insert("project_members", {
            "project_id": project_id,
            "user_id": invitee["id"],
            "email": email,
            "name": invitee.get("name", ""),
            "role": role,
            "invited_by": user["id"],
            "created_at": core.now(),
        })
        action = "member.invited"

    core.audit(action, user=user, resource_type="project_member", resource_id=invitee["id"],
               project_id=project_id, changes={"email": email, "role": role,
                                               "placeholder_created": created_placeholder},
               category="permission", request=request)
    core.notify(invitee["id"], type="permission", severity="info",
                title=f"Added to {project.get('name', 'a project')}",
                message=f"{user.get('email')} gave you the {role} role.",
                meta={"project_id": project_id, "role": role})
    return {
        "user_id": invitee["id"],
        "email": email,
        "name": invitee.get("name", ""),
        "role": role,
        "is_owner": False,
        "created_at": core.now(),
        "placeholder_created": created_placeholder,
    }


@router.put("/api/projects/{project_id}/members/{user_id}")
def update_member(project_id: str, user_id: str, body: MemberRoleIn, request: Request,
                  user: dict = Depends(core.require_role("admin"))):
    project = core.get_or_404("projects", project_id, "project")
    role = _validate_role(body.role)
    if user_id == project.get("owner_id"):
        raise HTTPException(400, "the project owner is permanently an admin")

    membership = db.find_one("project_members", {"project_id": project_id, "user_id": user_id})
    if not membership:
        raise HTTPException(404, "member not found on this project")
    if membership.get("role") == "admin" and role != "admin" and _admin_count(project) <= 1:
        raise HTTPException(400, "a project must keep at least one admin")

    db.update("project_members", {"id": membership["id"]},
              {"role": role, "updated_at": core.now()})
    core.audit("member.role_changed", user=user, resource_type="project_member",
               resource_id=user_id, project_id=project_id,
               changes={"from": membership.get("role"), "to": role},
               category="permission", request=request)
    core.notify(user_id, type="permission", severity="info", title="Your role changed",
                message=f"You are now {role} on {project.get('name', 'a project')}.",
                meta={"project_id": project_id, "role": role})
    return {**membership, "role": role, "user_id": user_id}


@router.delete("/api/projects/{project_id}/members/{user_id}")
def remove_member(project_id: str, user_id: str, request: Request,
                  user: dict = Depends(core.require_role("admin"))):
    project = core.get_or_404("projects", project_id, "project")
    if user_id == project.get("owner_id"):
        raise HTTPException(400, "the project owner cannot be removed — transfer ownership first")

    membership = db.find_one("project_members", {"project_id": project_id, "user_id": user_id})
    if not membership:
        raise HTTPException(404, "member not found on this project")
    if membership.get("role") == "admin" and _admin_count(project) <= 1:
        raise HTTPException(400, "a project must keep at least one admin")

    db.delete("project_members", {"id": membership["id"]})
    core.audit("member.removed", user=user, resource_type="project_member",
               resource_id=user_id, project_id=project_id,
               changes={"role": membership.get("role")}, category="permission", request=request)
    return {"removed": user_id, "project_id": project_id}


@router.get("/api/roles")
def list_roles():
    """Role catalogue rendered by the permissions matrix screen."""
    catalogue = [{
        "key": key,
        "label": key.title(),
        "description": description,
        "rank": core.rank(key),
        "capabilities": ROLE_CAPABILITIES.get(key, []),
    } for key, description in core.ROLE_LABELS.items()]
    return sorted(catalogue, key=lambda r: (r["rank"], r["key"]))


# ================================================================ auth providers

def _resolve_provider(provider: str) -> dict:
    """Match a provider by id, slug ("github") or display name — 404 when unknown."""
    key = (provider or "").strip().lower()
    if not key:
        raise HTTPException(404, "unknown authentication provider")
    for candidate in (key, f"{key}-oauth", f"{key}-sso"):
        row = db.find_one("auth_providers", {"id": candidate})
        if row:
            return row
    for row in db.find("auth_providers", limit=100):
        if row.get("name", "").lower() == key:
            return row
    raise HTTPException(404, f"unknown authentication provider '{provider}'")


@router.put("/api/auth-providers/{provider_id}")
def toggle_auth_provider(provider_id: str, body: ProviderToggleIn, request: Request,
                         user: dict = Depends(require_user)):
    provider = _resolve_provider(provider_id)
    db.update("auth_providers", {"id": provider["id"]},
              {"enabled": bool(body.enabled),
               "status": "connected" if body.enabled else "disabled",
               "updated_at": core.now()})
    core.audit("auth_provider.toggled", user=user, resource_type="auth_provider",
               resource_id=provider["id"],
               changes={"enabled": bool(body.enabled), "from": provider.get("enabled")},
               category="authentication", request=request)
    return db.find_one("auth_providers", {"id": provider["id"]})


@router.get("/api/auth-settings/sla-metrics")
def sla_metrics():
    """Live uptime / response metrics per provider, recomputed from the auth event log."""
    since = core.now() - 24 * 3600
    events = db.find("auth_events", limit=100_000)
    providers: list[dict] = []
    breaches = 0

    for provider in db.find("auth_providers", sort=("order", 1), limit=100):
        mine = [e for e in events if e.get("provider") == provider["id"]]
        successes = sum(1 for e in mine if e.get("status") == "success")
        recent = [e for e in mine if (e.get("timestamp") or 0) >= since]
        guarantee = float(provider.get("sla_uptime_percent", 99.9))
        uptime = round(successes / len(mine) * 100, 2) if mine else guarantee
        response_time = int(provider.get("sla_response_time_minutes", 60))
        row = {
            "provider_id": provider["id"],
            "name": provider["name"],
            "uptime_percentage": uptime,
            "incident_response_time_minutes": response_time,
            "events_24h": len(recent),
            "failed_events_24h": sum(1 for e in recent if e.get("status") != "success"),
            "sla_uptime_percent": guarantee,
            "meets_sla": uptime >= guarantee,
            "last_updated": core.iso(),
        }
        if not row["meets_sla"]:
            breaches += 1
        providers.append(row)

        existing = db.find_one("sla_metrics", {"provider_id": provider["id"]})
        if existing:
            db.update("sla_metrics", {"id": existing["id"]}, row)
        else:
            db.insert("sla_metrics", {"id": f"sla-{provider['id']}", **row})

    overall_uptime = round(sum(p["uptime_percentage"] for p in providers) / len(providers), 2) \
        if providers else 100.0
    overall_response = int(sum(p["incident_response_time_minutes"] for p in providers)
                           / len(providers)) if providers else 0
    return {
        "providers": providers,
        "overall": {
            "uptime_percentage": overall_uptime,
            "incident_response_time_minutes": overall_response,
            "breaches": breaches,
            "breached_providers": [p["provider_id"] for p in providers if not p["meets_sla"]],
            "last_updated": core.iso(),
        },
    }


# ================================================================ integration roadmap

@router.get("/api/integrations/roadmap")
def integration_roadmap(status: str = Query(default=""), category: str = Query(default=""),
                        page: int = 1, page_size: int = 25):
    rows = db.find("integration_roadmap", sort=("votes", -1), limit=500)
    if status:
        rows = [r for r in rows if r.get("status") == status.strip().lower()]
    if category:
        rows = [r for r in rows if r.get("category", "").lower() == category.strip().lower()]
    payload = core.paginate(rows, page, page_size)
    payload["statuses"] = sorted({r.get("status", "") for r in
                                  db.find("integration_roadmap", limit=500)})
    payload["categories"] = sorted({r.get("category", "") for r in
                                    db.find("integration_roadmap", limit=500)})
    return payload


@router.post("/api/integrations/roadmap/{item_id}/vote")
def vote_roadmap_item(item_id: str, request: Request, user: dict = Depends(require_user)):
    item = core.get_or_404("integration_roadmap", item_id, "roadmap item")
    votes = int(item.get("votes", 0)) + 1
    db.update("integration_roadmap", {"id": item_id}, {"votes": votes,
                                                       "updated_at": core.now()})
    core.audit("roadmap.voted", user=user, resource_type="integration_roadmap",
               resource_id=item_id, changes={"votes": votes}, category="integration",
               request=request)
    return {**item, "votes": votes}


# ================================================================ mock OAuth adapters

@router.post("/api/auth/oauth/authorize")
def oauth_authorize(body: OAuthAuthorizeIn, request: Request):
    """Mint a mock authorization URL + CSRF state (no outbound call is ever made)."""
    provider = _resolve_provider(body.provider)
    if not provider.get("enabled", True):
        raise HTTPException(400, f"{provider['name']} is disabled — enable it in auth settings")
    state = secrets.token_urlsafe(24)
    db.insert("oauth_states", {
        "state": state,
        "provider": provider["id"],
        "redirect_uri": body.redirect_uri,
        "used": False,
        "created_at": core.now(),
        "expires_at": core.now() + OAUTH_STATE_TTL_SECONDS,
    })
    core.audit("oauth.authorize_started", resource_type="auth_provider",
               resource_id=provider["id"], changes={"redirect_uri": body.redirect_uri},
               category="authentication", request=request)
    slug = provider["id"].replace("-oauth", "").replace("-sso", "")
    url = (f"{OAUTH_AUTHORIZE_BASE}/{slug}/authorize"
           f"?client_id=cloudlaunch-studio&response_type=code"
           f"&redirect_uri={body.redirect_uri}&state={state}&scope=openid+email+profile")
    return {"authorization_url": url, "state": state, "provider": provider["id"],
            "expires_in": OAUTH_STATE_TTL_SECONDS}


@router.post("/api/auth/oauth/callback")
def oauth_callback(body: OAuthCallbackIn, request: Request):
    """Validate the state row and sign the mock provider identity in."""
    provider = _resolve_provider(body.provider)
    row = db.find_one("oauth_states", {"state": body.state})
    if not row:
        raise HTTPException(400, "invalid oauth state — restart the sign-in flow")
    if row.get("used"):
        raise HTTPException(400, "this oauth state was already used — restart the sign-in flow")
    if row.get("provider") != provider["id"]:
        raise HTTPException(400, "oauth state does not belong to this provider")
    if int(row.get("expires_at", 0)) < core.now():
        raise HTTPException(400, "oauth state expired — restart the sign-in flow")
    db.update("oauth_states", {"id": row["id"]}, {"used": True, "code": body.code,
                                                  "completed_at": core.now()})

    slug = provider["id"].replace("-oauth", "").replace("-sso", "")
    email = f"{slug}-user@example.com"
    user = db.find_one("users", {"email": email})
    if not user:
        user = db.insert("users", {
            "email": email,
            "name": f"{provider['name']} User",
            "is_demo": False,
            "is_admin": False,
            "auth_provider": provider["id"],
            "preferred_auth_provider": provider["id"],
            "password_hash": _hash_password(secrets.token_urlsafe(16)),
            "created_at": core.now(),
        })
    else:
        db.update("users", {"id": user["id"]},
                  {"auth_provider": provider["id"], "preferred_auth_provider": provider["id"],
                   "last_signin_at": core.now()})
        user = db.find_one("users", {"id": user["id"]}) or user

    record_auth_event(user["id"], "signin", provider=provider["id"],
                      ip_address=_client_ip(request),
                      user_agent=request.headers.get("user-agent", ""))
    core.audit("oauth.signin", user=user, resource_type="auth_provider",
               resource_id=provider["id"], changes={"email": email},
               category="authentication", request=request)
    return {"token": _issue_token(user), "user": _public_user(user),
            "provider": provider["id"]}


@router.post("/api/auth/switch-provider")
def switch_provider(body: SwitchProviderIn, request: Request,
                    user: dict = Depends(require_user)):
    """Record the caller's preferred authentication provider."""
    provider = _resolve_provider(body.provider)
    if not provider.get("enabled", True):
        raise HTTPException(400, f"{provider['name']} is disabled — enable it first")
    db.update("users", {"id": user["id"]},
              {"preferred_auth_provider": provider["id"], "updated_at": core.now()})
    updated = db.find_one("users", {"id": user["id"]}) or user
    record_auth_event(user["id"], "provider_switched", provider=provider["id"],
                      ip_address=_client_ip(request))
    core.audit("auth.provider_switched", user=user, resource_type="auth_provider",
               resource_id=provider["id"],
               changes={"from": user.get("preferred_auth_provider", "password"),
                        "to": provider["id"]},
               category="authentication", request=request)
    return _public_user(updated)


# ================================================================ API keys

def _public_key(row: dict) -> dict:
    """Key metadata safe to return — the secret itself only ever leaves once, at creation."""
    prefix = row.get("prefix", "")
    return {
        "id": row["id"],
        "name": row.get("name", ""),
        "scopes": row.get("scopes", []),
        "prefix": prefix,
        "masked_key": f"{prefix}{'•' * 12}{row.get('last_four', '')}",
        "created_at": row.get("created_at", 0),
        "last_used_at": row.get("last_used_at"),
    }


def validate_api_key(raw_key: str) -> dict | None:
    """Resolve a plaintext API key to its stored row (or None). Importable by other modules."""
    if not raw_key:
        return None
    digest = hashlib.sha256(raw_key.strip().encode()).hexdigest()
    row = db.find_one("api_keys", {"key_hash": digest})
    if not row:
        return None
    db.update("api_keys", {"id": row["id"]}, {"last_used_at": core.now()})
    return {**_public_key(row), "user_id": row.get("user_id", "")}


@router.get("/api/auth/api-keys")
def list_api_keys(user: dict = Depends(require_user)):
    rows = db.find("api_keys", {"user_id": user["id"]}, sort=("created_at", -1), limit=200)
    return [_public_key(r) for r in rows]


@router.post("/api/auth/api-keys")
def create_api_key(body: ApiKeyIn, request: Request, user: dict = Depends(require_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "give the key a name so you can recognise it later")
    raw = f"clk_{secrets.token_urlsafe(32)}"
    row = db.insert("api_keys", {
        "user_id": user["id"],
        "name": name,
        "scopes": body.scopes or ["deploy:read"],
        "prefix": raw[:API_KEY_PREFIX_LENGTH],
        "last_four": raw[-4:],
        "key_hash": hashlib.sha256(raw.encode()).hexdigest(),
        "created_at": core.now(),
        "last_used_at": None,
    })
    core.audit("api_key.created", user=user, resource_type="api_key", resource_id=row["id"],
               changes={"name": name, "scopes": row["scopes"]}, category="authentication",
               request=request)
    # The plaintext key is returned exactly once — only its sha256 hash is persisted.
    return {**_public_key(row), "key": raw,
            "warning": "Copy this key now — it is never shown again."}


@router.delete("/api/auth/api-keys/{key_id}")
def revoke_api_key(key_id: str, request: Request, user: dict = Depends(require_user)):
    row = db.find_one("api_keys", {"id": key_id})
    if not row or row.get("user_id") != user["id"]:
        raise HTTPException(404, "api key not found")
    db.delete("api_keys", {"id": key_id})
    core.audit("api_key.revoked", user=user, resource_type="api_key", resource_id=key_id,
               changes={"name": row.get("name", "")}, category="authentication",
               request=request)
    return {"revoked": key_id, "name": row.get("name", "")}


# ================================================================ auth event log

def record_auth_event(user_id: str, event_type: str, status: str = "success",
                      provider: str = "password", ip_address: str = "",
                      user_agent: str = "", ts: int | None = None) -> dict:
    """Append one authentication event. Importable by other feature modules."""
    return db.insert("auth_events", {
        "user_id": user_id,
        "event_type": event_type,
        "provider": provider or "password",
        "ip_address": ip_address or "127.0.0.1",
        "user_agent": user_agent or "CloudLaunch Studio Web",
        "status": status or "success",
        "timestamp": ts if ts is not None else core.now(),
        "created_at": core.iso(ts),
    })


@router.get("/api/auth/logs")
def auth_logs(event_type: str = Query(default=""), user_id: str = Query(default=""),
              page: int = 1, page_size: int = 25, user: dict = Depends(require_user)):
    if not core.is_platform_admin(user):
        raise HTTPException(403, "your role (member) cannot read the auth log — "
                                 "platform admin required")
    rows = db.find("auth_events", sort=("timestamp", -1), limit=100_000)
    if event_type:
        rows = [r for r in rows if r.get("event_type") == event_type.strip()]
    if user_id:
        rows = [r for r in rows if r.get("user_id") == user_id]
    emails = {u["id"]: u.get("email", "") for u in db.find("users", limit=1000)}
    rows = [{**r, "email": emails.get(r.get("user_id", ""), "unknown")} for r in rows]
    payload = core.paginate(rows, page, page_size)
    payload["event_types"] = sorted({r.get("event_type", "") for r in
                                     db.find("auth_events", limit=100_000)})
    return payload


# ================================================================ IDE plugins

@router.get("/api/ide-plugins")
def list_ide_plugins():
    return db.find("ide_plugins", sort=("name", 1), limit=50)


@router.post("/api/ide-plugins/sync-auth")
def sync_plugin_auth(body: PluginSyncIn, request: Request, user: dict = Depends(require_user)):
    """Hand the IDE plugin the caller's identity, project permissions and token lifetime."""
    plugin = core.get_or_404("ide_plugins", body.plugin_id, "ide plugin")
    permissions = []
    for project in core.visible_projects(user):
        role = _effective_role(user, project)
        permissions.append({
            "project_id": project["id"],
            "project_name": project.get("name", ""),
            "role": role,
            "can_deploy": core.rank(role) >= core.rank("deployer"),
        })
    synced_at = core.iso()
    provider = user.get("preferred_auth_provider") or user.get("auth_provider") or "password"
    db.insert("ide_plugin_sync", {
        "plugin_id": plugin["id"],
        "user_id": user["id"],
        "synced_at": synced_at,
        "permissions": permissions,
        "provider": provider,
        "created_at": core.now(),
    })
    db.update("ide_plugins", {"id": plugin["id"]}, {"last_sync_at": synced_at,
                                                    "status": "connected"})
    record_auth_event(user["id"], "plugin_sync", provider=provider,
                      ip_address=_client_ip(request),
                      user_agent=request.headers.get("user-agent", ""))
    core.audit("ide_plugin.synced", user=user, resource_type="ide_plugin",
               resource_id=plugin["id"], changes={"projects": len(permissions)},
               category="integration", request=request)
    return {
        "plugin_id": plugin["id"],
        "plugin_name": plugin.get("name", ""),
        "synced_at": synced_at,
        "user": _public_user(user),
        "permissions": permissions,
        "token_expires_at": core.iso(core.now() + TOKEN_TTL_SECONDS),
        "provider": provider,
    }


@router.get("/api/ide-plugins/{plugin_id}/config")
def plugin_config(plugin_id: str):
    """Config contract the in-app IDE panel renders (schema + editable env fields)."""
    plugin = core.get_or_404("ide_plugins", plugin_id, "ide plugin")
    return {
        "plugin_id": plugin["id"],
        "name": plugin.get("name", ""),
        "version": plugin.get("version", ""),
        "schema": plugin.get("config_schema", {}),
        "environment_editing": {
            "enabled": True,
            "fields": [
                {"key": "key", "label": "Variable name", "type": "text", "required": True,
                 "placeholder": "DATABASE_URL"},
                {"key": "value", "label": "Value", "type": "text", "required": True,
                 "secret": True},
                {"key": "environment", "label": "Environment", "type": "select",
                 "options": ["development", "staging", "production"], "required": True},
                {"key": "secret", "label": "Store as secret", "type": "boolean",
                 "default": True},
            ],
        },
        "endpoints": {
            "sync_auth": "/api/ide-plugins/sync-auth",
            "projects": "/api/projects",
            "members": "/api/projects/{project_id}/members",
            "auth_providers": "/api/auth-providers",
            "api_keys": "/api/auth/api-keys",
        },
        "docs_url": plugin.get("docs_url", ""),
    }


# ================================================================ seed data

AUTH_PROVIDERS = [
    {
        "id": "password", "name": "Email + Password", "type": "password", "order": 1,
        "status": "connected", "enabled": True, "logo": "mail",
        "description": "Built-in pbkdf2-hashed credentials. Zero setup, zero cost, works "
                       "offline for local development.",
        "setup_steps": ["Already enabled for every workspace",
                        "Set a minimum password length in auth settings",
                        "Optionally require email verification"],
        "pricing_note": "Free on every plan — unlimited monthly active users.",
        "sla_uptime_percent": 99.99, "sla_response_time_minutes": 15,
        "docs_url": "https://docs.cloudlaunch.dev/auth/password",
        "pricing_url": "https://cloudlaunch.dev/pricing",
    },
    {
        "id": "github-oauth", "name": "GitHub OAuth", "type": "oauth", "order": 2,
        "status": "connected", "enabled": True, "logo": "github",
        "description": "Sign in with GitHub and reuse the same grant to import repositories "
                       "for one-click deploys.",
        "setup_steps": ["Create an OAuth App at github.com/settings/developers",
                        "Set the callback to https://app.cloudlaunch.dev/auth/callback",
                        "Paste the client id + secret into auth settings",
                        "Enable the provider and test the flow"],
        "pricing_note": "Free — GitHub does not charge for OAuth apps.",
        "sla_uptime_percent": 99.95, "sla_response_time_minutes": 30,
        "docs_url": "https://docs.cloudlaunch.dev/auth/github",
        "pricing_url": "https://github.com/pricing",
    },
    {
        "id": "gitlab-oauth", "name": "GitLab OAuth", "type": "oauth", "order": 3,
        "status": "connected", "enabled": True, "logo": "gitlab",
        "description": "OAuth for GitLab.com and self-managed instances, including group "
                       "membership sync.",
        "setup_steps": ["Add an application under User Settings → Applications",
                        "Grant the read_user and read_repository scopes",
                        "Paste the application id + secret into auth settings"],
        "pricing_note": "Free — included with any GitLab tier.",
        "sla_uptime_percent": 99.9, "sla_response_time_minutes": 45,
        "docs_url": "https://docs.cloudlaunch.dev/auth/gitlab",
        "pricing_url": "https://about.gitlab.com/pricing/",
    },
    {
        "id": "google-oauth", "name": "Google OAuth", "type": "oauth", "order": 4,
        "status": "connected", "enabled": True, "logo": "google",
        "description": "Google Workspace or personal Google accounts with optional domain "
                       "restriction.",
        "setup_steps": ["Create OAuth credentials in Google Cloud Console",
                        "Add the CloudLaunch callback to authorised redirect URIs",
                        "Publish the consent screen",
                        "Paste the client id + secret into auth settings"],
        "pricing_note": "Free for standard sign-in; Workspace seats billed by Google.",
        "sla_uptime_percent": 99.98, "sla_response_time_minutes": 20,
        "docs_url": "https://docs.cloudlaunch.dev/auth/google",
        "pricing_url": "https://workspace.google.com/pricing",
    },
    {
        "id": "okta-sso", "name": "Okta SSO", "type": "sso", "order": 5,
        "status": "beta", "enabled": False, "logo": "okta",
        "description": "SAML/OIDC single sign-on for teams that already run Okta. Included "
                       "on the Scale plan.",
        "setup_steps": ["Create an OIDC web application in the Okta admin console",
                        "Assign the CloudLaunch app to your groups",
                        "Copy the issuer, client id and secret into auth settings",
                        "Run the built-in SSO connection test"],
        "pricing_note": "Requires the Scale plan ($49/mo) — no per-SSO-user surcharge.",
        "sla_uptime_percent": 99.9, "sla_response_time_minutes": 60,
        "docs_url": "https://docs.cloudlaunch.dev/auth/okta",
        "pricing_url": "https://www.okta.com/pricing/",
    },
    {
        "id": "azure-ad-sso", "name": "Azure AD SSO", "type": "sso", "order": 6,
        "status": "beta", "enabled": False, "logo": "azure",
        "description": "Microsoft Entra ID (Azure AD) single sign-on with tenant "
                       "restriction and group claims.",
        "setup_steps": ["Register an application in the Entra admin center",
                        "Add the CloudLaunch redirect URI",
                        "Grant the openid, email and profile delegated permissions",
                        "Paste the tenant id, client id and secret into auth settings"],
        "pricing_note": "Requires the Scale plan ($49/mo); Entra licences billed by Microsoft.",
        "sla_uptime_percent": 99.95, "sla_response_time_minutes": 60,
        "docs_url": "https://docs.cloudlaunch.dev/auth/azure-ad",
        "pricing_url": "https://www.microsoft.com/security/business/microsoft-entra-pricing",
    },
    {
        "id": "magic-link", "name": "Magic Link", "type": "magic_link", "order": 7,
        "status": "connected", "enabled": True, "logo": "sparkles",
        "description": "Passwordless email links — the lowest-friction option for solo "
                       "developers and invited collaborators.",
        "setup_steps": ["Verify a sending domain",
                        "Choose a link lifetime (default 15 minutes)",
                        "Enable the provider"],
        "pricing_note": "Free up to 2,000 emails/month, then $1 per additional 1,000.",
        "sla_uptime_percent": 99.5, "sla_response_time_minutes": 45,
        "docs_url": "https://docs.cloudlaunch.dev/auth/magic-link",
        "pricing_url": "https://cloudlaunch.dev/pricing",
    },
]

PRICING_TIERS = [
    {
        "id": "tier-free", "name": "Free", "price_monthly": 0, "price_annual": 0,
        "deployment_limit": 30, "seat_limit": 1, "build_minutes": 200,
        "support_level": "Community", "auth_mau_included": 500,
        "overage_fee": "$0.01 per extra build minute", "highlighted": False,
        "features": ["1 developer seat", "30 deploys / month", "Email + password and OAuth",
                     "Preview environments", "Community Discord support"],
    },
    {
        "id": "tier-indie", "name": "Indie", "price_monthly": 5, "price_annual": 50,
        "deployment_limit": 300, "seat_limit": 3, "build_minutes": 1000,
        "support_level": "Email (48h)", "auth_mau_included": 5000,
        "overage_fee": "$0.008 per extra build minute", "highlighted": True,
        "features": ["3 seats", "300 deploys / month", "Custom domains + free TLS",
                     "Magic link sign-in", "Deployment rollbacks", "Email support in 48h"],
    },
    {
        "id": "tier-studio", "name": "Studio", "price_monthly": 19, "price_annual": 190,
        "deployment_limit": 1500, "seat_limit": 10, "build_minutes": 5000,
        "support_level": "Priority email (12h)", "auth_mau_included": 25000,
        "overage_fee": "$0.006 per extra build minute", "highlighted": False,
        "features": ["10 seats", "1,500 deploys / month", "Role-based access control",
                     "Audit log export", "API keys + IDE plugins", "Priority email in 12h"],
    },
    {
        "id": "tier-scale", "name": "Scale", "price_monthly": 49, "price_annual": 490,
        "deployment_limit": 0, "seat_limit": 0, "build_minutes": 20000,
        "support_level": "Slack channel (2h)", "auth_mau_included": 100000,
        "overage_fee": "$0.004 per extra build minute", "highlighted": False,
        "features": ["Unlimited seats and deploys", "Okta + Azure AD SSO", "SCIM provisioning",
                     "99.95% uptime SLA with credits", "Shared Slack channel in 2h"],
    },
]

SLA_DOCUMENTS = [
    {
        "id": "sla-platform", "name": "Platform Availability SLA",
        "uptime_guarantee": "99.95% monthly for deploy, build and dashboard APIs",
        "support_response": "Sev-1 acknowledged in 30 minutes, 24/7",
        "credit_policy": "10% credit under 99.95%, 25% under 99.5%, 50% under 99.0%",
        "scope": "Studio and Scale plans",
    },
    {
        "id": "sla-authentication", "name": "Authentication SLA",
        "uptime_guarantee": "99.99% for password and magic-link sign-in",
        "support_response": "Sev-1 acknowledged in 15 minutes, 24/7",
        "credit_policy": "25% credit for any month below 99.9% auth availability",
        "scope": "All paid plans (OAuth availability follows the upstream provider)",
    },
    {
        "id": "sla-support", "name": "Support Response SLA",
        "uptime_guarantee": "Not applicable — response-time commitment only",
        "support_response": "Free: best effort · Indie: 48h · Studio: 12h · Scale: 2h",
        "credit_policy": "One month of plan credit after three consecutive misses",
        "scope": "All plans",
    },
]

INTEGRATION_ROADMAP = [
    {"id": "int-github-oauth", "name": "GitHub OAuth", "category": "authentication",
     "status": "available", "eta": "Shipped", "logo": "github", "votes": 412,
     "description": "Sign in with GitHub and import repositories in the same grant."},
    {"id": "int-gitlab-oauth", "name": "GitLab OAuth", "category": "authentication",
     "status": "available", "eta": "Shipped", "logo": "gitlab", "votes": 268,
     "description": "OAuth for GitLab.com plus self-managed instances."},
    {"id": "int-google-oauth", "name": "Google OAuth", "category": "authentication",
     "status": "available", "eta": "Shipped", "logo": "google", "votes": 331,
     "description": "Google and Workspace sign-in with domain restriction."},
    {"id": "int-magic-link", "name": "Magic Link Email", "category": "authentication",
     "status": "available", "eta": "Shipped", "logo": "sparkles", "votes": 190,
     "description": "Passwordless email sign-in for invited collaborators."},
    {"id": "int-okta-sso", "name": "Okta SSO", "category": "sso", "status": "in_progress",
     "eta": "Q4 2026", "logo": "okta", "votes": 154,
     "description": "OIDC single sign-on with group-to-role mapping. In private beta."},
    {"id": "int-azure-ad", "name": "Azure AD / Entra ID", "category": "sso",
     "status": "in_progress", "eta": "Q4 2026", "logo": "azure", "votes": 138,
     "description": "Entra ID sign-in with tenant restriction and group claims."},
    {"id": "int-saml", "name": "Generic SAML 2.0", "category": "sso", "status": "planned",
     "eta": "Q1 2027", "logo": "shield", "votes": 96,
     "description": "Bring-your-own SAML IdP for teams not on Okta or Entra."},
    {"id": "int-passkeys", "name": "Passkeys / WebAuthn", "category": "authentication",
     "status": "planned", "eta": "Q1 2027", "logo": "key", "votes": 287,
     "description": "Phishing-resistant passwordless sign-in backed by device biometrics."},
    {"id": "int-scim", "name": "SCIM Provisioning", "category": "sso", "status": "planned",
     "eta": "Q2 2027", "logo": "users", "votes": 74,
     "description": "Automatic user and group provisioning from your IdP."},
    {"id": "int-bitbucket", "name": "Bitbucket OAuth", "category": "source_control",
     "status": "planned", "eta": "Q1 2027", "logo": "bitbucket", "votes": 61,
     "description": "Sign in with Atlassian and deploy Bitbucket repositories."},
    {"id": "int-gitea", "name": "Gitea / Forgejo", "category": "source_control",
     "status": "planned", "eta": "Q2 2027", "logo": "git", "votes": 44,
     "description": "Self-hosted Git sign-in for developers running their own forge."},
    {"id": "int-vscode", "name": "VS Code Plugin Auth", "category": "ide",
     "status": "available", "eta": "Shipped", "logo": "vscode", "votes": 356,
     "description": "Device-code sign-in that syncs project permissions into VS Code."},
    {"id": "int-jetbrains", "name": "JetBrains Plugin Auth", "category": "ide",
     "status": "in_progress", "eta": "Q4 2026", "logo": "jetbrains", "votes": 172,
     "description": "IntelliJ platform plugin sharing the CloudLaunch session token."},
    {"id": "int-neovim", "name": "Neovim Plugin Auth", "category": "ide", "status": "planned",
     "eta": "Q2 2027", "logo": "neovim", "votes": 118,
     "description": "Lua plugin with a token-file based session for terminal workflows."},
    {"id": "int-2fa-totp", "name": "TOTP Two-Factor", "category": "security",
     "status": "in_progress", "eta": "Q4 2026", "logo": "lock", "votes": 205,
     "description": "Authenticator-app second factor with recovery codes."},
    {"id": "int-audit-export", "name": "Audit Log Streaming", "category": "security",
     "status": "planned", "eta": "Q2 2027", "logo": "scroll", "votes": 83,
     "description": "Stream auth and deployment audit events to S3 or a SIEM."},
]

IDE_PLUGINS = [
    {
        "id": "plugin-vscode", "name": "CloudLaunch for VS Code", "type": "vscode",
        "version": "1.4.2", "status": "connected",
        "docs_url": "https://docs.cloudlaunch.dev/ide/vscode",
        "config_schema": {
            "cloudlaunch.apiUrl": {"type": "string", "default": "https://api.cloudlaunch.dev",
                                   "description": "CloudLaunch API base URL"},
            "cloudlaunch.defaultProject": {"type": "string", "default": "",
                                           "description": "Project id used for quick deploys"},
            "cloudlaunch.autoSyncAuth": {"type": "boolean", "default": True,
                                         "description": "Re-sync permissions on window focus"},
            "cloudlaunch.showDeployLens": {"type": "boolean", "default": True,
                                           "description": "Inline deploy status above main()"},
        },
    },
    {
        "id": "plugin-jetbrains", "name": "CloudLaunch for JetBrains", "type": "jetbrains",
        "version": "0.9.6", "status": "beta",
        "docs_url": "https://docs.cloudlaunch.dev/ide/jetbrains",
        "config_schema": {
            "apiUrl": {"type": "string", "default": "https://api.cloudlaunch.dev",
                       "description": "CloudLaunch API base URL"},
            "defaultProject": {"type": "string", "default": "",
                               "description": "Project id used for quick deploys"},
            "runConfigurationSync": {"type": "boolean", "default": True,
                                     "description": "Mirror environments as run configs"},
        },
    },
    {
        "id": "plugin-neovim", "name": "cloudlaunch.nvim", "type": "neovim",
        "version": "0.4.1", "status": "planned",
        "docs_url": "https://docs.cloudlaunch.dev/ide/neovim",
        "config_schema": {
            "api_url": {"type": "string", "default": "https://api.cloudlaunch.dev",
                        "description": "CloudLaunch API base URL"},
            "token_path": {"type": "string", "default": "~/.config/cloudlaunch/token",
                           "description": "Where the session token is cached"},
            "statusline": {"type": "boolean", "default": True,
                           "description": "Render deploy status in the statusline"},
        },
    },
]

_SEED_USER_AGENTS = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/128.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) Firefox/129.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Edge/128.0",
    "CloudLaunch VS Code Extension/1.4.2",
    "cloudlaunch-cli/2.1.0",
)
_SEED_IPS = ("203.0.113.24", "198.51.100.7", "192.0.2.55", "203.0.113.91", "198.51.100.42")


def _seed_collection(collection: str, rows: list[dict], **defaults) -> None:
    """Insert `rows` only when the collection is still empty (idempotent boot seeding)."""
    if db.count(collection) > 0:
        return
    for row in rows:
        db.insert(collection, {**defaults, **row})


def _seed_auth_events() -> None:
    """~40 realistic historical events across the last 7 days for demo user + teammates."""
    if db.count("auth_events") > 0:
        return
    demo = core.demo_user()
    actors = [demo] if demo else []
    for email in core.TEAMMATE_EMAILS:
        mate = db.find_one("users", {"email": email})
        if mate:
            actors.append(mate)
    if not actors:
        return

    rng = random.Random(20260822)  # deterministic history across reseeds
    enabled = [p["id"] for p in AUTH_PROVIDERS if p["enabled"]]
    now = core.now()
    for index in range(42):
        actor = actors[index % len(actors)]
        # spread events backwards over 7 days, newest first
        ts = now - int((index / 42) * 7 * 24 * 3600) - rng.randint(60, 5400)
        roll = rng.random()
        if roll < 0.55:
            event_type, status = "signin", "success"
        elif roll < 0.72:
            event_type, status = "token_refresh", "success"
        elif roll < 0.88:
            event_type, status = "signout", "success"
        else:
            event_type, status = "failed_signin", "failure"
        record_auth_event(
            actor["id"], event_type, status=status,
            provider="password" if event_type == "failed_signin" else rng.choice(enabled),
            ip_address=rng.choice(_SEED_IPS), user_agent=rng.choice(_SEED_USER_AGENTS),
            ts=ts,
        )


def _seed_api_keys() -> None:
    """Two demo API keys so the keys screen is never empty (hashes only, secrets discarded)."""
    if db.count("api_keys") > 0:
        return
    demo = core.demo_user()
    if not demo:
        return
    for name, scopes in (("CI deploy key", ["deploy:write", "projects:read"]),
                         ("Local CLI", ["projects:read", "logs:read"])):
        raw = f"clk_{secrets.token_urlsafe(32)}"  # plaintext is intentionally thrown away
        db.insert("api_keys", {
            "user_id": demo["id"],
            "name": name,
            "scopes": scopes,
            "prefix": raw[:API_KEY_PREFIX_LENGTH],
            "last_four": raw[-4:],
            "key_hash": hashlib.sha256(raw.encode()).hexdigest(),
            "created_at": core.now() - 86400 * 12,
            "last_used_at": core.now() - 3600 * 5,
        })


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    _seed_collection("auth_providers", AUTH_PROVIDERS, updated_at=core.now())
    _seed_collection("pricing_tiers", PRICING_TIERS, currency="USD")
    _seed_collection("sla_documents", SLA_DOCUMENTS, updated_at=core.iso())
    _seed_collection("integration_roadmap", INTEGRATION_ROADMAP, updated_at=core.now())
    _seed_collection("ide_plugins", IDE_PLUGINS, last_sync_at=None)
    _seed_auth_events()
    _seed_api_keys()
