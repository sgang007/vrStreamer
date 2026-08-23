"""Integrated Audit & Compliance Logs — one read/export surface over every trail.

`core.audit()` is the only writer of `audit_logs`; this module is the only reader. On top
of it sit the two other append-only trails the product keeps — `auth_events` (owned by
`app.routes.access`) and `deployment_events` (written through `core.log_event`) — plus a
merged activity timeline that normalises all three into a single chronological feed.

The SLA monitor lives here too: thresholds are evaluated against the *same* aggregation
functions the assurance dashboard renders (`app.routes.analytics`), so a breach row can
never disagree with the chart a developer is looking at.

Collections owned here
    sla_thresholds  {id, name, metric, target, comparator, window_hours, enabled, severity,
                     aggregate, description, updated_at}
    sla_breaches    {id, threshold_id, threshold_name, metric, observed, target, severity,
                     project_id, detected_at, resolved, resolved_at, message}

Visibility rule for every log read: platform admins see everything, everyone else sees
rows for projects `core.visible_projects` returns plus rows they authored themselves.
"""

from __future__ import annotations

import csv
import io
import json
import random

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app import core, db
from app.auth import require_user
from app.routes import analytics

router = APIRouter(tags=["audit"])

MAX_ROWS = 100_000

# Threshold severity -> core.notify severity.
SEVERITY_TO_NOTIFICATION = {"critical": "error", "high": "error", "warning": "warning",
                            "medium": "warning", "low": "info", "info": "info"}

# Substrings that colour a timeline entry when no explicit status is available.
ERROR_MARKERS = ("fail", "error", "denied", "revoked", "deleted", "removed", "breach")
WARNING_MARKERS = ("rollback", "rolled_back", "warning", "degraded", "disabled", "expired",
                   "downgrade")
SUCCESS_MARKERS = ("created", "succeeded", "success", "completed", "connected", "invited",
                   "upgraded", "resolved", "signin", "deployed")


class ThresholdUpdateIn(BaseModel):
    target: float | None = None
    enabled: bool | None = None


# ================================================================ shared helpers

def _parse_time(value: str, field: str) -> int | None:
    """Accept unix seconds or an ISO-8601 date/datetime; 422 on anything else."""
    if not value or not str(value).strip():
        return None
    ts = analytics.as_timestamp(value)
    if ts is None:
        raise HTTPException(
            422, f"{field} must be unix seconds or an ISO-8601 date (got '{value}')")
    return ts


def _users_index() -> dict[str, dict]:
    return {u["id"]: u for u in db.find("users", limit=MAX_ROWS)}


def _projects_index() -> dict[str, dict]:
    return {p["id"]: p for p in db.find("projects", limit=MAX_ROWS)}


def _actor_name(users: dict[str, dict], row: dict) -> str:
    user = users.get(row.get("user_id", "")) or {}
    email = user.get("email") or row.get("actor_email") or ""
    return user.get("name") or (email.split("@")[0] if email else "system")


def _enrich(row: dict, users: dict[str, dict], projects: dict[str, dict]) -> dict:
    project = projects.get(row.get("project_id", "")) or {}
    return {
        **row,
        "actor_name": _actor_name(users, row),
        "project_name": project.get("name", ""),
    }


def _visible_ids(user: dict) -> set[str] | None:
    """Project ids the caller may read logs for — None means "everything"."""
    if core.is_platform_admin(user):
        return None
    return {p["id"] for p in core.visible_projects(user)}


def _can_read(row: dict, user: dict, allowed: set[str] | None) -> bool:
    if allowed is None:
        return True
    return row.get("project_id") in allowed or row.get("user_id") == user["id"]


def _matches_text(row: dict, needle: str) -> bool:
    haystack = " ".join(str(row.get(field, "")) for field in
                        ("action", "actor_email", "resource_type", "resource_id"))
    return needle in haystack.lower()


