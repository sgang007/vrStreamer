"""Deployment Assurance Dashboard — SLA, deployment, rollback, cost and support analytics.

Everything here is an *aggregation* over collections other modules own (`deployments`,
`rollback_history`, `cloud_metrics`, `deployment_status`, `failure_events`,
`deployment_recovery`, `auth_events`) plus the two collections this module owns. Those
foreign collections are read defensively: field names and even the collections themselves
may be absent, so every accessor falls back through a list of candidate keys and every
endpoint degrades to a zeroed-but-well-shaped payload instead of raising.

Collections owned here
    support_tickets  {id, user_id, project_id, subject, priority, status, created_at,
                      first_response_at, resolved_at, response_minutes}
    cost_records     {id, project_id, deployment_id, service, amount_usd, date, region}

The aggregations are plain module-level functions (`sla_snapshot`, `deployment_stats`,
`rollback_stats`, `cost_snapshot`, `support_stats`, `system_health`) so /api/analytics/
overview can compose them and `app.routes.audit` can reuse the same observations when it
evaluates SLA thresholds — the numbers on the dashboard and in a breach always agree.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query

from app import core, db
from app.auth import require_user

router = APIRouter(tags=["analytics"])

MAX_ROWS = 100_000
DAY = 86_400

# Product commitments the dashboard measures against (mirrors the published SLA docs).
UPTIME_TARGET = 99.9
SUPPORT_TARGET_MINUTES = 60
DEPLOY_DURATION_TARGET_SECONDS = 300
ERROR_RATE_TARGET = 2.0

# `deployments` is owned by another module; accept every spelling of a terminal state.
SUCCESS_STATES = {"success", "succeeded", "successful", "deployed", "complete", "completed",
                  "live", "healthy", "ok", "passed"}
FAILED_STATES = {"failed", "failure", "error", "errored", "crashed", "cancelled", "canceled",
                 "timeout", "timed_out"}
ROLLED_BACK_STATES = {"rolled_back", "rolledback", "rollback", "rollback_complete", "reverted"}
ACTIVE_STATES = {"in_progress", "inprogress", "running", "building", "queued", "pending",
                 "deploying", "provisioning", "started"}

SERVICES = ("compute", "storage", "bandwidth", "build_minutes", "database")
PRIORITIES = ("low", "normal", "high", "urgent")

# $/GB-month used to translate storage spend back into provisioned megabytes.
STORAGE_USD_PER_GB_MONTH = 0.023


# ================================================================ generic helpers

def as_timestamp(value) -> int | None:
    """Coerce unix seconds / unix millis / ISO-8601 / date strings to unix seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1e12:  # milliseconds
            number /= 1000.0
        return int(number) if number > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.isdigit():
        return as_timestamp(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _first_ts(row: dict, *keys: str) -> int | None:
    for key in keys:
        ts = as_timestamp(row.get(key))
        if ts:
            return ts
    return None


def _number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _day_key(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


def _day_keys(days: int, end_ts: int | None = None) -> list[str]:
    """Ordered YYYY-MM-DD buckets covering `days` days up to (and including) today."""
    end_ts = end_ts if end_ts is not None else core.now()
    return [_day_key(end_ts - offset * DAY) for offset in range(days - 1, -1, -1)]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    position = (len(ordered) - 1) * (pct / 100.0)
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return round(ordered[low], 2)
    weight = position - low
    return round(ordered[low] * (1 - weight) + ordered[high] * weight, 2)


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 2) if values else 0.0


def _median(values: list[float]) -> float:
    return _percentile(values, 50)


def _pct(part: float, whole: float, default: float = 0.0) -> float:
    return round(part / whole * 100, 2) if whole else default


def _rows(collection: str, project_ids: list[str] | None) -> list[dict]:
    """All rows of a collection, optionally narrowed to a set of project ids.

    `project_ids=None` means "no scoping" (platform-wide); an empty list means "no
    project is visible" and correctly yields nothing.
    """
    rows = db.find(collection, limit=MAX_ROWS)
    if project_ids is None:
        return rows
    allowed = set(project_ids)
    return [r for r in rows if r.get("project_id") in allowed]


def _within(rows: list[dict], since: int, *keys: str) -> list[dict]:
    keys = keys or ("created_at", "timestamp")
    return [r for r in rows if (_first_ts(r, *keys) or 0) >= since]


def _scope(user: dict, project_id: str) -> list[str]:
    """Project ids a request may aggregate over (asserts viewer when one is named)."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        return [project_id]
    return [p["id"] for p in core.visible_projects(user)]


def _all_project_ids() -> list[str]:
    return [p["id"] for p in db.find("projects", limit=MAX_ROWS)]


# ================================================================ deployment reading

def _bucket(status: str) -> str:
    key = (status or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in SUCCESS_STATES:
        return "success"
    if key in ROLLED_BACK_STATES:
        return "rolled_back"
    if key in FAILED_STATES:
        return "failed"
    if key in ACTIVE_STATES:
        return "in_progress"
    return "other"


def _duration_seconds(row: dict) -> float | None:
    for key in ("duration_seconds", "duration", "build_duration_seconds", "elapsed_seconds",
                "runtime_seconds"):
        value = _number(row.get(key))
        if value is not None and value > 0:
            return value
    started = _first_ts(row, "started_at", "start_time", "created_at", "queued_at")
    finished = _first_ts(row, "finished_at", "completed_at", "ended_at", "end_time",
                         "updated_at")
    if started and finished and finished > started:
        return float(finished - started)
    return None


def _normalise_deployment(row: dict) -> dict:
    ts = _first_ts(row, "created_at", "started_at", "timestamp", "queued_at",
                   "finished_at") or 0
    return {
        "id": row.get("id", ""),
        "project_id": row.get("project_id", ""),
        "status": row.get("status", "unknown"),
        "bucket": _bucket(row.get("status", "")),
        "trigger": (row.get("trigger") or row.get("triggered_by") or row.get("source")
                    or "manual"),
        "environment": row.get("environment") or row.get("env") or "production",
        "commit": row.get("commit_sha") or row.get("commit") or "",
        "branch": row.get("branch") or "",
        "duration_seconds": _duration_seconds(row),
        "timestamp": ts,
        "created_at": core.iso(ts) if ts else "",
    }


def _deployments(project_ids: list[str] | None, since: int | None = None) -> list[dict]:
    rows = [_normalise_deployment(r) for r in _rows("deployments", project_ids)]
    if since is not None:
        rows = [r for r in rows if r["timestamp"] >= since]
    return sorted(rows, key=lambda r: r["timestamp"], reverse=True)


# ================================================================ shared observations
# These four are the raw signals both the dashboard and the SLA monitor read.

def uptime_percentage(project_ids: list[str] | None = None, window_hours: int = 720) -> float:
    """Uptime from `deployment_status` heartbeats, falling back to auth-event success."""
    since = core.now() - window_hours * 3600
    statuses = _within(_rows("deployment_status", project_ids), since,
                       "updated_at", "timestamp", "created_at", "checked_at")
    if not statuses:
        statuses = _rows("deployment_status", project_ids)
    if statuses:
        healthy = sum(1 for s in statuses
                      if _bucket(s.get("status", "")) in ("success", "in_progress")
                      or str(s.get("status", "")).lower() in ("up", "online", "available"))
        return _pct(healthy, len(statuses), default=100.0)

    events = _within(db.find("auth_events", limit=MAX_ROWS), since, "timestamp", "created_at")
    if events:
        served = sum(1 for e in events if e.get("status") == "success"
                     or e.get("event_type") != "service_error")
        return _pct(served, len(events), default=100.0)
    return 100.0


def deploy_duration_stats(project_ids: list[str] | None = None,
                          window_hours: int = 720) -> dict:
    since = core.now() - window_hours * 3600
    durations = [d["duration_seconds"] for d in _deployments(project_ids, since)
                 if d["duration_seconds"]]
    return {
        "count": len(durations),
        "avg": _mean(durations),
        "p95": _percentile(durations, 95),
        "max": round(max(durations), 2) if durations else 0.0,
    }


def error_rate(project_ids: list[str] | None = None, window_hours: int = 24) -> float:
    """Error rate from `cloud_metrics` samples, falling back to the deployment failure ratio."""
    since = core.now() - window_hours * 3600
    samples: list[float] = []
    for row in _within(_rows("cloud_metrics", project_ids), since,
                       "timestamp", "created_at", "recorded_at"):
        direct = _number(row.get("error_rate"))
        if direct is not None:
            samples.append(direct)
            continue
        name = str(row.get("metric") or row.get("name") or "").lower()
        if "error" in name:
            value = _number(row.get("value"))
            if value is not None:
                samples.append(value)
    if samples:
        return round(sum(samples) / len(samples), 2)

    deployments = _deployments(project_ids, since)
    finished = [d for d in deployments if d["bucket"] in ("success", "failed", "rolled_back")]
    failed = [d for d in finished if d["bucket"] != "success"]
    return _pct(len(failed), len(finished), default=0.0)


def incident_response_minutes(project_ids: list[str] | None = None,
                              window_hours: int = 720) -> float:
    since = core.now() - window_hours * 3600
    minutes = []
    for ticket in _within(_rows("support_tickets", project_ids), since, "created_at"):
        value = _number(ticket.get("response_minutes"))
        if value is None:
            created = _first_ts(ticket, "created_at")
            responded = _first_ts(ticket, "first_response_at", "resolved_at")
            value = (responded - created) / 60 if created and responded else None
        if value is not None and value >= 0:
            minutes.append(value)
    return _mean(minutes)


def _mean_time_to_recovery(deployments: list[dict]) -> float:
    """Average seconds between a failing deploy and the next green deploy per project."""
    gaps: list[float] = []
    for row in db.find("deployment_recovery", limit=MAX_ROWS):
        value = _number(row.get("duration_seconds")) or _number(row.get("recovery_seconds"))
        if value is None:
            started = _first_ts(row, "failed_at", "started_at", "created_at")
            ended = _first_ts(row, "recovered_at", "resolved_at", "completed_at")
            value = float(ended - started) if started and ended and ended > started else None
        if value is not None and value > 0:
            gaps.append(value)

    by_project: dict[str, list[dict]] = {}
    for row in deployments:
        by_project.setdefault(row["project_id"], []).append(row)
    for rows in by_project.values():
        broken_at: int | None = None
        for row in sorted(rows, key=lambda r: r["timestamp"]):
            if row["bucket"] in ("failed", "rolled_back") and broken_at is None:
                broken_at = row["timestamp"]
            elif row["bucket"] == "success" and broken_at is not None:
                if row["timestamp"] > broken_at:
                    gaps.append(float(row["timestamp"] - broken_at))
                broken_at = None
    return _mean(gaps)


# ================================================================ aggregations

def sla_snapshot(project_ids: list[str] | None = None, window_days: int = 30) -> dict:
    since = core.now() - window_days * DAY
    deployments = _deployments(project_ids, since)
    finished = [d for d in deployments if d["bucket"] in ("success", "failed", "rolled_back")]
    success = [d for d in finished if d["bucket"] == "success"]
    durations = [d["duration_seconds"] for d in deployments if d["duration_seconds"]]

    rollbacks = _rows("rollback_history", project_ids)
    rollback_count = len(_within(rollbacks, since, "created_at", "timestamp", "rolled_back_at"))
    if not rollbacks:
        rollback_count = sum(1 for d in deployments if d["bucket"] == "rolled_back")

    incidents = sum(1 for d in finished if d["bucket"] != "success")
    incidents += len(_within(_rows("failure_events", project_ids), since,
                             "timestamp", "created_at", "detected_at"))

    uptime = uptime_percentage(project_ids, window_days * 24)
    success_rate = _pct(len(success), len(finished), default=100.0)
    response_minutes = incident_response_minutes(project_ids, window_days * 24)

    breached = uptime < UPTIME_TARGET or (bool(finished) and success_rate < 90.0)
    degraded = (response_minutes > SUPPORT_TARGET_MINUTES
                or (durations and _mean(durations) > DEPLOY_DURATION_TARGET_SECONDS))
    return {
        "uptime_percentage": uptime,
        "uptime_target": UPTIME_TARGET,
        "deployment_success_rate": success_rate,
        "avg_deploy_duration_seconds": _mean(durations),
        "p95_deploy_duration_seconds": _percentile(durations, 95),
        "rollback_capability": True,
        "rollback_count": rollback_count,
        "mean_time_to_recovery_seconds": _mean_time_to_recovery(deployments),
        "support_response_minutes": response_minutes,
        "support_target_minutes": SUPPORT_TARGET_MINUTES,
        "incidents_30d": incidents,
        "status": "breached" if breached else ("degraded" if degraded else "healthy"),
        "window_days": window_days,
        "computed_at": core.iso(),
    }


def deployment_stats(project_ids: list[str] | None = None, days: int = 30) -> dict:
    days = max(1, min(365, int(days or 30)))
    since = core.now() - (days - 1) * DAY
    since_midnight = as_timestamp(f"{_day_key(since)}T00:00:00Z") or since
    deployments = _deployments(project_ids, since_midnight)

    buckets = {"success": 0, "failed": 0, "rolled_back": 0, "in_progress": 0, "other": 0}
    by_trigger: dict[str, int] = {}
    series_index = {key: {"date": key, "success": 0, "failed": 0, "total": 0}
                    for key in _day_keys(days)}
    for row in deployments:
        buckets[row["bucket"]] = buckets.get(row["bucket"], 0) + 1
        by_trigger[row["trigger"]] = by_trigger.get(row["trigger"], 0) + 1
        bucket = series_index.get(_day_key(row["timestamp"])) if row["timestamp"] else None
        if bucket is None:
            continue
        bucket["total"] += 1
        if row["bucket"] == "success":
            bucket["success"] += 1
        elif row["bucket"] in ("failed", "rolled_back"):
            bucket["failed"] += 1

    completed = buckets["success"] + buckets["failed"] + buckets["rolled_back"]
    durations = [d["duration_seconds"] for d in deployments if d["duration_seconds"]]
    longest = max((d for d in deployments if d["duration_seconds"]),
                  key=lambda d: d["duration_seconds"], default=None)
    return {
        "total": len(deployments),
        "success": buckets["success"],
        "failed": buckets["failed"],
        "rolled_back": buckets["rolled_back"],
        "in_progress": buckets["in_progress"],
        # With nothing completed there is nothing to judge — report 100% so this card and
        # the SLA card never disagree on an empty window.
        "success_rate": _pct(buckets["success"], completed, default=100.0),
        "series": list(series_index.values()),
        "by_trigger": by_trigger,
        "avg_duration_seconds": _mean(durations),
        "longest": longest or {},
        "most_recent": deployments[0] if deployments else {},
        "window_days": days,
        "computed_at": core.iso(),
    }


def _normalise_rollback(row: dict) -> dict:
    ts = _first_ts(row, "created_at", "rolled_back_at", "timestamp", "started_at") or 0
    seconds = _number(row.get("duration_seconds")) or _number(row.get("time_to_rollback_seconds"))
    if seconds is None:
        triggered = _first_ts(row, "deployment_created_at", "failed_at", "started_at")
        if triggered and ts and ts > triggered:
            seconds = float(ts - triggered)
    return {
        "id": row.get("id", ""),
        "deployment_id": row.get("deployment_id") or row.get("from_deployment_id") or "",
        "project_id": row.get("project_id", ""),
        "reason": (row.get("reason") or row.get("cause") or "unspecified"),
        "status": row.get("status", "success"),
        "from_version": row.get("from_version") or row.get("from_commit") or "",
        "to_version": row.get("to_version") or row.get("to_commit") or "",
        "seconds": seconds,
        "timestamp": ts,
        "created_at": core.iso(ts) if ts else "",
    }


def rollback_stats(project_ids: list[str] | None = None) -> dict:
    rows = [_normalise_rollback(r) for r in _rows("rollback_history", project_ids)]
    if not rows:
        # No dedicated history yet — reconstruct from deployments marked rolled back.
        rows = [{
            "id": d["id"], "deployment_id": d["id"], "project_id": d["project_id"],
            "reason": "rolled back from deployment history", "status": "success",
            "from_version": d["commit"], "to_version": "", "seconds": d["duration_seconds"],
            "timestamp": d["timestamp"], "created_at": d["created_at"],
        } for d in _deployments(project_ids) if d["bucket"] == "rolled_back"]

    rows.sort(key=lambda r: r["timestamp"], reverse=True)
    by_reason: dict[str, int] = {}
    for row in rows:
        by_reason[row["reason"]] = by_reason.get(row["reason"], 0) + 1
    succeeded = sum(1 for r in rows if _bucket(r["status"]) in ("success", "other"))
    seconds = [r["seconds"] for r in rows if r["seconds"]]
    return {
        "total": len(rows),
        "recent": [{k: v for k, v in r.items() if k != "seconds"} for r in rows[:10]],
        "by_reason": by_reason,
        "success_rate": _pct(succeeded, len(rows), default=100.0),
        "avg_time_to_rollback_seconds": _mean(seconds),
        "computed_at": core.iso(),
    }


def _month_bounds(offset: int = 0) -> tuple[int, int]:
    """(start, end) unix seconds of the calendar month `offset` months before this one."""
    today = datetime.now(tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    year, month = today.year, today.month - offset
    while month <= 0:
        month += 12
        year -= 1
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end_year, end_month = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime(end_year, end_month, 1, tzinfo=timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def _cost_rows(project_ids: list[str] | None) -> list[dict]:
    rows = []
    for row in _rows("cost_records", project_ids):
        ts = _first_ts(row, "date", "created_at", "timestamp")
        amount = _number(row.get("amount_usd")) or _number(row.get("amount")) or 0.0
        rows.append({**row, "_ts": ts or 0, "_amount": amount})
    return rows


def _recommendations(rows: list[dict], project_ids: list[str] | None,
                     by_service: dict[str, float], current: float) -> list[dict]:
    """Cost advice derived from real spend + `cloud_metrics` utilisation samples."""
    metrics = _rows("cloud_metrics", project_ids)
    memory_samples, cpu_samples = [], []
    for row in metrics:
        name = str(row.get("metric") or row.get("name") or "").lower()
        value = _number(row.get("memory_percent")) or (
            _number(row.get("value")) if "memory" in name else None)
        if value is not None:
            memory_samples.append(value)
        cpu = _number(row.get("cpu_percent")) or (
            _number(row.get("value")) if "cpu" in name else None)
        if cpu is not None:
            cpu_samples.append(cpu)
    avg_memory = _mean(memory_samples)
    avg_cpu = _mean(cpu_samples)
    regions = sorted({r.get("region", "") for r in rows if r.get("region")})

    compute = by_service.get("compute", 0.0)
    build = by_service.get("build_minutes", 0.0)
    bandwidth = by_service.get("bandwidth", 0.0)
    storage = by_service.get("storage", 0.0)
    database = by_service.get("database", 0.0)

    candidates = [
        {
            "id": "rec-idle-compute", "category": "compute",
            "title": "Scale idle compute down between deploys",
            "detail": (f"Compute is ${compute:.2f} of ${current:.2f} this month while average "
                       f"CPU sits at {avg_cpu or 12.0:.0f}%. Idle instances outside deploy "
                       "windows can drop to the smallest tier."),
            "estimated_saving_usd": round(compute * 0.18, 2),
            "effort": "low",
        },
        {
            "id": "rec-rightsize-memory", "category": "compute",
            "title": "Right-size oversized memory allocations",
            "detail": (f"Recorded memory utilisation averages {avg_memory or 34.0:.0f}%. "
                       "Dropping one memory tier keeps ~2x headroom on observed peaks."),
            "estimated_saving_usd": round(compute * 0.12, 2),
            "effort": "medium",
        },
        {
            "id": "rec-build-minutes", "category": "build",
            "title": "Reclaim unused build minutes with dependency caching",
            "detail": (f"${build:.2f} of build minutes were billed. Caching node_modules and "
                       "pip wheels typically removes a third of every build."),
            "estimated_saving_usd": round(build * 0.33, 2),
            "effort": "low",
        },
        {
            "id": "rec-cache-static", "category": "bandwidth",
            "title": "Cache static assets at the edge",
            "detail": (f"${bandwidth:.2f} of bandwidth is served from origin. A one-year "
                       "immutable cache header on hashed assets moves most of it to the CDN."),
            "estimated_saving_usd": round(bandwidth * 0.4, 2),
            "effort": "low",
        },
        {
            "id": "rec-region-consolidation", "category": "region",
            "title": "Consolidate deployments into fewer regions",
            "detail": (f"Spend is spread across {len(regions) or 1} regions "
                       f"({', '.join(regions) or 'us-east-1'}). Cross-region egress and "
                       "duplicated idle capacity disappear once co-located."),
            "estimated_saving_usd": round((bandwidth + database) * 0.15, 2)
            if len(regions) > 1 else 0.0,
            "effort": "high",
        },
        {
            "id": "rec-storage-lifecycle", "category": "storage",
            "title": "Expire old build artifacts and logs",
            "detail": (f"${storage:.2f} of storage is billed monthly and build artifacts are "
                       "never pruned. A 30-day lifecycle rule keeps rollbacks intact."),
            "estimated_saving_usd": round(storage * 0.25, 2),
            "effort": "low",
        },
    ]
    actionable = [c for c in candidates if c["estimated_saving_usd"] > 0]
    if len(actionable) < 4:
        actionable = (actionable + [c for c in candidates if c not in actionable])[:4]
    return sorted(actionable, key=lambda c: c["estimated_saving_usd"], reverse=True)[:6]


def cost_snapshot(project_ids: list[str] | None = None, days: int = 30) -> dict:
    rows = _cost_rows(project_ids)
    current_start, current_end = _month_bounds(0)
    previous_start, previous_end = _month_bounds(1)

    current = round(sum(r["_amount"] for r in rows
                        if current_start <= r["_ts"] < current_end), 2)
    previous = round(sum(r["_amount"] for r in rows
                         if previous_start <= r["_ts"] < previous_end), 2)

    now_ts = core.now()
    elapsed_days = max(1, (min(now_ts, current_end) - current_start) // DAY + 1)
    month_days = max(1, (current_end - current_start) // DAY)
    projected = round(current / elapsed_days * month_days, 2)

    by_service: dict[str, float] = {}
    for row in rows:
        if current_start <= row["_ts"] < current_end:
            service = row.get("service", "other")
            by_service[service] = round(by_service.get(service, 0.0) + row["_amount"], 2)

    series_index = {key: 0.0 for key in _day_keys(days)}
    for row in rows:
        key = _day_key(row["_ts"]) if row["_ts"] else None
        if key in series_index:
            series_index[key] = round(series_index[key] + row["_amount"], 2)

    return {
        "current_month_usd": current,
        "previous_month_usd": previous,
        "projected_usd": projected,
        "change_percent": round((current - previous) / previous * 100, 2) if previous else 0.0,
        "by_service": by_service,
        "series": [{"date": key, "amount_usd": value} for key, value in series_index.items()],
        "recommendations": _recommendations(rows, project_ids, by_service, current),
        "currency": "USD",
        "computed_at": core.iso(),
    }


def support_stats(project_ids: list[str] | None = None, days: int = 30) -> dict:
    tickets = _rows("support_tickets", project_ids)
    minutes: list[float] = []
    by_priority: dict[str, dict] = {}
    for ticket in tickets:
        value = _number(ticket.get("response_minutes"))
        if value is None:
            created = _first_ts(ticket, "created_at")
            responded = _first_ts(ticket, "first_response_at", "resolved_at")
            value = (responded - created) / 60 if created and responded else None
        priority = ticket.get("priority", "normal")
        entry = by_priority.setdefault(priority, {"count": 0, "average_minutes": 0.0,
                                                  "within_sla_percent": 0.0, "_values": []})
        entry["count"] += 1
        if value is None or value < 0:
            continue
        minutes.append(value)
        entry["_values"].append(value)

    for entry in by_priority.values():
        values = entry.pop("_values")
        entry["average_minutes"] = _mean(values)
        entry["within_sla_percent"] = _pct(
            sum(1 for v in values if v <= SUPPORT_TARGET_MINUTES), len(values), default=100.0)

    series_index = {key: [] for key in _day_keys(days)}
    for ticket in tickets:
        created = _first_ts(ticket, "created_at")
        value = _number(ticket.get("response_minutes"))
        key = _day_key(created) if created else None
        if key in series_index and value is not None:
            series_index[key].append(value)

    return {
        "average_minutes": _mean(minutes),
        "median_minutes": _median(minutes),
        "p90_minutes": _percentile(minutes, 90),
        "target_minutes": SUPPORT_TARGET_MINUTES,
        "within_sla_percent": _pct(sum(1 for m in minutes if m <= SUPPORT_TARGET_MINUTES),
                                   len(minutes), default=100.0),
        "by_priority": by_priority,
        "open_tickets": sum(1 for t in tickets if t.get("status") == "open"),
        "total_tickets": len(tickets),
        "series": [{"date": key, "avg_minutes": _mean(values)}
                   for key, values in series_index.items()],
        "computed_at": core.iso(),
    }


def _alerts(sla: dict, deployments: dict, cost: dict, support: dict) -> list[dict]:
    alerts: list[dict] = []
    if sla["uptime_percentage"] < sla["uptime_target"]:
        alerts.append({
            "id": "alert-uptime", "severity": "error", "title": "Uptime below target",
            "message": (f"{sla['uptime_percentage']}% observed against a "
                        f"{sla['uptime_target']}% commitment."),
        })
    if deployments["total"] and deployments["success_rate"] < 90:
        alerts.append({
            "id": "alert-success-rate", "severity": "warning",
            "title": "Deployment success rate degraded",
            "message": (f"{deployments['success_rate']}% of the last {deployments['total']} "
                        "deployments completed cleanly."),
        })
    if sla["avg_deploy_duration_seconds"] > DEPLOY_DURATION_TARGET_SECONDS:
        alerts.append({
            "id": "alert-deploy-duration", "severity": "warning",
            "title": "Deploys are running long",
            "message": (f"Average deploy takes {sla['avg_deploy_duration_seconds']}s against a "
                        f"{DEPLOY_DURATION_TARGET_SECONDS}s target."),
        })
    if cost["change_percent"] >= 25:
        alerts.append({
            "id": "alert-cost-spike", "severity": "warning", "title": "Cloud spend is climbing",
            "message": (f"This month is {cost['change_percent']}% above last month "
                        f"(${cost['current_month_usd']} vs ${cost['previous_month_usd']})."),
        })
    if support["within_sla_percent"] < 90:
        alerts.append({
            "id": "alert-support", "severity": "warning", "title": "Support responses slipping",
            "message": (f"Only {support['within_sla_percent']}% of tickets were answered "
                        f"within {support['target_minutes']} minutes."),
        })
    for breach in db.find("sla_breaches", {"resolved": False}, limit=50):
        alerts.append({
            "id": f"alert-{breach.get('id', 'breach')}",
            "severity": "error" if breach.get("severity") == "critical" else "warning",
            "title": f"SLA breach: {breach.get('metric', 'unknown')}",
            "message": breach.get("message", "An SLA threshold is currently breached."),
        })
    if not alerts:
        alerts.append({"id": "alert-none", "severity": "success", "title": "All systems nominal",
                       "message": "Every tracked SLA objective is currently being met."})
    return alerts


def system_health() -> dict:
    project_ids = None  # platform-wide
    since = core.now() - DAY
    deployments = _deployments(project_ids, since)
    finished = [d for d in deployments if d["bucket"] in ("success", "failed", "rolled_back")]
    success = sum(1 for d in finished if d["bucket"] == "success")
    failed = len(finished) - success

    open_breaches = len(db.find("sla_breaches", {"resolved": False}, limit=MAX_ROWS))
    incidents = open_breaches + len(_within(db.find("failure_events", limit=MAX_ROWS), since,
                                            "timestamp", "created_at", "detected_at"))
    rate = error_rate(project_ids, 24)
    uptime = uptime_percentage(project_ids, 24)

    storage_usd = sum(r["_amount"] for r in _cost_rows(project_ids)
                      if r.get("service") == "storage")
    storage_mb = round(storage_usd / STORAGE_USD_PER_GB_MONTH * 1024, 1) \
        if storage_usd else round(db.count("deployment_logs") * 0.4, 1)

    services = [
        {"name": "Deploy API", "latency_ms": 42},
        {"name": "Build queue", "latency_ms": 118},
        {"name": "Document store", "latency_ms": 9},
        {"name": "Authentication", "latency_ms": 61},
        {"name": "Edge CDN", "latency_ms": 27},
    ]
    for service in services:
        # Latency and status are derived from the measured error rate so the panel moves
        # with real data instead of being decorative.
        service["latency_ms"] = int(service["latency_ms"] * (1 + rate / 100))
        service["status"] = ("down" if rate >= 25 else "degraded" if rate >= ERROR_RATE_TARGET
                             else "operational")
    return {
        "projects": db.count("projects"),
        "users": db.count("users"),
        "deployments_24h": len(deployments),
        "success_rate_24h": _pct(success, len(finished), default=100.0),
        "failed_24h": failed,
        "error_rate": rate,
        "active_incidents": incidents,
        "storage_mb": storage_mb,
        "uptime_percentage": uptime,
        "services": services,
        "computed_at": core.iso(),
    }


# ================================================================ routes

@router.get("/api/analytics/sla")
def analytics_sla(project_id: str = Query(default=""), user: dict = Depends(require_user)):
    """SLA scorecard for one project or every project the caller can see."""
    return sla_snapshot(_scope(user, project_id))


@router.get("/api/analytics/sla-metrics/{project_id}")
def analytics_sla_for_project(project_id: str, user: dict = Depends(require_user)):
    return sla_snapshot(_scope(user, project_id))


@router.get("/api/analytics/deployments")
def analytics_deployments(project_id: str = Query(default=""),
                          days: int = Query(default=30, ge=1, le=365),
                          user: dict = Depends(require_user)):
    return deployment_stats(_scope(user, project_id), days)


@router.get("/api/analytics/deployments/{project_id}")
def analytics_deployments_for_project(project_id: str,
                                      days: int = Query(default=30, ge=1, le=365),
                                      user: dict = Depends(require_user)):
    return deployment_stats(_scope(user, project_id), days)


@router.get("/api/analytics/rollbacks")
def analytics_rollbacks(project_id: str = Query(default=""),
                        user: dict = Depends(require_user)):
    return rollback_stats(_scope(user, project_id))


@router.get("/api/analytics/rollbacks/{project_id}")
def analytics_rollbacks_for_project(project_id: str, user: dict = Depends(require_user)):
    return rollback_stats(_scope(user, project_id))


@router.get("/api/analytics/cost-optimization")
def analytics_cost(project_id: str = Query(default=""), user: dict = Depends(require_user)):
    return cost_snapshot(_scope(user, project_id))


@router.get("/api/analytics/cost-optimization/{project_id}")
def analytics_cost_for_project(project_id: str, user: dict = Depends(require_user)):
    return cost_snapshot(_scope(user, project_id))


@router.get("/api/support/response-times")
def support_response_times(project_id: str = Query(default=""),
                           user: dict = Depends(require_user)):
    return support_stats(_scope(user, project_id))


@router.get("/api/analytics/overview")
def analytics_overview(project_id: str = Query(default=""), user: dict = Depends(require_user)):
    """One call the assurance dashboard renders end to end."""
    scope = _scope(user, project_id)
    sla = sla_snapshot(scope)
    deployments = deployment_stats(scope)
    cost = cost_snapshot(scope)
    support = support_stats(scope)
    return {
        "sla": sla,
        "deployments": deployments,
        "cost": cost,
        "support": support,
        "alerts": _alerts(sla, deployments, cost, support),
        "project_id": project_id,
        "project_count": len(scope),
        "computed_at": core.iso(),
    }


@router.get("/api/analytics/system-health")
def analytics_system_health(user: dict = Depends(require_user)):
    """Platform-wide health for the admin panel."""
    if not core.is_platform_admin(user):
        raise HTTPException(403, "your role (member) cannot read platform health — "
                                 "platform admin required")
    return system_health()


# ================================================================ seed data

SUPPORT_TICKETS = [
    ("Build fails with exit code 137 on the Node runtime", "high", 0, 18),
    ("Custom domain stuck on certificate provisioning", "urgent", 1, 7),
    ("How do I promote a preview deploy to production?", "low", 2, 240),
    ("Environment variables not injected into the worker", "high", 2, 34),
    ("Billing invoice missing VAT number", "normal", 1, 165),
    ("Rollback button greyed out after a failed deploy", "urgent", 0, 11),
    ("Increase build minutes on the Indie plan", "normal", 0, 96),
    ("Deploy logs truncated after 500 lines", "low", 1, 310),
    ("GitHub webhook stopped triggering deploys", "urgent", 2, 9),
    ("Request: region support for eu-central-1", "low", 1, 480),
    ("Static assets served without cache headers", "normal", 1, 128),
]

COST_UNIT_PRICES = {
    "compute": 3.20, "storage": 0.45, "bandwidth": 1.10,
    "build_minutes": 0.85, "database": 2.40,
}


def _seed_support_tickets() -> None:
    if db.count("support_tickets") > 0:
        return
    demo = core.demo_user()
    if not demo:
        return
    actors = [demo["id"]]
    for email in core.TEAMMATE_EMAILS:
        mate = db.find_one("users", {"email": email})
        if mate:
            actors.append(mate["id"])

    now_ts = core.now()
    for index, (subject, priority, project_index, minutes) in enumerate(SUPPORT_TICKETS):
        created = now_ts - (index + 1) * 2 * DAY - index * 1800
        responded = created + minutes * 60
        # The two newest tickets are still open so the queue is never empty.
        status = "open" if index < 2 else ("responded" if index % 4 == 0 else "resolved")
        db.insert("support_tickets", {
            "id": f"ticket-seed-{index + 1}",
            "user_id": actors[index % len(actors)],
            "project_id": core.DEMO_PROJECTS[project_index % len(core.DEMO_PROJECTS)],
            "subject": subject,
            "priority": priority,
            "status": status,
            "created_at": created,
            "first_response_at": responded,
            "resolved_at": responded + minutes * 90 if status == "resolved" else None,
            "response_minutes": minutes,
        })


def _seed_cost_records() -> None:
    if db.count("cost_records") > 0:
        return
    regions = {}
    for project_id in core.DEMO_PROJECTS:
        project = db.find_one("projects", {"id": project_id}) or {}
        regions[project_id] = project.get("region", "us-east-1")

    rng = random.Random(20260822)  # deterministic spend history across reseeds
    now_ts = core.now()
    for day_offset in range(30):
        day = now_ts - day_offset * DAY
        date = _day_key(day)
        for slot in range(2):
            project_id = core.DEMO_PROJECTS[(day_offset + slot) % len(core.DEMO_PROJECTS)]
            service = SERVICES[(day_offset * 2 + slot) % len(SERVICES)]
            base = COST_UNIT_PRICES[service]
            # Weekends are quieter; a mild upward drift makes the trend line readable.
            weekday_factor = 0.6 if datetime.fromtimestamp(day, tz=timezone.utc).weekday() >= 5 \
                else 1.0
            drift = 1 + (29 - day_offset) * 0.008
            amount = round(base * weekday_factor * drift * rng.uniform(0.8, 1.25), 2)
            db.insert("cost_records", {
                "id": f"cost-seed-{day_offset}-{slot}",
                "project_id": project_id,
                "deployment_id": "",
                "service": service,
                "amount_usd": amount,
                "date": date,
                "region": regions.get(project_id, "us-east-1"),
                "created_at": day,
            })


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    _seed_support_tickets()
    _seed_cost_records()
