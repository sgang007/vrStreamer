"""Modular deployment plugin manager — the plugin registry and per-project integrations.

CloudLaunch ships a small plugin *contract* rather than a pile of bespoke connectors: a
plugin declares the config fields it needs and the hooks it answers to, and the platform
runs a deterministic built-in handler for its type. Nothing here ever opens a socket — the
whole surface is offline-reproducible so the demo workspace behaves identically everywhere.

Collections owned here
    plugins                    {id, name, slug, type, version, vendor, description, logo,
                                config_schema:{fields:[{name,label,type,required,options?,
                                placeholder?}]}, hooks:[...], enabled, verified,
                                install_count, docs_url}
    plugin_executions          {id, plugin_id, integration_id, hook, payload_summary,
                                status, output, duration_ms, executed_at}
    integrations               {id, project_id, plugin_id, name, type, status, enabled,
                                config, auth_method, account, last_sync_at,
                                last_sync_status, last_error, sync_count, created_at}
    integration_sync_logs      {id, integration_id, project_id, status, detail,
                                items_synced, error, timestamp}
    integration_webhook_events {id, integration_id, project_id, source, event,
                                payload_summary, delivery_id, received_at}

`/api/integrations/roadmap` lives in app.routes.access (the marketing roadmap) — that
router is mounted first, so its literal path wins over `/{integration_id}` here.
"""

from __future__ import annotations

import hashlib
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import core, db
from app.auth import require_user

router = APIRouter(tags=["integrations"])

PLUGIN_TYPES = ("ide", "ci_cd", "monitoring", "vcs", "chatops", "security")
FIELD_TYPES = ("text", "password", "url", "number", "boolean", "select", "textarea")
INTEGRATION_STATUSES = ("connected", "disconnected", "error", "pending")
AUTH_METHODS = ("oauth", "api_key", "webhook")

# One deterministic built-in handler per plugin type — this IS the execution contract.
TYPE_HANDLERS = {
    "ci_cd": ("pipeline queued", "success"),
    "chatops": ("message posted", "success"),
    "monitoring": ("event ingested", "success"),
    "security": ("scan queued", "success"),
    "vcs": ("repository synced", "success"),
    "ide": ("workspace synced", "success"),
}

# Hook vocabularies advertised per plugin type.
TYPE_HOOKS = {
    "ci_cd": ["deployment.started", "deployment.succeeded", "deployment.failed",
              "pipeline.trigger"],
    "chatops": ["deployment.started", "deployment.succeeded", "deployment.failed",
                "notify.custom"],
    "monitoring": ["deployment.succeeded", "release.created", "error.captured",
                   "metric.push"],
    "security": ["deployment.started", "scan.request", "dependency.updated"],
    "vcs": ["repo.sync", "branch.created", "pull_request.merged", "deployment.succeeded"],
    "ide": ["workspace.sync", "project.opened", "deployment.status"],
}

# An integration whose name contains this marker always fails its sync, so the frontend
# has a permanent, reproducible error state to render.
BROKEN_MARKER = "broken"


# ================================================================ pydantic bodies

class PluginIn(BaseModel):
    name: str = Field(min_length=1)
    type: str
    slug: str = ""
    version: str = "1.0.0"
    vendor: str = ""
    description: str = ""
    logo: str = ""
    docs_url: str = ""
    config_schema: dict = Field(default_factory=dict)
    hooks: list[str] = Field(default_factory=list)
    enabled: bool = True
    verified: bool = False


class PluginUpdateIn(BaseModel):
    name: str | None = None
    type: str | None = None
    version: str | None = None
    vendor: str | None = None
    description: str | None = None
    logo: str | None = None
    docs_url: str | None = None
    config_schema: dict | None = None
    hooks: list[str] | None = None
    enabled: bool | None = None
    verified: bool | None = None


class ExecuteIn(BaseModel):
    hook: str = Field(min_length=1)
    payload: dict = Field(default_factory=dict)
    integration_id: str = ""


class IntegrationIn(BaseModel):
    project_id: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    name: str = ""
    auth_method: str = "api_key"
    config: dict = Field(default_factory=dict)
    account: str = ""


class IntegrationUpdateIn(BaseModel):
    name: str | None = None
    auth_method: str | None = None
    config: dict | None = None
    account: str | None = None
    enabled: bool | None = None
    status: str | None = None


class ConfigureIn(BaseModel):
    config: dict = Field(default_factory=dict)


class ToggleIn(BaseModel):
    enabled: bool


# ================================================================ helpers

def _stable_int(*parts: Any, low: int = 0, high: int = 100) -> int:
    """Deterministic pseudo-random int — the same inputs always yield the same number."""
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return low + int(digest[:8], 16) % max(1, high - low + 1)


def _summarize(payload: dict | None) -> str:
    """Short human summary of a hook/webhook body — raw values are never persisted."""
    if not isinstance(payload, dict) or not payload:
        return "empty payload"
    keys = sorted(str(k) for k in payload.keys())[:6]
    return f"{len(payload)} field(s): {', '.join(keys)}"


def _plugin_or_404(plugin_id: str) -> dict:
    return core.get_or_404("plugins", plugin_id, "plugin")


def _require_admin(user: dict) -> dict:
    if not core.is_platform_admin(user):
        raise HTTPException(403, "your role (member) cannot manage the plugin registry — "
                                 "platform administrator required")
    return user


def _schema_fields(plugin: dict) -> list[dict]:
    schema = plugin.get("config_schema") or {}
    fields = schema.get("fields") if isinstance(schema, dict) else None
    return [f for f in (fields or []) if isinstance(f, dict)]