def _filter_logs(user: dict, *, project_id: str = "", user_id: str = "", action: str = "",
                 category: str = "", event_type: str = "", resource_type: str = "",
                 start: str = "", end: str = "", q: str = "") -> list[dict]:
    """The one filter implementation behind every audit-log read and export."""
    start_ts = _parse_time(start, "start")
    end_ts = _parse_time(end, "end")
    allowed = _visible_ids(user)
    needle = (q or "").strip().lower()
    action_key = (action or "").strip()
    event_key = (event_type or "").strip()

    rows = []
    for row in db.find("audit_logs", sort=("timestamp", -1), limit=MAX_ROWS):
        if not _can_read(row, user, allowed):
            continue
        if project_id and row.get("project_id") != project_id:
            continue
        if user_id and row.get("user_id") != user_id:
            continue
        if action_key and row.get("action") != action_key:
            continue
        # `event_type` is the UI's name for an action family ("deployment" matches
        # deployment.created, deployment.rolled_back, ...).
        if event_key and not str(row.get("action", "")).startswith(event_key):
            continue
        if category and row.get("category") != category:
            continue
        if resource_type and row.get("resource_type") != resource_type:
            continue
        timestamp = row.get("timestamp") or 0
        if start_ts is not None and timestamp < start_ts:
            continue
        if end_ts is not None and timestamp > end_ts:
            continue
        if needle and not _matches_text(row, needle):
            continue
        rows.append(row)

    rows.sort(key=lambda r: r.get("timestamp") or 0, reverse=True)
    users, projects = _users_index(), _projects_index()
    return [_enrich(row, users, projects) for row in rows]


# ================================================================ audit log reads

@router.get("/api/audit-logs")
def list_audit_logs(project_id: str = Query(default=""), user_id: str = Query(default=""),
                    action: str = Query(default=""), category: str = Query(default=""),
                    event_type: str = Query(default=""), resource_type: str = Query(default=""),
                    start: str = Query(default=""), end: str = Query(default=""),
                    q: str = Query(default=""), page: int = 1, page_size: int = 25,
                    user: dict = Depends(require_user)):
    """Filtered, paginated, newest-first audit trail scoped to what the caller may see."""
    rows = _filter_logs(user, project_id=project_id, user_id=user_id, action=action,
                        category=category, event_type=event_type, resource_type=resource_type,
                        start=start, end=end, q=q)
    return core.paginate(rows, page, page_size)


@router.get("/api/audit-logs/filters")
def audit_log_filters(user: dict = Depends(require_user)):
    """Dropdown options built from the rows this caller can actually see."""
    rows = _filter_logs(user)
    users_index, projects_index = _users_index(), _projects_index()

    actor_ids = {r.get("user_id", "") for r in rows if r.get("user_id")}
    project_ids = {r.get("project_id", "") for r in rows if r.get("project_id")}
    timestamps = [r.get("timestamp") or 0 for r in rows if r.get("timestamp")]
    return {
        "actions": sorted({r.get("action", "") for r in rows if r.get("action")}),
        "categories": sorted({r.get("category", "") for r in rows if r.get("category")}),
        "resource_types": sorted({r.get("resource_type", "") for r in rows
                                  if r.get("resource_type")}),
        "users": sorted(({"id": uid,
                          "email": (users_index.get(uid) or {}).get("email", ""),
                          "name": (users_index.get(uid) or {}).get("name", "")}
                         for uid in actor_ids), key=lambda u: u["email"]),
        "projects": sorted(({"id": pid,
                             "name": (projects_index.get(pid) or {}).get("name", pid)}
                            for pid in project_ids), key=lambda p: p["name"]),
        "date_range": {
            "earliest": core.iso(min(timestamps)) if timestamps else "",
            "latest": core.iso(max(timestamps)) if timestamps else "",
        },
        "total": len(rows),
    }