def _validate_config_schema(schema: dict) -> dict:
    """Validate the {fields:[...]} plugin config contract — 422 lists every problem."""
    if not isinstance(schema, dict):
        raise HTTPException(422, "config_schema must be an object with a 'fields' list")
    fields = schema.get("fields")
    if not isinstance(fields, list) or not fields:
        raise HTTPException(422, "config_schema.fields must be a non-empty list of field "
                                 "definitions")
    problems: list[str] = []
    for index, field in enumerate(fields):
        where = f"fields[{index}]"
        if not isinstance(field, dict):
            problems.append(f"{where} must be an object")
            continue
        if not str(field.get("name") or "").strip():
            problems.append(f"{where}.name is required")
        if not str(field.get("label") or "").strip():
            problems.append(f"{where}.label is required")
        ftype = str(field.get("type") or "").strip()
        if ftype not in FIELD_TYPES:
            problems.append(f"{where}.type must be one of {', '.join(FIELD_TYPES)}")
        if ftype == "select" and not isinstance(field.get("options"), list):
            problems.append(f"{where}.options must be a list for select fields")
    if problems:
        raise HTTPException(422, "invalid config_schema — " + "; ".join(problems))
    return schema


def _validate_config(plugin: dict, config: dict) -> dict:
    """Check a submitted integration config against the plugin's declared fields."""
    if not isinstance(config, dict):
        raise HTTPException(422, "config must be an object of field name -> value")
    problems: list[str] = []
    cleaned: dict = {}
    declared = _schema_fields(plugin)
    known = {str(f.get("name")) for f in declared}

    for field in declared:
        name = str(field.get("name"))
        ftype = str(field.get("type") or "text")
        if name not in config or config[name] in (None, ""):
            if field.get("required"):
                problems.append(f"missing required field '{name}'")
            continue
        value = config[name]
        if ftype == "number":
            try:
                value = float(value)
            except (TypeError, ValueError):
                problems.append(f"field '{name}' must be a number")
                continue
        elif ftype == "boolean":
            if not isinstance(value, bool):
                problems.append(f"field '{name}' must be true or false")
                continue
        elif ftype == "select":
            options = [str(o) for o in (field.get("options") or [])]
            if str(value) not in options:
                problems.append(f"field '{name}' must be one of {', '.join(options)}")
                continue
        elif ftype == "url":
            if not str(value).startswith(("http://", "https://")):
                problems.append(f"field '{name}' must be an http(s) URL")
                continue
        else:
            value = str(value)
        cleaned[name] = value

    for key in config:
        if key not in known:
            problems.append(f"unknown field '{key}' is not declared by this plugin")

    if problems:
        raise HTTPException(422, "integration configuration is invalid — " + "; ".join(problems))
    return cleaned


def _redacted(plugin: dict, config: dict) -> dict:
    """Mask password-typed values before a config ever leaves the API."""
    secret_fields = {str(f.get("name")) for f in _schema_fields(plugin)
                     if str(f.get("type")) == "password"}
    return {k: ("••••••••" if k in secret_fields and v else v)
            for k, v in (config or {}).items()}


def _integration_view(row: dict, plugin: dict | None = None) -> dict:
    plugin = plugin or db.find_one("plugins", {"id": row.get("plugin_id", "")}) or {}
    project = db.find_one("projects", {"id": row.get("project_id", "")}) or {}
    return {
        **row,
        "config": _redacted(plugin, row.get("config") or {}),
        "project_name": project.get("name", ""),
        "plugin": {
            "id": plugin.get("id", row.get("plugin_id", "")),
            "name": plugin.get("name", "Unknown plugin"),
            "type": plugin.get("type", row.get("type", "")),
            "vendor": plugin.get("vendor", ""),
            "logo": plugin.get("logo", ""),
            "version": plugin.get("version", ""),
            "verified": bool(plugin.get("verified")),
            "hooks": plugin.get("hooks", []),
            "docs_url": plugin.get("docs_url", ""),
            "config_schema": plugin.get("config_schema", {}),
        },
    }


def _readable_integration(integration_id: str, user: dict, minimum: str = "viewer") -> dict:
    """Fetch an integration and assert the caller holds `minimum` on its project."""
    row = core.get_or_404("integrations", integration_id, "integration")
    core.assert_role(user, row.get("project_id", ""), minimum)
    return row


def _visible_project_ids(user: dict) -> set[str]:
    return {p["id"] for p in core.visible_projects(user)}


# ================================================================ plugin registry

@router.get("/api/plugins")
def list_plugins(type: str = Query(default=""), enabled: str = Query(default="")):
    """Public plugin catalogue — the marketplace grid renders straight from this."""
    rows = db.find("plugins", sort=("name", 1), limit=500)
    if type:
        rows = [r for r in rows if r.get("type") == type.strip().lower()]
    if enabled != "":
        want = str(enabled).strip().lower() in ("1", "true", "yes")
        rows = [r for r in rows if bool(r.get("enabled")) is want]
    return rows


@router.post("/api/plugins")
def register_plugin(body: PluginIn, request: Request, user: dict = Depends(require_user)):
    """Register a third-party plugin — platform administrators only."""
    _require_admin(user)
    ptype = (body.type or "").strip().lower()
    if ptype not in PLUGIN_TYPES:
        raise HTTPException(422, f"unknown plugin type '{body.type}' — choose one of "
                                 f"{', '.join(PLUGIN_TYPES)}")
    schema = _validate_config_schema(body.config_schema)
    hooks = [str(h).strip() for h in (body.hooks or []) if str(h).strip()]
    if not hooks:
        hooks = list(TYPE_HOOKS.get(ptype, []))
    slug = (body.slug or body.name).strip().lower().replace(" ", "-")
    if db.find_one("plugins", {"slug": slug}):
        raise HTTPException(409, f"a plugin with the slug '{slug}' is already registered")

    plugin = db.insert("plugins", {
        "name": body.name.strip(),
        "slug": slug,
        "type": ptype,
        "version": (body.version or "1.0.0").strip(),
        "vendor": body.vendor.strip(),
        "description": body.description.strip(),
        "logo": (body.logo or slug).strip(),
        "config_schema": schema,
        "hooks": hooks,
        "enabled": bool(body.enabled),
        "verified": bool(body.verified),
        "install_count": 0,
        "docs_url": body.docs_url.strip(),
        "created_at": core.now(),
    })
    core.audit("plugin.registered", user=user, resource_type="plugin",
               resource_id=plugin["id"], changes={"name": plugin["name"], "type": ptype},
               category="integration", request=request)
    return plugin