@router.get("/api/audit-logs/export")
def export_audit_logs(request: Request, format: str = Query(default="csv"),
                      project_id: str = Query(default=""), user_id: str = Query(default=""),
                      action: str = Query(default=""), category: str = Query(default=""),
                      event_type: str = Query(default=""),
                      resource_type: str = Query(default=""), start: str = Query(default=""),
                      end: str = Query(default=""), q: str = Query(default=""),
                      user: dict = Depends(require_user)):
    """Download the filtered trail as CSV or JSON — the export itself is audited."""
    fmt = (format or "csv").strip().lower()
    if fmt not in ("csv", "json"):
        raise HTTPException(422, f"unknown export format '{format}' — choose csv or json")

    rows = _filter_logs(user, project_id=project_id, user_id=user_id, action=action,
                        category=category, event_type=event_type, resource_type=resource_type,
                        start=start, end=end, q=q)
    stamp = core.now()
    filename = f"audit-logs-{stamp}.{fmt}"
    core.audit("audit_log.exported", user=user, resource_type="audit_log",
               resource_id=filename, project_id=project_id,
               changes={"format": fmt, "rows": len(rows), "filters": {
                   "project_id": project_id, "user_id": user_id, "action": action,
                   "category": category, "event_type": event_type,
                   "resource_type": resource_type, "start": start, "end": end, "q": q}},
               category="admin", request=request)
    headers = {"Content-Disposition": f"attachment; filename={filename}"}

    if fmt == "json":
        return Response(content=json.dumps(rows, indent=2, default=str),
                        media_type="application/json", headers=headers)

    columns = ["timestamp", "actor_email", "action", "category", "resource_type",
               "resource_id", "project_id", "ip_address", "changes"]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([
            core.iso(row.get("timestamp") or 0),
            row.get("actor_email", ""),
            row.get("action", ""),
            row.get("category", ""),
            row.get("resource_type", ""),
            row.get("resource_id", ""),
            row.get("project_id", ""),
            row.get("ip_address", ""),
            json.dumps(row.get("changes") or {}, sort_keys=True),
        ])
    return Response(content=buffer.getvalue(), media_type="text/csv", headers=headers)


@router.get("/api/audit-logs/{log_id}")
def get_audit_log(log_id: str, user: dict = Depends(require_user)):
    """One row with its full `changes` payload."""
    row = db.find_one("audit_logs", {"id": log_id})
    if not row:
        raise HTTPException(404, f"audit log '{log_id}' not found")
    if not _can_read(row, user, _visible_ids(user)):
        raise HTTPException(403, "this audit entry belongs to a project you cannot access")
    return _enrich(row, _users_index(), _projects_index())


@router.get("/api/projects/{project_id}/audit-logs")
def project_audit_logs(project_id: str, user_id: str = Query(default=""),
                       action: str = Query(default=""), category: str = Query(default=""),
                       event_type: str = Query(default=""),
                       resource_type: str = Query(default=""), start: str = Query(default=""),
                       end: str = Query(default=""), q: str = Query(default=""),
                       page: int = 1, page_size: int = 25,
                       user: dict = Depends(require_user)):
    """Per-project audit viewer — reading another team's trail requires project admin."""
    core.assert_role(user, project_id, "admin")
    rows = _filter_logs(user, project_id=project_id, user_id=user_id, action=action,
                        category=category, event_type=event_type, resource_type=resource_type,
                        start=start, end=end, q=q)
    payload = core.paginate(rows, page, page_size)
    payload["project_id"] = project_id
    return payload


# ================================================================ auth event log

@router.get("/api/auth-logs")
def list_auth_logs(user_id: str = Query(default=""), event_type: str = Query(default=""),
                   status: str = Query(default=""), provider: str = Query(default=""),
                   start: str = Query(default=""), end: str = Query(default=""),
                   q: str = Query(default=""), page: int = 1, page_size: int = 25,
                   user: dict = Depends(require_user)):
    """Read-only view over `auth_events` (sign-in, sign-out, failures, token refresh)."""
    if not core.is_platform_admin(user):
        raise HTTPException(403, "your role (member) cannot read authentication logs — "
                                 "platform admin required")
    start_ts = _parse_time(start, "start")
    end_ts = _parse_time(end, "end")
    needle = (q or "").strip().lower()
    users = _users_index()

    rows = []
    for row in db.find("auth_events", sort=("timestamp", -1), limit=MAX_ROWS):
        if user_id and row.get("user_id") != user_id:
            continue
        if event_type and row.get("event_type") != event_type.strip():
            continue
        if status and row.get("status") != status.strip():
            continue
        if provider and row.get("provider") != provider.strip():
            continue
        timestamp = row.get("timestamp") or 0
        if start_ts is not None and timestamp < start_ts:
            continue
        if end_ts is not None and timestamp > end_ts:
            continue
        actor = users.get(row.get("user_id", "")) or {}
        enriched = {
            **row,
            "actor_email": actor.get("email", "unknown"),
            "actor_name": actor.get("name") or actor.get("email", "unknown").split("@")[0],
        }
        if needle and needle not in " ".join(
                str(enriched.get(f, "")) for f in
                ("event_type", "actor_email", "provider", "ip_address", "status")).lower():
            continue
        rows.append(enriched)

    rows.sort(key=lambda r: r.get("timestamp") or 0, reverse=True)
    payload = core.paginate(rows, page, page_size)
    all_events = db.find("auth_events", limit=MAX_ROWS)
    payload["event_types"] = sorted({r.get("event_type", "") for r in all_events})
    payload["providers"] = sorted({r.get("provider", "") for r in all_events})
    return payload