@router.get("/api/plugins/{plugin_id}")
def get_plugin(plugin_id: str):
    plugin = _plugin_or_404(plugin_id)
    return {**plugin, "installs": db.count("integrations", {"plugin_id": plugin_id})}


@router.put("/api/plugins/{plugin_id}")
def update_plugin(plugin_id: str, body: PluginUpdateIn, request: Request,
                  user: dict = Depends(require_user)):
    _require_admin(user)
    plugin = _plugin_or_404(plugin_id)
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(422, "supply at least one field to update")
    if "type" in changes:
        changes["type"] = str(changes["type"]).strip().lower()
        if changes["type"] not in PLUGIN_TYPES:
            raise HTTPException(422, "unknown plugin type — choose one of "
                                     f"{', '.join(PLUGIN_TYPES)}")
    if "config_schema" in changes:
        changes["config_schema"] = _validate_config_schema(changes["config_schema"])
    if "hooks" in changes:
        changes["hooks"] = [str(h).strip() for h in changes["hooks"] if str(h).strip()]
    changes["updated_at"] = core.now()
    db.update("plugins", {"id": plugin_id}, changes)
    core.audit("plugin.updated", user=user, resource_type="plugin", resource_id=plugin_id,
               changes=changes, category="integration", request=request)
    return db.find_one("plugins", {"id": plugin_id}) or plugin


@router.delete("/api/plugins/{plugin_id}")
def delete_plugin(plugin_id: str, request: Request, user: dict = Depends(require_user)):
    _require_admin(user)
    plugin = _plugin_or_404(plugin_id)
    installs = db.count("integrations", {"plugin_id": plugin_id})
    if installs:
        raise HTTPException(400, f"{installs} integration(s) still use this plugin — "
                                 "disconnect them first")
    db.delete("plugins", {"id": plugin_id})
    core.audit("plugin.deleted", user=user, resource_type="plugin", resource_id=plugin_id,
               changes={"name": plugin.get("name", "")}, category="integration",
               request=request)
    return {"deleted": plugin_id, "name": plugin.get("name", "")}


@router.post("/api/plugins/{plugin_id}/execute")
def execute_plugin(plugin_id: str, body: ExecuteIn, user: dict = Depends(require_user)):
    """The plugin execution contract: validate the hook, run the built-in type handler.

    Deterministic and entirely local — executing a plugin never performs a network call.
    """
    plugin = _plugin_or_404(plugin_id)
    hook = body.hook.strip()
    declared = [str(h) for h in (plugin.get("hooks") or [])]
    if hook not in declared:
        raise HTTPException(422, f"hook '{hook}' is not declared by {plugin.get('name')} — "
                                 f"declared hooks: {', '.join(declared) or 'none'}")

    integration_id = body.integration_id.strip()
    if integration_id:
        row = db.find_one("integrations", {"id": integration_id})
        if not row:
            raise HTTPException(404, "integration not found")
        core.assert_role(user, row.get("project_id", ""), "viewer")

    if not plugin.get("enabled", True):
        output, status = f"{plugin.get('name')} is disabled — nothing was dispatched", "skipped"
    else:
        output, status = TYPE_HANDLERS.get(plugin.get("type", ""), ("handled", "success"))

    record = db.insert("plugin_executions", {
        "plugin_id": plugin_id,
        "integration_id": integration_id,
        "hook": hook,
        "payload_summary": _summarize(body.payload),
        "status": status,
        "output": output,
        "duration_ms": _stable_int(plugin_id, hook, low=18, high=420),
        "executed_at": core.now(),
        "executed_by": user["id"],
        "created_at": core.iso(),
    })
    return {"status": status, "output": output, "execution_id": record["id"], "hook": hook,
            "duration_ms": record["duration_ms"],
            "plugin": {"id": plugin_id, "name": plugin.get("name", ""),
                       "type": plugin.get("type", "")}}


@router.get("/api/plugins/{plugin_id}/executions")
def plugin_executions(plugin_id: str, limit: int = 50, user: dict = Depends(require_user)):
    _plugin_or_404(plugin_id)
    return db.find("plugin_executions", {"plugin_id": plugin_id},
                   sort=("executed_at", -1), limit=max(1, min(500, limit)))


# ================================================================ integrations
# Literal paths first — `/{integration_id}` must not swallow /status or /setup-wizard.

@router.get("/api/integrations/status")
def integrations_status(project_id: str = Query(default=""),
                        user: dict = Depends(require_user)):
    """Compact dashboard summary of connection health."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = db.find("integrations", {"project_id": project_id},
                       sort=("created_at", -1), limit=500)
    else:
        visible = _visible_project_ids(user)
        rows = [r for r in db.find("integrations", sort=("created_at", -1), limit=1000)
                if r.get("project_id") in visible]

    summary = [{
        "id": r["id"],
        "name": r.get("name", ""),
        "type": r.get("type", ""),
        "status": r.get("status", "pending"),
        "enabled": bool(r.get("enabled", True)),
        "last_sync_at": r.get("last_sync_at"),
        "last_sync_status": r.get("last_sync_status"),
        "error": r.get("last_error", ""),
    } for r in rows]
    syncs = [r["last_sync_at"] for r in summary if r["last_sync_at"]]
    return {
        "integrations": summary,
        "total": len(summary),
        "connected": sum(1 for r in summary if r["status"] == "connected"),
        "errored": sum(1 for r in summary if r["status"] == "error"),
        "pending": sum(1 for r in summary if r["status"] == "pending"),
        "disconnected": sum(1 for r in summary if r["status"] == "disconnected"),
        "last_sync_at": max(syncs) if syncs else None,
    }


@router.get("/api/integrations/setup-wizard")
def setup_wizard():
    """Step catalogue for the connect-an-integration wizard, rendered by the frontend."""
    return {
        "steps": [
            {
                "key": "select_tool",
                "title": "Select a tool",
                "description": "Pick the plugin you want to connect to this project.",
                "fields": [
                    {"name": "project_id", "label": "Project", "type": "select",
                     "required": True, "source": "/api/projects"},
                    {"name": "plugin_id", "label": "Plugin", "type": "select",
                     "required": True, "source": "/api/plugins"},
                ],
            },
            {
                "key": "authenticate",
                "title": "Authenticate",
                "description": "Choose how CloudLaunch should talk to the tool.",
                "fields": [
                    {"name": "auth_method", "label": "Authentication method",
                     "type": "select", "required": True, "options": list(AUTH_METHODS)},
                    {"name": "account", "label": "Account or workspace", "type": "text",
                     "required": False, "placeholder": "acme-inc"},
                ],
            },
            {
                "key": "configure",
                "title": "Configure",
                "description": "Fill in the fields the plugin declares in its config schema.",
                "fields": [
                    {"name": "config", "label": "Plugin configuration", "type": "schema",
                     "required": True, "source": "/api/plugins/{plugin_id}"},
                ],
            },
            {
                "key": "verify",
                "title": "Verify",
                "description": "Run a connection test and a first sync before finishing.",
                "fields": [
                    {"name": "run_test", "label": "Run connection test", "type": "boolean",
                     "required": False, "default": True},
                    {"name": "run_sync", "label": "Run a first sync", "type": "boolean",
                     "required": False, "default": True},
                ],
            },
        ],
        "endpoints": {
            "plugins": "/api/plugins",
            "create": "/api/integrations",
            "configure": "/api/integrations/{integration_id}/configure",
            "test": "/api/integrations/{integration_id}/test",
            "sync": "/api/integrations/{integration_id}/sync",
        },
    }


@router.post("/api/integrations/webhooks/{integration_id}", status_code=202)
def receive_webhook(integration_id: str, request: Request, payload: Any = Body(default=None)):
    """Inbound delivery endpoint for third-party tools.

    Deliberately unauthenticated and deliberately forgiving: an unknown integration is
    acknowledged with `received: false` instead of a 5xx, so a stale webhook still
    configured in GitHub or Slack never turns into an error storm.
    """
    body = payload if isinstance(payload, dict) else {"body": payload}
    row = db.find_one("integrations", {"id": integration_id})
    if not row:
        return {"received": False,
                "reason": "unknown integration — this webhook is no longer registered "
                          "with CloudLaunch",
                "integration_id": integration_id}

    event = str(body.get("event") or body.get("type") or body.get("action")
                or request.headers.get("x-event-name") or "webhook.delivery")
    delivery = db.insert("integration_webhook_events", {
        "integration_id": integration_id,
        "project_id": row.get("project_id", ""),
        "source": row.get("type", ""),
        "event": event,
        "payload_summary": _summarize(body),
        "delivery_id": request.headers.get("x-delivery-id")
        or str(_stable_int(integration_id, event, low=100000, high=999999)),
        "received_at": core.now(),
        "created_at": core.iso(),
    })
    db.update("integrations", {"id": integration_id}, {
        "last_sync_at": core.iso(),
        "last_sync_status": "success",
        "last_error": "",
        "sync_count": int(row.get("sync_count", 0)) + 1,
        "status": row.get("status") if row.get("status") == "disconnected" else "connected",
    })
    db.insert("integration_sync_logs", {
        "integration_id": integration_id,
        "project_id": row.get("project_id", ""),
        "status": "success",
        "detail": f"inbound webhook '{event}' accepted",
        "items_synced": 1,
        "error": "",
        "timestamp": core.now(),
        "created_at": core.iso(),
    })
    return {"received": True, "event": event, "delivery": delivery["id"],
            "integration_id": integration_id}


@router.get("/api/integrations")
def list_integrations(project_id: str = Query(default=""), type: str = Query(default=""),
                      status: str = Query(default=""), user: dict = Depends(require_user)):
    """The caller's integrations, enriched with their plugin metadata."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = db.find("integrations", {"project_id": project_id},
                       sort=("created_at", -1), limit=500)
    else:
        visible = _visible_project_ids(user)
        rows = [r for r in db.find("integrations", sort=("created_at", -1), limit=1000)
                if r.get("project_id") in visible]
    if type:
        rows = [r for r in rows if r.get("type") == type.strip().lower()]
    if status:
        rows = [r for r in rows if r.get("status") == status.strip().lower()]
    plugins = {p["id"]: p for p in db.find("plugins", limit=500)}
    return [_integration_view(r, plugins.get(r.get("plugin_id", ""))) for r in rows]


@router.post("/api/integrations")
def create_integration(body: IntegrationIn, request: Request,
                       user: dict = Depends(require_user)):
    """Connect a plugin to a project — requires editor/deployer or above."""
    core.assert_role(user, body.project_id, "editor")
    plugin = _plugin_or_404(body.plugin_id)
    if not plugin.get("enabled", True):
        raise HTTPException(400, f"{plugin.get('name')} is disabled in the plugin registry")

    auth_method = (body.auth_method or "api_key").strip().lower()
    if auth_method not in AUTH_METHODS:
        raise HTTPException(422, f"unknown auth_method '{body.auth_method}' — choose one of "
                                 f"{', '.join(AUTH_METHODS)}")
    config = _validate_config(plugin, body.config)
    name = (body.name or plugin.get("name", "Integration")).strip()

    row = db.insert("integrations", {
        "project_id": body.project_id,
        "plugin_id": plugin["id"],
        "name": name,
        "type": plugin.get("type", ""),
        "status": "connected",
        "enabled": True,
        "config": config,
        "auth_method": auth_method,
        "account": body.account.strip() or str(config.get("repository")
                                               or config.get("workspace") or ""),
        "last_sync_at": None,
        "last_sync_status": None,
        "last_error": "",
        "sync_count": 0,
        "created_by": user["id"],
        "created_at": core.now(),
    })
    db.update("plugins", {"id": plugin["id"]},
              {"install_count": int(plugin.get("install_count", 0)) + 1})
    core.audit("integration.connected", user=user, resource_type="integration",
               resource_id=row["id"], project_id=body.project_id,
               changes={"plugin": plugin.get("name", ""), "auth_method": auth_method},
               category="integration", request=request)
    core.notify(user["id"], type="integration", severity="success",
                title=f"{name} connected",
                message=f"{plugin.get('name')} is now wired into your project.",
                meta={"integration_id": row["id"], "project_id": body.project_id})
    return _integration_view(row, plugin)