# ================================================================ deployment events

@router.get("/api/deployment-events")
def list_deployment_events(project_id: str = Query(default=""),
                           deployment_id: str = Query(default=""),
                           event_type: str = Query(default=""),
                           page: int = 1, page_size: int = 25,
                           user: dict = Depends(require_user)):
    """Read-only paginated view over the deployment event stream."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
    allowed = _visible_ids(user)
    projects = _projects_index()

    rows = []
    for row in db.find("deployment_events", sort=("timestamp", -1), limit=MAX_ROWS):
        if allowed is not None and row.get("project_id") not in allowed \
                and row.get("user_id") != user["id"]:
            continue
        if project_id and row.get("project_id") != project_id:
            continue
        if deployment_id and row.get("deployment_id") != deployment_id:
            continue
        if event_type and row.get("event_type") != event_type.strip():
            continue
        timestamp = analytics.as_timestamp(row.get("timestamp")) or 0
        rows.append({
            **row,
            "timestamp": timestamp,
            "created_at": row.get("created_at") or (core.iso(timestamp) if timestamp else ""),
            "project_name": (projects.get(row.get("project_id", "")) or {}).get("name", ""),
        })

    rows.sort(key=lambda r: r.get("timestamp") or 0, reverse=True)
    return core.paginate(rows, page, page_size)


# ================================================================ merged timeline

def _tone(*signals: str) -> str:
    text = " ".join(str(s or "").lower() for s in signals)
    if any(marker in text for marker in ERROR_MARKERS):
        return "error"
    if any(marker in text for marker in WARNING_MARKERS):
        return "warning"
    if any(marker in text for marker in SUCCESS_MARKERS):
        return "success"
    return "info"


def _humanise(action: str) -> str:
    return action.replace(".", " ").replace("_", " ").strip().capitalize() or "Event"


@router.get("/api/activity-timeline")
def activity_timeline(project_id: str = Query(default=""),
                      deployment_id: str = Query(default=""),
                      limit: int = Query(default=50, ge=1, le=200),
                      user: dict = Depends(require_user)):
    """Audit trail + auth events + deployment events as one newest-first feed."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
    allowed = _visible_ids(user)
    users, projects = _users_index(), _projects_index()
    entries: list[dict] = []

    if not deployment_id:
        for row in _filter_logs(user, project_id=project_id):
            entries.append({
                "id": f"audit:{row.get('id', '')}",
                "source": "audit",
                "timestamp": row.get("timestamp") or 0,
                "title": _humanise(row.get("action", "")),
                "description": (f"{row.get('actor_email', 'system')} on "
                                f"{row.get('resource_type') or 'the workspace'}"
                                f"{' ' + row.get('resource_id') if row.get('resource_id') else ''}"
                                ).strip(),
                "tone": _tone(row.get("action", "")),
                "actor": row.get("actor_email", "system"),
                "category": row.get("category", "system"),
                "project_id": row.get("project_id", ""),
                "project_name": row.get("project_name", ""),
            })

    # Auth events carry no project, so they only appear on the unscoped feed.
    if not project_id and not deployment_id:
        for row in db.find("auth_events", sort=("timestamp", -1), limit=MAX_ROWS):
            if allowed is not None and row.get("user_id") != user["id"]:
                continue
            actor = users.get(row.get("user_id", "")) or {}
            email = actor.get("email", "unknown")
            entries.append({
                "id": f"auth:{row.get('id', '')}",
                "source": "auth",
                "timestamp": analytics.as_timestamp(row.get("timestamp")) or 0,
                "title": _humanise(row.get("event_type", "auth event")),
                "description": (f"{email} via {row.get('provider', 'password')} "
                                f"from {row.get('ip_address', 'unknown ip')}"),
                "tone": "error" if row.get("status") != "success"
                        else _tone(row.get("event_type", "")),
                "actor": email,
                "category": "authentication",
                "project_id": "",
                "project_name": "",
            })

    for row in db.find("deployment_events", sort=("timestamp", -1), limit=MAX_ROWS):
        if allowed is not None and row.get("project_id") not in allowed \
                and row.get("user_id") != user["id"]:
            continue
        if project_id and row.get("project_id") != project_id:
            continue
        if deployment_id and row.get("deployment_id") != deployment_id:
            continue
        actor = users.get(row.get("user_id", "")) or {}
        entries.append({
            "id": f"deployment:{row.get('id', '')}",
            "source": "deployment",
            "timestamp": analytics.as_timestamp(row.get("timestamp")) or 0,
            "title": _humanise(row.get("event_type", "deployment event")),
            "description": row.get("details") or (
                f"Deployment {row.get('deployment_id', '')} "
                f"{row.get('status') or row.get('event_type', '')}").strip(),
            "tone": _tone(row.get("status", ""), row.get("event_type", "")),
            "actor": actor.get("email", "system"),
            "category": "deployment",
            "project_id": row.get("project_id", ""),
            "project_name": (projects.get(row.get("project_id", "")) or {}).get("name", ""),
        })

    entries.sort(key=lambda e: e["timestamp"], reverse=True)
    trimmed = entries[:limit]
    return {
        "items": trimmed,
        "total": len(entries),
        "returned": len(trimmed),
        "sources": sorted({e["source"] for e in trimmed}),
        "generated_at": core.iso(),
    }