@router.get("/api/integrations/{integration_id}")
def get_integration(integration_id: str, user: dict = Depends(require_user)):
    row = _readable_integration(integration_id, user)
    view = _integration_view(row)
    view["recent_logs"] = db.find("integration_sync_logs", {"integration_id": integration_id},
                                  sort=("timestamp", -1), limit=5)
    return view


@router.put("/api/integrations/{integration_id}")
def update_integration(integration_id: str, body: IntegrationUpdateIn, request: Request,
                       user: dict = Depends(require_user)):
    """Reconfigure a connected integration (editor/deployer or above)."""
    row = _readable_integration(integration_id, user, "editor")
    plugin = db.find_one("plugins", {"id": row.get("plugin_id", "")}) or {}
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(422, "supply at least one field to update")
    if "config" in changes:
        changes["config"] = _validate_config(plugin, changes["config"])
    if "auth_method" in changes:
        changes["auth_method"] = str(changes["auth_method"]).strip().lower()
        if changes["auth_method"] not in AUTH_METHODS:
            raise HTTPException(422, "unknown auth_method — choose one of "
                                     f"{', '.join(AUTH_METHODS)}")
    if "status" in changes:
        changes["status"] = str(changes["status"]).strip().lower()
        if changes["status"] not in INTEGRATION_STATUSES:
            raise HTTPException(422, "unknown status — choose one of "
                                     f"{', '.join(INTEGRATION_STATUSES)}")
    changes["updated_at"] = core.now()
    db.update("integrations", {"id": integration_id}, changes)
    core.audit("integration.updated", user=user, resource_type="integration",
               resource_id=integration_id, project_id=row.get("project_id", ""),
               changes={k: v for k, v in changes.items() if k != "config"},
               category="integration", request=request)
    return _integration_view(db.find_one("integrations", {"id": integration_id}) or row, plugin)


@router.delete("/api/integrations/{integration_id}")
def delete_integration(integration_id: str, request: Request,
                       user: dict = Depends(require_user)):
    """Disconnect an integration — destructive, so project admin is required."""
    row = _readable_integration(integration_id, user, "admin")
    db.delete("integrations", {"id": integration_id})
    logs = db.delete("integration_sync_logs", {"integration_id": integration_id})
    plugin = db.find_one("plugins", {"id": row.get("plugin_id", "")})
    if plugin:
        db.update("plugins", {"id": plugin["id"]},
                  {"install_count": max(0, int(plugin.get("install_count", 1)) - 1)})
    core.audit("integration.disconnected", user=user, resource_type="integration",
               resource_id=integration_id, project_id=row.get("project_id", ""),
               changes={"name": row.get("name", ""), "logs_removed": logs},
               category="integration", request=request)
    return {"deleted": integration_id, "name": row.get("name", ""), "logs_removed": logs}


@router.post("/api/integrations/{integration_id}/configure")
def configure_integration(integration_id: str, body: ConfigureIn, request: Request,
                          user: dict = Depends(require_user)):
    """Alias of PUT used by the settings screen — same validation, config only."""
    row = _readable_integration(integration_id, user, "editor")
    plugin = db.find_one("plugins", {"id": row.get("plugin_id", "")}) or {}
    config = _validate_config(plugin, body.config)
    db.update("integrations", {"id": integration_id},
              {"config": config, "status": "connected", "last_error": "",
               "updated_at": core.now()})
    core.audit("integration.configured", user=user, resource_type="integration",
               resource_id=integration_id, project_id=row.get("project_id", ""),
               changes={"fields": sorted(config.keys())}, category="integration",
               request=request)
    return _integration_view(db.find_one("integrations", {"id": integration_id}) or row, plugin)


@router.post("/api/integrations/{integration_id}/toggle")
def toggle_integration(integration_id: str, body: ToggleIn, request: Request,
                       user: dict = Depends(require_user)):
    row = _readable_integration(integration_id, user, "editor")
    enabled = bool(body.enabled)
    db.update("integrations", {"id": integration_id}, {
        "enabled": enabled,
        "status": "connected" if enabled else "disconnected",
        "updated_at": core.now(),
    })
    core.audit("integration.toggled", user=user, resource_type="integration",
               resource_id=integration_id, project_id=row.get("project_id", ""),
               changes={"enabled": enabled}, category="integration", request=request)
    return _integration_view(db.find_one("integrations", {"id": integration_id}) or row)


@router.post("/api/integrations/{integration_id}/sync")
def sync_integration(integration_id: str, request: Request,
                     user: dict = Depends(require_user)):
    """Run one deterministic sync pass and record it in the sync log."""
    row = _readable_integration(integration_id, user, "editor")
    result = _run_sync(row, actor_id=user["id"])
    core.audit("integration.synced", user=user, resource_type="integration",
               resource_id=integration_id, project_id=row.get("project_id", ""),
               changes={"status": result["status"], "items_synced": result["items_synced"]},
               category="integration", request=request)
    return result


@router.post("/api/integrations/{integration_id}/test")
def test_integration(integration_id: str, user: dict = Depends(require_user)):
    """Connection test — deterministic, offline, and honest about missing config."""
    row = _readable_integration(integration_id, user)
    plugin = db.find_one("plugins", {"id": row.get("plugin_id", "")}) or {}
    missing = [str(f.get("name")) for f in _schema_fields(plugin)
               if f.get("required") and not (row.get("config") or {}).get(str(f.get("name")))]
    latency = _stable_int(integration_id, "test", low=24, high=310)

    if BROKEN_MARKER in (row.get("name") or "").lower():
        ok, message = False, "endpoint returned 502 Bad Gateway — check the webhook URL"
    elif missing:
        ok, message = False, f"configuration incomplete: {', '.join(missing)}"
    elif not row.get("enabled", True):
        ok, message = False, "integration is disabled — enable it before testing"
    else:
        ok = True
        message = (f"{plugin.get('name', 'Integration')} responded over "
                   f"{row.get('auth_method', 'api_key')}")

    checked_at = core.iso()
    db.update("integrations", {"id": integration_id}, {
        "last_test_at": checked_at,
        "last_test_ok": ok,
        "last_error": "" if ok else message,
        "status": row.get("status", "pending") if ok else "error",
    })
    return {"ok": ok, "latency_ms": latency, "message": message, "checked_at": checked_at,
            "integration_id": integration_id}