# ================================================================ SLA monitoring

def _threshold_observation(threshold: dict, project_ids: list[str] | None) -> float:
    """Measure a threshold's metric with the same functions the dashboard renders."""
    metric = threshold.get("metric", "")
    window = int(threshold.get("window_hours") or 24)
    if metric == "uptime":
        return analytics.uptime_percentage(project_ids, window)
    if metric == "deploy_duration":
        stats = analytics.deploy_duration_stats(project_ids, window)
        return stats["p95"] if threshold.get("aggregate") == "p95" else stats["avg"]
    if metric == "incident_response":
        return analytics.incident_response_minutes(project_ids, window)
    if metric == "error_rate":
        return analytics.error_rate(project_ids, window)
    return 0.0


def _is_healthy(observed: float, target: float, comparator: str) -> bool:
    return observed >= target if comparator == "gte" else observed <= target


def _breach_message(threshold: dict, observed: float) -> str:
    unit = {"uptime": "%", "error_rate": "%", "deploy_duration": "s",
            "incident_response": " min"}.get(threshold.get("metric", ""), "")
    direction = "below" if threshold.get("comparator") == "gte" else "above"
    return (f"{threshold.get('name', 'SLA threshold')} breached: observed {observed}{unit} is "
            f"{direction} the {threshold.get('target')}{unit} target over the last "
            f"{threshold.get('window_hours')}h.")


@router.get("/api/sla/thresholds")
def list_thresholds(user: dict = Depends(require_user)):
    rows = db.find("sla_thresholds", sort=("name", 1), limit=200)
    open_breaches = {b.get("threshold_id") for b in
                     db.find("sla_breaches", {"resolved": False}, limit=MAX_ROWS)}
    return [{**row, "breached": row.get("id") in open_breaches} for row in rows]


@router.put("/api/sla/thresholds/{threshold_id}")
def update_threshold(threshold_id: str, body: ThresholdUpdateIn, request: Request,
                     user: dict = Depends(require_user)):
    if not core.is_platform_admin(user):
        raise HTTPException(403, "your role (member) cannot change SLA thresholds — "
                                 "platform admin required")
    threshold = core.get_or_404("sla_thresholds", threshold_id, "sla threshold")
    changes: dict = {}
    if body.target is not None:
        if body.target < 0:
            raise HTTPException(422, "target must be zero or greater")
        changes["target"] = float(body.target)
    if body.enabled is not None:
        changes["enabled"] = bool(body.enabled)
    if not changes:
        raise HTTPException(422, "supply target and/or enabled")
    changes["updated_at"] = core.now()
    db.update("sla_thresholds", {"id": threshold_id}, changes)
    core.audit("sla_threshold.updated", user=user, resource_type="sla_threshold",
               resource_id=threshold_id,
               changes={"from": {"target": threshold.get("target"),
                                 "enabled": threshold.get("enabled")}, "to": changes},
               category="admin", request=request)
    return db.find_one("sla_thresholds", {"id": threshold_id}) or {**threshold, **changes}