@router.get("/api/integrations/{integration_id}/logs")
def integration_logs(integration_id: str, limit: int = 50,
                     user: dict = Depends(require_user)):
    """Sync history for one integration, newest first."""
    _readable_integration(integration_id, user)
    return db.find("integration_sync_logs", {"integration_id": integration_id},
                   sort=("timestamp", -1), limit=max(1, min(500, limit)))


# ================================================================ sync engine

def _run_sync(row: dict, actor_id: str = "", ts: int | None = None) -> dict:
    """One sync pass. Failure is simulated deterministically for "broken" integrations."""
    ts = core.now() if ts is None else ts
    integration_id = row["id"]
    name = row.get("name", "")
    failed = BROKEN_MARKER in name.lower()
    items = 0 if failed else _stable_int(integration_id, ts, low=1, high=48)

    if failed:
        status = "failure"
        error = ("webhook endpoint unreachable (502) — CloudLaunch could not deliver the "
                 "last batch")
        detail = "sync aborted after 3 retries"
    else:
        status, error = "success", ""
        detail = f"synced {items} item(s) from {row.get('type') or 'integration'}"

    db.insert("integration_sync_logs", {
        "integration_id": integration_id,
        "project_id": row.get("project_id", ""),
        "status": status,
        "detail": detail,
        "items_synced": items,
        "error": error,
        "timestamp": ts,
        "created_at": core.iso(ts),
    })
    sync_count = int(row.get("sync_count", 0)) + 1
    db.update("integrations", {"id": integration_id}, {
        "last_sync_at": core.iso(ts),
        "last_sync_status": status,
        "last_error": error,
        "status": "error" if failed else ("connected" if row.get("enabled", True)
                                          else "disconnected"),
        "sync_count": sync_count,
    })
    if failed and actor_id:
        core.notify(actor_id, type="integration", severity="error",
                    title=f"{name} sync failed", message=error,
                    meta={"integration_id": integration_id,
                          "project_id": row.get("project_id", "")})
    return {
        "integration_id": integration_id,
        "status": status,
        "items_synced": items,
        "detail": detail,
        "error": error,
        "synced_at": core.iso(ts),
        "sync_count": sync_count,
    }


# ================================================================ seed data