@router.post("/api/sla/check")
def check_sla(request: Request, project_id: str = Query(default=""),
              user: dict = Depends(require_user)):
    """Evaluate every enabled threshold; open (and notify) only genuinely new breaches."""
    project_ids = None
    if project_id:
        core.assert_role(user, project_id, "viewer")
        project_ids = [project_id]

    demo_id = core.demo_user_id()
    breaches, healthy = [], []
    checked = 0
    for threshold in db.find("sla_thresholds", sort=("name", 1), limit=200):
        if not threshold.get("enabled", True):
            continue
        checked += 1
        observed = _threshold_observation(threshold, project_ids)
        target = float(threshold.get("target") or 0)
        comparator = threshold.get("comparator", "lte")
        row = {
            "threshold_id": threshold.get("id", ""),
            "threshold_name": threshold.get("name", ""),
            "metric": threshold.get("metric", ""),
            "observed": observed,
            "target": target,
            "comparator": comparator,
            "severity": threshold.get("severity", "warning"),
            "window_hours": threshold.get("window_hours", 24),
        }
        if _is_healthy(observed, target, comparator):
            healthy.append({**row, "status": "healthy"})
            continue

        existing = db.find_one("sla_breaches", {"threshold_id": threshold["id"],
                                                "resolved": False})
        if existing:
            # An unresolved breach already tracks this threshold — refresh, never duplicate.
            db.update("sla_breaches", {"id": existing["id"]},
                      {"observed": observed, "last_seen_at": core.now()})
            breaches.append({**existing, "observed": observed, "is_new": False})
            continue

        message = _breach_message(threshold, observed)
        breach = db.insert("sla_breaches", {
            **row,
            "project_id": project_id,
            "detected_at": core.now(),
            "last_seen_at": core.now(),
            "resolved": False,
            "resolved_at": None,
            "message": message,
            "created_at": core.iso(),
        })
        if demo_id:
            core.notify(demo_id, type="sla_breach",
                        severity=SEVERITY_TO_NOTIFICATION.get(row["severity"], "warning"),
                        title=f"SLA breach: {threshold.get('name', 'threshold')}",
                        message=message,
                        meta={"threshold_id": threshold["id"], "observed": observed,
                              "target": target, "project_id": project_id})
        core.audit("sla.breach_detected", user=user, resource_type="sla_breach",
                   resource_id=breach["id"], project_id=project_id,
                   changes={"metric": row["metric"], "observed": observed, "target": target},
                   category="system", request=request)
        breaches.append({**breach, "is_new": True})

    return {"checked": checked, "breaches": breaches, "healthy": healthy,
            "checked_at": core.iso()}


@router.get("/api/sla/breaches")
def list_breaches(resolved: bool | None = Query(default=None),
                  severity: str = Query(default=""), page: int = 1, page_size: int = 25,
                  user: dict = Depends(require_user)):
    rows = db.find("sla_breaches", sort=("detected_at", -1), limit=MAX_ROWS)
    if resolved is not None:
        rows = [r for r in rows if bool(r.get("resolved")) is resolved]
    if severity:
        rows = [r for r in rows if r.get("severity") == severity.strip().lower()]
    rows.sort(key=lambda r: r.get("detected_at") or 0, reverse=True)
    payload = core.paginate(rows, page, page_size)
    payload["open"] = sum(1 for r in db.find("sla_breaches", limit=MAX_ROWS)
                          if not r.get("resolved"))
    return payload


@router.post("/api/sla/breaches/{breach_id}/resolve")
def resolve_breach(breach_id: str, request: Request, user: dict = Depends(require_user)):
    breach = core.get_or_404("sla_breaches", breach_id, "sla breach")
    if breach.get("resolved"):
        raise HTTPException(400, "this breach is already resolved")
    db.update("sla_breaches", {"id": breach_id},
              {"resolved": True, "resolved_at": core.now(), "resolved_by": user["id"]})
    core.audit("sla.breach_resolved", user=user, resource_type="sla_breach",
               resource_id=breach_id, project_id=breach.get("project_id", ""),
               changes={"metric": breach.get("metric"), "observed": breach.get("observed")},
               category="system", request=request)
    return db.find_one("sla_breaches", {"id": breach_id}) or {**breach, "resolved": True}


# ================================================================ seed data

SLA_THRESHOLDS = [
    {
        "id": "sla-threshold-uptime", "name": "Platform uptime", "metric": "uptime",
        "target": 99.9, "comparator": "gte", "window_hours": 24, "enabled": True,
        "severity": "critical", "aggregate": "avg",
        "description": "Deploy, build and dashboard availability must stay at or above "
                       "99.9% over a rolling day.",
    },
    {
        "id": "sla-threshold-deploy-avg", "name": "Average deploy duration",
        "metric": "deploy_duration", "target": 300, "comparator": "lte", "window_hours": 24,
        "enabled": True, "severity": "warning", "aggregate": "avg",
        "description": "A one-click deploy should finish in under five minutes on average.",
    },
    {
        "id": "sla-threshold-deploy-p95", "name": "p95 deploy duration",
        "metric": "deploy_duration", "target": 600, "comparator": "lte", "window_hours": 168,
        "enabled": True, "severity": "medium", "aggregate": "p95",
        "description": "Nineteen out of twenty weekly deploys must complete within ten minutes.",
    },
    {
        "id": "sla-threshold-support", "name": "First support response",
        "metric": "incident_response", "target": 60, "comparator": "lte", "window_hours": 168,
        "enabled": True, "severity": "high", "aggregate": "avg",
        "description": "Support tickets get a first human response within an hour.",
    },
    {
        "id": "sla-threshold-error-rate", "name": "Deployment error rate",
        "metric": "error_rate", "target": 2.0, "comparator": "lte", "window_hours": 24,
        "enabled": True, "severity": "critical", "aggregate": "avg",
        "description": "No more than 2% of deployments may fail over a rolling day.",
    },
]

# (action, category, resource_type, changes) — the shapes core.audit() writes at runtime.
AUDIT_TEMPLATES = [
    ("user.signin", "authentication", "session", {"provider": "github-oauth", "mfa": False}),
    ("user.signout", "authentication", "session", {"reason": "user_initiated"}),
    ("user.failed_signin", "authentication", "session",
     {"reason": "invalid_password", "attempts": 2}),
    ("deployment.created", "deployment", "deployment",
     {"branch": "main", "trigger": "git_push", "runtime": "container"}),
    ("deployment.succeeded", "deployment", "deployment",
     {"duration_seconds": 184, "environment": "production"}),
    ("deployment.failed", "deployment", "deployment",
     {"exit_code": 137, "stage": "build", "environment": "production"}),
    ("deployment.rolled_back", "deployment", "deployment",
     {"from_version": "v42", "to_version": "v41", "reason": "elevated 5xx rate"}),
    ("member.invited", "permission", "project_member",
     {"email": "rui@cloudlaunch.dev", "role": "deployer"}),
    ("member.role_changed", "permission", "project_member",
     {"from": "viewer", "to": "deployer"}),
    ("member.removed", "permission", "project_member", {"role": "viewer"}),
    ("environment.updated", "environment", "environment_variable",
     {"key": "DATABASE_URL", "environment": "production", "secret": True}),
    ("environment.variable_deleted", "environment", "environment_variable",
     {"key": "LEGACY_API_KEY", "environment": "staging"}),
    ("code_share.permission_change", "code_share", "code_share",
     {"link": "snippet-7c21", "from": "view", "to": "comment"}),
    ("code_share.link_created", "code_share", "code_share",
     {"expires_in_days": 7, "password_protected": True}),
    ("integration.connected", "integration", "integration",
     {"provider": "slack", "scopes": ["chat:write"]}),
    ("integration.disconnected", "integration", "integration", {"provider": "sentry"}),
    ("subscription.upgraded", "billing", "subscription",
     {"from": "Indie", "to": "Studio", "price_monthly": 19}),
    ("invoice.paid", "billing", "invoice", {"amount_usd": 19.0, "method": "card"}),
    ("project.updated", "admin", "project", {"region": "us-east-1", "branch": "main"}),
    ("api_key.created", "admin", "api_key", {"name": "CI deploy key",
                                             "scopes": ["deploy:write"]}),
]