PLUGINS = [
    {
        "id": "plg-github-actions", "name": "GitHub Actions", "slug": "github-actions",
        "type": "ci_cd", "version": "2.6.0", "vendor": "GitHub", "logo": "github",
        "verified": True, "install_count": 1840,
        "description": "Trigger a workflow on every CloudLaunch deploy and stream the job "
                       "status back into the deployment timeline.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/github-actions",
        "config_schema": {"fields": [
            {"name": "repository", "label": "Repository", "type": "text", "required": True,
             "placeholder": "acme/aurora-api"},
            {"name": "workflow", "label": "Workflow file", "type": "text", "required": True,
             "placeholder": "deploy.yml"},
            {"name": "ref", "label": "Git ref", "type": "text", "required": False,
             "placeholder": "main"},
            {"name": "token", "label": "Personal access token", "type": "password",
             "required": True},
        ]},
    },
    {
        "id": "plg-gitlab-ci", "name": "GitLab CI", "slug": "gitlab-ci", "type": "ci_cd",
        "version": "1.9.3", "vendor": "GitLab", "logo": "gitlab", "verified": True,
        "install_count": 720,
        "description": "Kick off a GitLab pipeline from CloudLaunch and mirror job results "
                       "into the build log.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/gitlab-ci",
        "config_schema": {"fields": [
            {"name": "project_path", "label": "Project path", "type": "text",
             "required": True, "placeholder": "acme/relay-worker"},
            {"name": "trigger_token", "label": "Pipeline trigger token", "type": "password",
             "required": True},
            {"name": "ref", "label": "Git ref", "type": "text", "required": False,
             "placeholder": "develop"},
        ]},
    },
    {
        "id": "plg-docker-hub", "name": "Docker Hub", "slug": "docker-hub", "type": "ci_cd",
        "version": "1.3.1", "vendor": "Docker", "logo": "docker", "verified": True,
        "install_count": 615,
        "description": "Push the image built by a deploy to Docker Hub, tagged with the "
                       "commit sha.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/docker-hub",
        "config_schema": {"fields": [
            {"name": "namespace", "label": "Namespace", "type": "text", "required": True,
             "placeholder": "acme"},
            {"name": "image", "label": "Image name", "type": "text", "required": True,
             "placeholder": "aurora-api"},
            {"name": "access_token", "label": "Access token", "type": "password",
             "required": True},
            {"name": "push_latest", "label": "Also tag :latest", "type": "boolean",
             "required": False},
        ]},
    },
    {
        "id": "plg-vscode", "name": "VS Code", "slug": "vscode", "type": "ide",
        "version": "1.4.2", "vendor": "Microsoft", "logo": "vscode", "verified": True,
        "install_count": 2410,
        "description": "Deploy, tail logs and edit environment variables without leaving "
                       "the editor.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/vscode",
        "config_schema": {"fields": [
            {"name": "workspace", "label": "Workspace folder", "type": "text",
             "required": True, "placeholder": "~/code/aurora-api"},
            {"name": "default_environment", "label": "Default environment", "type": "select",
             "required": True, "options": ["development", "staging", "production"]},
            {"name": "auto_sync", "label": "Re-sync on window focus", "type": "boolean",
             "required": False},
        ]},
    },
    {
        "id": "plg-jetbrains", "name": "JetBrains IDEs", "slug": "jetbrains", "type": "ide",
        "version": "0.9.6", "vendor": "JetBrains", "logo": "jetbrains", "verified": True,
        "install_count": 940,
        "description": "IntelliJ-platform plugin that mirrors CloudLaunch environments as "
                       "run configurations.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/jetbrains",
        "config_schema": {"fields": [
            {"name": "workspace", "label": "Project root", "type": "text", "required": True},
            {"name": "default_environment", "label": "Default environment", "type": "select",
             "required": True, "options": ["development", "staging", "production"]},
        ]},
    },
    {
        "id": "plg-neovim", "name": "Neovim", "slug": "neovim", "type": "ide",
        "version": "0.4.1", "vendor": "cloudlaunch.nvim", "logo": "neovim",
        "verified": False, "install_count": 310,
        "description": "Lua plugin with a statusline deploy indicator and "
                       ":CloudLaunchDeploy.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/neovim",
        "config_schema": {"fields": [
            {"name": "token_path", "label": "Token file", "type": "text", "required": True,
             "placeholder": "~/.config/cloudlaunch/token"},
            {"name": "statusline", "label": "Show deploy status in statusline",
             "type": "boolean", "required": False},
        ]},
    },
    {
        "id": "plg-sentry", "name": "Sentry", "slug": "sentry", "type": "monitoring",
        "version": "3.2.0", "vendor": "Sentry", "logo": "sentry", "verified": True,
        "install_count": 1580,
        "description": "Create a Sentry release per deploy and link errors back to the "
                       "commit that shipped them.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/sentry",
        "config_schema": {"fields": [
            {"name": "organization", "label": "Organisation slug", "type": "text",
             "required": True, "placeholder": "acme"},
            {"name": "project", "label": "Sentry project", "type": "text", "required": True},
            {"name": "auth_token", "label": "Auth token", "type": "password",
             "required": True},
            {"name": "environment", "label": "Environment", "type": "select",
             "required": False, "options": ["development", "staging", "production"]},
        ]},
    },
    {
        "id": "plg-datadog", "name": "Datadog", "slug": "datadog", "type": "monitoring",
        "version": "2.1.4", "vendor": "Datadog", "logo": "datadog", "verified": True,
        "install_count": 690,
        "description": "Ship deployment markers, build metrics and container logs into "
                       "Datadog dashboards.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/datadog",
        "config_schema": {"fields": [
            {"name": "site", "label": "Datadog site", "type": "select", "required": True,
             "options": ["datadoghq.com", "datadoghq.eu", "us3.datadoghq.com"]},
            {"name": "api_key", "label": "API key", "type": "password", "required": True},
            {"name": "service", "label": "Service name", "type": "text", "required": False},
        ]},
    },
    {
        "id": "plg-slack", "name": "Slack", "slug": "slack", "type": "chatops",
        "version": "4.0.1", "vendor": "Slack", "logo": "slack", "verified": True,
        "install_count": 2130,
        "description": "Post deploy started / succeeded / failed messages into a channel, "
                       "with a one-click rollback button.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/slack",
        "config_schema": {"fields": [
            {"name": "webhook_url", "label": "Incoming webhook URL", "type": "url",
             "required": True, "placeholder": "https://hooks.slack.com/services/..."},
            {"name": "channel", "label": "Channel", "type": "text", "required": True,
             "placeholder": "#deploys"},
            {"name": "notify_on", "label": "Notify on", "type": "select", "required": False,
             "options": ["all", "failures", "successes"]},
        ]},
    },
    {
        "id": "plg-discord", "name": "Discord", "slug": "discord", "type": "chatops",
        "version": "1.6.0", "vendor": "Discord", "logo": "discord", "verified": True,
        "install_count": 880,
        "description": "Deployment embeds in your community or team server — the indie "
                       "default.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/discord",
        "config_schema": {"fields": [
            {"name": "webhook_url", "label": "Webhook URL", "type": "url", "required": True},
            {"name": "username", "label": "Bot display name", "type": "text",
             "required": False, "placeholder": "CloudLaunch"},
        ]},
    },
    {
        "id": "plg-linear", "name": "Linear", "slug": "linear", "type": "chatops",
        "version": "1.2.2", "vendor": "Linear", "logo": "linear", "verified": True,
        "install_count": 540,
        "description": "Move issues to Done when the commit that closes them reaches "
                       "production.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/linear",
        "config_schema": {"fields": [
            {"name": "team_key", "label": "Team key", "type": "text", "required": True,
             "placeholder": "ENG"},
            {"name": "api_key", "label": "API key", "type": "password", "required": True},
            {"name": "target_state", "label": "State on deploy", "type": "select",
             "required": False, "options": ["Done", "In Review", "Deployed"]},
        ]},
    },
    {
        "id": "plg-snyk", "name": "Snyk", "slug": "snyk", "type": "security",
        "version": "2.4.0", "vendor": "Snyk", "logo": "snyk", "verified": True,
        "install_count": 470,
        "description": "Run a dependency and container scan before a production deploy is "
                       "promoted.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/snyk",
        "config_schema": {"fields": [
            {"name": "org_id", "label": "Snyk organisation id", "type": "text",
             "required": True},
            {"name": "api_token", "label": "API token", "type": "password",
             "required": True},
            {"name": "fail_on", "label": "Block deploy on", "type": "select",
             "required": False, "options": ["critical", "high", "medium", "never"]},
        ]},
    },
    {
        "id": "plg-github-repos", "name": "GitHub Repositories", "slug": "github-repos",
        "type": "vcs", "version": "3.0.0", "vendor": "GitHub", "logo": "github",
        "verified": True, "install_count": 2640,
        "description": "Import repositories, watch branches and auto-deploy on push.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/github",
        "config_schema": {"fields": [
            {"name": "repository", "label": "Repository", "type": "text", "required": True,
             "placeholder": "acme/inkwell-web"},
            {"name": "branch", "label": "Branch to watch", "type": "text", "required": True,
             "placeholder": "main"},
            {"name": "auto_deploy", "label": "Deploy on push", "type": "boolean",
             "required": False},
        ]},
    },
    {
        "id": "plg-bitbucket", "name": "Bitbucket", "slug": "bitbucket", "type": "vcs",
        "version": "1.1.0", "vendor": "Atlassian", "logo": "bitbucket", "verified": False,
        "install_count": 190,
        "description": "Connect Bitbucket Cloud repositories and deploy on merge.",
        "docs_url": "https://docs.cloudlaunch.dev/plugins/bitbucket",
        "config_schema": {"fields": [
            {"name": "workspace", "label": "Workspace", "type": "text", "required": True},
            {"name": "repository", "label": "Repository slug", "type": "text",
             "required": True},
            {"name": "app_password", "label": "App password", "type": "password",
             "required": True},
        ]},
    },
]

# (id, demo project index, plugin id, name, status, auth_method, account, config)
SEED_INTEGRATIONS = [
    ("intg-aurora-actions", 0, "plg-github-actions", "GitHub Actions · aurora-api",
     "connected", "oauth", "demo",
     {"repository": "demo/aurora-api", "workflow": "deploy.yml", "ref": "main",
      "token": "ghp_seeded_placeholder"}),
    ("intg-aurora-slack", 0, "plg-slack", "Slack · #deploys", "connected", "webhook",
     "cloudlaunch-demo",
     {"webhook_url": "https://hooks.slack.com/services/T000/B000/seeded",
      "channel": "#deploys", "notify_on": "all"}),
    ("intg-aurora-sentry", 0, "plg-sentry", "Sentry · aurora-api", "connected", "api_key",
     "demo",
     {"organization": "demo", "project": "aurora-api", "auth_token": "sntrys_seeded",
      "environment": "production"}),
    ("intg-inkwell-github", 1, "plg-github-repos", "GitHub · inkwell-web", "connected",
     "oauth", "demo",
     {"repository": "demo/inkwell-web", "branch": "main", "auto_deploy": True}),
    ("intg-inkwell-datadog", 1, "plg-datadog", "Datadog · inkwell-web", "pending",
     "api_key", "demo",
     {"site": "datadoghq.eu", "api_key": "dd_seeded_placeholder", "service": "inkwell-web"}),
    ("intg-inkwell-broken", 1, "plg-discord", "Discord broken-webhook", "error", "webhook",
     "inkwell-community",
     {"webhook_url": "https://discord.com/api/webhooks/000/seeded-broken",
      "username": "CloudLaunch"}),
    ("intg-relay-gitlab", 2, "plg-gitlab-ci", "GitLab CI · relay-worker", "connected",
     "api_key", "demo",
     {"project_path": "demo/relay-worker", "trigger_token": "glpt_seeded",
      "ref": "develop"}),
    ("intg-relay-snyk", 2, "plg-snyk", "Snyk · relay-worker", "connected", "api_key",
     "demo",
     {"org_id": "demo-org", "api_token": "snyk_seeded", "fail_on": "high"}),
]

DAY = 24 * 3600


def _seed_plugins() -> None:
    for spec in PLUGINS:
        if db.find_one("plugins", {"id": spec["id"]}):
            continue
        db.insert("plugins", {**spec, "hooks": list(TYPE_HOOKS.get(spec["type"], [])),
                              "enabled": True, "created_at": core.now()})


def _seed_integrations() -> None:
    demo = core.demo_user()
    if not demo:
        return
    now = core.now()
    for index, spec in enumerate(SEED_INTEGRATIONS):
        iid, proj_idx, plugin_id, name, status, auth_method, account, config = spec
        if db.find_one("integrations", {"id": iid}):
            continue
        project_id = core.DEMO_PROJECTS[proj_idx]
        if not db.find_one("projects", {"id": project_id}):
            continue
        plugin = db.find_one("plugins", {"id": plugin_id}) or {}
        db.insert("integrations", {
            "id": iid,
            "project_id": project_id,
            "plugin_id": plugin_id,
            "name": name,
            "type": plugin.get("type", ""),
            "status": status,
            "enabled": status != "disconnected",
            "config": config,
            "auth_method": auth_method,
            "account": account,
            "last_sync_at": None,
            "last_sync_status": None,
            "last_error": "",
            "sync_count": 0,
            "created_by": demo["id"],
            "created_at": now - (10 - index) * DAY,
        })


def _seed_history() -> None:
    """Ten days of sync logs + plugin executions so every history panel has content."""
    now = core.now()
    if db.count("integration_sync_logs") == 0:
        for spec in SEED_INTEGRATIONS:
            iid = spec[0]
            row = db.find_one("integrations", {"id": iid})
            # a "pending" integration has never synced — that is exactly what makes it pending
            if not row or row.get("status") == "pending":
                continue
            for day in range(9, -1, -1):
                row = db.find_one("integrations", {"id": iid}) or row
                _run_sync(row, ts=now - day * DAY - _stable_int(iid, day, low=0, high=7200))

    if db.count("plugin_executions") == 0:
        for spec in SEED_INTEGRATIONS:
            iid, _proj_idx, plugin_id = spec[0], spec[1], spec[2]
            row = db.find_one("integrations", {"id": iid})
            plugin = db.find_one("plugins", {"id": plugin_id})
            if not row or not plugin or not plugin.get("hooks"):
                continue
            hooks = plugin["hooks"]
            output, status = TYPE_HANDLERS.get(plugin.get("type", ""), ("handled", "success"))
            for step in range(3):
                hook = hooks[step % len(hooks)]
                ts = now - (step * 3 + 1) * DAY
                db.insert("plugin_executions", {
                    "plugin_id": plugin_id,
                    "integration_id": iid,
                    "hook": hook,
                    "payload_summary": "3 field(s): deployment_id, project_id, status",
                    "status": status,
                    "output": output,
                    "duration_ms": _stable_int(plugin_id, hook, step, low=18, high=420),
                    "executed_at": ts,
                    "executed_by": row.get("created_by", ""),
                    "created_at": core.iso(ts),
                })


def seed() -> None:
    """Idempotent boot seeding — guarded per row so reboots never duplicate history."""
    _seed_plugins()
    _seed_integrations()
    _seed_history()