_SEED_IPS = ("203.0.113.24", "198.51.100.7", "192.0.2.55", "203.0.113.91", "198.51.100.42")
_SEED_MARKER = "audit-history"


def _seed_thresholds() -> None:
    for threshold in SLA_THRESHOLDS:
        if db.find_one("sla_thresholds", {"id": threshold["id"]}):
            continue
        db.insert("sla_thresholds", {**threshold, "updated_at": core.now()})


def _seed_audit_history() -> None:
    """~36 realistic rows over the last 14 days across every audit category."""
    if db.count("audit_logs", {"seed_batch": _SEED_MARKER}) >= 30:
        return
    demo = core.demo_user()
    if not demo:
        return
    actors = [demo]
    for email in core.TEAMMATE_EMAILS:
        mate = db.find_one("users", {"email": email})
        if mate:
            actors.append(mate)

    rng = random.Random(20260822)  # deterministic history across reseeds
    now_ts = core.now()
    total = 36
    for index in range(total):
        action, category, resource_type, changes = AUDIT_TEMPLATES[index % len(AUDIT_TEMPLATES)]
        actor = actors[index % len(actors)]
        project_id = core.DEMO_PROJECTS[index % len(core.DEMO_PROJECTS)]
        # Spread backwards over 14 days, newest first, with an intra-day jitter.
        ts = now_ts - int(index / total * 14 * 86400) - rng.randint(120, 7200)
        db.insert("audit_logs", {
            "id": f"audit-seed-{index + 1:02d}",
            "user_id": actor["id"],
            "actor_email": actor.get("email", core.DEMO_EMAIL),
            "action": action,
            "resource_type": resource_type,
            "resource_id": f"{resource_type[:3]}-{1000 + index}",
            "project_id": "" if category == "authentication" else project_id,
            "category": category,
            "ip_address": rng.choice(_SEED_IPS),
            "changes": changes,
            "timestamp": ts,
            "created_at": core.iso(ts),
            "seed_batch": _SEED_MARKER,
        })


def _seed_breaches() -> None:
    """Two historical breaches (one resolved, one still open) so the panel has content."""
    now_ts = core.now()
    history = [
        {
            "id": "sla-breach-seed-1", "threshold_id": "sla-threshold-deploy-avg",
            "threshold_name": "Average deploy duration", "metric": "deploy_duration",
            "observed": 412.0, "target": 300.0, "comparator": "lte", "severity": "warning",
            "project_id": core.DEMO_PROJECTS[0], "window_hours": 24,
            "detected_at": now_ts - 6 * 86400, "last_seen_at": now_ts - 6 * 86400,
            "resolved": True, "resolved_at": now_ts - 5 * 86400,
            "message": "Average deploy duration breached: observed 412.0s is above the 300s "
                       "target over the last 24h.",
        },
        {
            "id": "sla-breach-seed-2", "threshold_id": "sla-threshold-error-rate",
            "threshold_name": "Deployment error rate", "metric": "error_rate",
            "observed": 4.8, "target": 2.0, "comparator": "lte", "severity": "critical",
            "project_id": core.DEMO_PROJECTS[2], "window_hours": 24,
            "detected_at": now_ts - 2 * 86400, "last_seen_at": now_ts - 3600,
            "resolved": False, "resolved_at": None,
            "message": "Deployment error rate breached: observed 4.8% is above the 2.0% "
                       "target over the last 24h.",
        },
    ]
    for breach in history:
        if db.find_one("sla_breaches", {"id": breach["id"]}):
            continue
        db.insert("sla_breaches", {**breach, "created_at": core.iso(breach["detected_at"])})


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    _seed_thresholds()
    _seed_audit_history()
    _seed_breaches()
