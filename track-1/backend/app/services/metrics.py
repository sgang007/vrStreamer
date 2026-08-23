"""Metrics collection, aggregation and failure detection.

Everything here is a plain function over the document store — no FastAPI types leak in, so
the routes stay thin and the logic is unit-testable and reusable (the shared cloud
aggregation is what `/api/metrics/cloud/{project_id}` needs, and it already lives in
`app.routes.deployments`; this module is the importable version of it).

The cloud provider is reached through ONE mockable seam:

    CloudWatchAdapter        deterministic synthetic implementation (no AWS, no network)
    get_adapter()/set_adapter()/reset_adapter()

`set_adapter()` swaps in a fake in tests or a real client later without touching callers.
Samples are a pure function of (deployment_id, timestamp), so the same call always yields
the same numbers and charts never flicker between reloads.

Collections (all pre-existing — see app.models.metrics):
    deployment_status   deployment metric points
    cloud_metrics       resource samples
    failure_events      detected failures
"""

from __future__ import annotations

import hashlib
import random

from app import core, db
from app.models.metrics import (
    CLOUD_METRICS,
    DEPLOYMENT_METRICS,
    FAILURE_EVENTS,
    FAILURE_LABELS,
    FAILURE_SEVERITIES,
    FAILURE_TYPES,
    METRIC_FIELDS,
    MetricRollup,
    MetricWindow,
)

BIG_LIMIT = 100_000

# Threshold defaults mirror deployments.SETTINGS_DEFAULTS so a scan run from here and a
# scan run from /api/monitoring/scan reach the same verdict.
DEFAULT_THRESHOLDS = {
    "cpu_threshold_percent": 85.0,
    "memory_threshold_percent": 85.0,
    "error_rate_threshold": 5.0,
    "memory_limit_mb": 1024.0,
}

_WINDOW_UNITS = {"m": 60, "h": 3600, "d": 86400}


# ================================================================ mockable adapter

class CloudWatchAdapter:
    """Deterministic, offline stand-in for a cloud metrics API.

    Subclass or replace via `set_adapter()` to point at a real provider; every consumer in
    this module only relies on `sample()` / `series()` / `describe()`.
    """

    name = "synthetic-cloudwatch"
    namespace = "CloudLaunch/Deployments"
    memory_limit_mb = 1024

    # Load profiles keyed by how a deployment ended — "errors" for failed releases etc.
    PROFILES = {
        "normal": {"cpu": (17, 58), "mem": (180, 620), "err": (0.05, 1.4)},
        "hot": {"cpu": (86, 95), "mem": (760, 940), "err": (0.4, 1.6)},
        "errors": {"cpu": (52, 74), "mem": (520, 700), "err": (6.5, 13.0)},
        "idle": {"cpu": (2, 12), "mem": (90, 220), "err": (0.0, 0.2)},
    }

    # ---------------------------------------------------------------- internals

    @staticmethod
    def _rng(*parts) -> random.Random:
        digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
        return random.Random(int(digest[:16], 16))

    def profile_for(self, deployment: dict) -> str:
        status = (deployment or {}).get("status", "")
        if status in ("failed", "rolled_back"):
            return "errors"
        if status in ("queued", "paused", "cancelled"):
            return "idle"
        if int((deployment or {}).get("retry_count") or 0) > 0:
            return "hot"
        return "normal"

    # ---------------------------------------------------------------- public API

    def sample(self, *, deployment_id: str, project_id: str = "", timestamp: int,
               profile: str = "normal") -> dict:
        """One resource sample. Pure function of (deployment_id, timestamp, profile)."""
        spec = self.PROFILES.get(profile, self.PROFILES["normal"])
        rng = self._rng("sample", deployment_id, timestamp, profile)
        base_rng = self._rng("base", deployment_id, profile)
        cpu_base = base_rng.uniform(*spec["cpu"])
        mem_base = base_rng.uniform(*spec["mem"])
        err_base = base_rng.uniform(*spec["err"])
        wave = ((timestamp // 3600) % 6) - 2
        return {
            "deployment_id": deployment_id,
            "project_id": project_id,
            "cpu_percent": max(1.0, round(cpu_base + wave * 2.4 + rng.uniform(-4, 4), 2)),
            "memory_mb": max(48.0, round(mem_base + wave * 11 + rng.uniform(-24, 24), 1)),
            "memory_limit_mb": self.memory_limit_mb,
            "disk_gb": round(1.6 + abs(wave) * 0.12 + rng.uniform(0, 0.4), 2),
            "requests_per_min": max(0, int(140 + wave * 26 + rng.uniform(-40, 90))),
            "error_rate": max(0.0, round(err_base + rng.uniform(-0.4, 0.6), 2)),
            "timestamp": int(timestamp),
            "created_at": core.iso(timestamp),
        }

    def series(self, *, deployment_id: str, project_id: str = "", end_ts: int,
               points: int = 24, interval_seconds: int = 3600,
               profile: str = "normal") -> list[dict]:
        """`points` evenly spaced samples ending at `end_ts` (oldest first)."""
        return [
            self.sample(deployment_id=deployment_id, project_id=project_id,
                        timestamp=end_ts - (points - 1 - index) * interval_seconds,
                        profile=profile)
            for index in range(max(0, int(points)))
        ]

    def describe(self) -> dict:
        return {"adapter": self.name, "namespace": self.namespace, "live": False,
                "profiles": sorted(self.PROFILES), "memory_limit_mb": self.memory_limit_mb}


_adapter: CloudWatchAdapter = CloudWatchAdapter()


def get_adapter() -> CloudWatchAdapter:
    return _adapter


def set_adapter(adapter: CloudWatchAdapter) -> CloudWatchAdapter:
    """Swap the cloud metrics backend (tests, or a real provider later)."""
    global _adapter
    _adapter = adapter
    return _adapter


def reset_adapter() -> CloudWatchAdapter:
    return set_adapter(CloudWatchAdapter())


# ================================================================ small helpers

def _all(collection: str, flt: dict | None = None) -> list[dict]:
    return db.find(collection, flt, limit=BIG_LIMIT)


def _by_time(rows: list[dict], field: str = "timestamp") -> list[dict]:
    return sorted(rows, key=lambda r: int(r.get(field) or 0))


def window(label: str = "24h", *, end_ts: int | None = None) -> MetricWindow:
    """Resolve "15m" / "6h" / "7d" into a MetricWindow (defaults to 24h)."""
    value = (label or "24h").strip().lower()
    try:
        seconds = max(60, int(value[:-1]) * _WINDOW_UNITS[value[-1]])
    except (KeyError, ValueError, IndexError):
        value, seconds = "24h", 24 * 3600
    end = int(end_ts if end_ts is not None else core.now())
    return MetricWindow(label=value, seconds=seconds, start_ts=end - seconds, end_ts=end)


def thresholds_for(user_id: str) -> dict:
    """Alert thresholds from the owner's `user_settings`, falling back to the defaults."""
    row = db.find_one("user_settings", {"user_id": user_id}) or {}
    merged = dict(DEFAULT_THRESHOLDS)
    for key in ("cpu_threshold_percent", "memory_threshold_percent", "error_rate_threshold"):
        if row.get(key) is not None:
            try:
                merged[key] = float(row[key])
            except (TypeError, ValueError):
                pass
    return merged


# ================================================================ collection

def record_cloud_metric(deployment: dict, *, timestamp: int | None = None,
                        profile: str | None = None) -> dict:
    """Sample the adapter for `deployment` and persist the point in `cloud_metrics`."""
    adapter = get_adapter()
    point = adapter.sample(
        deployment_id=deployment.get("id", ""),
        project_id=deployment.get("project_id", ""),
        timestamp=int(timestamp if timestamp is not None else core.now()),
        profile=profile or adapter.profile_for(deployment),
    )
    return db.insert(CLOUD_METRICS, point)


def backfill_cloud_metrics(deployment: dict, *, points: int = 24,
                           interval_seconds: int = 3600,
                           end_ts: int | None = None) -> list[dict]:
    """Persist a whole historical series for a deployment (idempotent per timestamp)."""
    adapter = get_adapter()
    end = int(end_ts if end_ts is not None else
              (deployment.get("finished_at") or deployment.get("started_at") or core.now()))
    existing = {int(p.get("timestamp") or 0)
                for p in _all(CLOUD_METRICS, {"deployment_id": deployment.get("id", "")})}
    written = []
    for point in adapter.series(deployment_id=deployment.get("id", ""),
                                project_id=deployment.get("project_id", ""),
                                end_ts=end, points=points,
                                interval_seconds=interval_seconds,
                                profile=adapter.profile_for(deployment)):
        if point["timestamp"] in existing:
            continue
        written.append(db.insert(CLOUD_METRICS, point))
    return written


def record_deployment_status(deployment: dict, message: str = "") -> dict:
    """Persist a deployment metric point (status/phase/progress) — same shape the
    build pipeline writes, so both streams merge cleanly on the timeline."""
    return db.insert(DEPLOYMENT_METRICS, {
        "deployment_id": deployment.get("id", ""),
        "project_id": deployment.get("project_id", ""),
        "status": deployment.get("status", ""),
        "phase": deployment.get("phase", ""),
        "progress_percent": deployment.get("progress_percent", 0),
        "sync_state": deployment.get("sync_state", "synced"),
        "message": message or f"status {deployment.get('status', 'unknown')}",
        "timestamp": core.now(),
    })


def collect(deployment: dict, *, message: str = "") -> dict:
    """One collection pass for a deployment: a status point plus a resource sample."""
    return {
        "status_point": record_deployment_status(deployment, message),
        "cloud_point": record_cloud_metric(deployment),
    }


# ================================================================ aggregation

def series(collection: str, flt: dict, *, win: MetricWindow | None = None,
           fallback: int = 24) -> tuple[list[dict], bool]:
    """Sorted points inside `win`. Falls back to the last `fallback` samples when the
    window is empty so an older deployment never renders an empty chart."""
    points = _by_time(_all(collection, flt))
    if win is None:
        return points, True
    inside = [p for p in points if win.contains(p.get("timestamp"))]
    if inside:
        return inside, True
    return points[-fallback:], False


def latest(collection: str, flt: dict) -> dict:
    """The newest point matching `flt` ({} when there is none)."""
    points = _by_time(_all(collection, flt))
    return points[-1] if points else {}


def rollup(points: list[dict], fields: tuple[str, ...] = METRIC_FIELDS) -> MetricRollup:
    """Averages / peaks / minimums across a metric series."""
    if not points:
        return MetricRollup(count=0, averages={f: 0 for f in fields},
                            peaks={f: 0 for f in fields}, minimums={f: 0 for f in fields})
    values = {f: [float(p.get(f) or 0) for p in points] for f in fields}
    return MetricRollup(
        count=len(points),
        averages={f: round(sum(v) / len(v), 2) for f, v in values.items()},
        peaks={f: round(max(v), 2) for f, v in values.items()},
        minimums={f: round(min(v), 2) for f, v in values.items()},
    )


def deployment_metrics(deployment: dict, window_label: str = "24h") -> dict:
    """Real-time snapshot + historical series for one deployment."""
    deployment_id = deployment.get("id", "")
    win = window(window_label)
    cloud_points, applied = series(CLOUD_METRICS, {"deployment_id": deployment_id}, win=win)
    status_points, _ = series(DEPLOYMENT_METRICS, {"deployment_id": deployment_id}, win=win,
                              fallback=20)
    stats = rollup(cloud_points)
    live = cloud_points[-1] if cloud_points else get_adapter().sample(
        deployment_id=deployment_id, project_id=deployment.get("project_id", ""),
        timestamp=core.now(), profile=get_adapter().profile_for(deployment))
    open_failures = [f for f in _all(FAILURE_EVENTS, {"deployment_id": deployment_id})
                     if not f.get("resolved")]
    return {
        "deployment_id": deployment_id,
        "project_id": deployment.get("project_id", ""),
        "window": win.label,
        "window_applied": applied,
        "collected_at": core.iso(),
        "source": get_adapter().describe(),
        "realtime": {
            "status": deployment.get("status", ""),
            "phase": deployment.get("phase", ""),
            "progress_percent": deployment.get("progress_percent", 0),
            "sync_state": deployment.get("sync_state", "synced"),
            "healthy": not open_failures and deployment.get("status") != "failed",
            "open_failures": len(open_failures),
            **{f: live.get(f, 0) for f in METRIC_FIELDS},
        },
        "current": live,
        "points": cloud_points,
        "count": len(cloud_points),
        "status_points": status_points,
        "averages": stats.averages,
        "peak": stats.peaks,
        "minimum": stats.minimums,
        "failures": sorted(open_failures,
                           key=lambda f: int(f.get("detected_at") or 0), reverse=True),
    }


def project_metrics(project: dict, window_label: str = "24h") -> dict:
    """Aggregated cloud metrics + health verdict for a whole project.

    This is the shared implementation behind `/api/metrics/cloud/{project_id}` (defined in
    app.routes.deployments) — import it instead of re-deriving the numbers.
    """
    project_id = project.get("id", "")
    win = window(window_label)
    points, applied = series(CLOUD_METRICS, {"project_id": project_id}, win=win, fallback=48)
    stats = rollup(points)
    limits = thresholds_for(project.get("owner_id", ""))

    memory_percent = round(stats.averages.get("memory_mb", 0)
                           / max(1.0, limits["memory_limit_mb"]) * 100, 2)
    breaches = []
    if stats.averages.get("cpu_percent", 0) > limits["cpu_threshold_percent"]:
        breaches.append("cpu")
    if stats.averages.get("error_rate", 0) > limits["error_rate_threshold"]:
        breaches.append("error_rate")
    if memory_percent > limits["memory_threshold_percent"]:
        breaches.append("memory")

    open_failures = [f for f in _all(FAILURE_EVENTS, {"project_id": project_id})
                     if not f.get("resolved")]
    if breaches or open_failures:
        verdict = "unhealthy" if len(breaches) > 1 or len(open_failures) > 2 else "degraded"
    else:
        verdict = "healthy"
    reasons = [f"{b} above the configured threshold" for b in breaches]
    if open_failures:
        reasons.append(f"{len(open_failures)} unresolved failure event(s)")

    return {
        "project_id": project_id,
        "project_name": project.get("name", ""),
        "window": win.label,
        "window_applied": applied,
        "points": points,
        "count": len(points),
        "current": points[-1] if points else {},
        "averages": stats.averages,
        "peak": stats.peaks,
        "memory_percent": memory_percent,
        "health": {
            "verdict": verdict,
            "breaches": breaches,
            "reasons": reasons or ["all tracked signals are within their thresholds"],
            "open_failures": len(open_failures),
            "thresholds": {
                "cpu_percent": limits["cpu_threshold_percent"],
                "memory_percent": limits["memory_threshold_percent"],
                "error_rate": limits["error_rate_threshold"],
            },
        },
        "source": get_adapter().describe(),
        "checked_at": core.iso(),
    }


# ================================================================ failure detection

def expected_config(project: dict, deployment: dict) -> dict:
    """What this deployment *should* be running right now.

    Drift is "current vs expected": expected comes from the project + its environment,
    current comes from the config frozen into the deployment when it shipped.
    """
    env = db.find_one("environments", {"id": deployment.get("environment_id", "")}) or {}
    version = env.get("version_number")
    if not isinstance(version, int):
        version = 1 if env else 0
    return {
        "region": project.get("region") or "",
        "branch": project.get("branch") or "",
        "runtime": project.get("runtime") or "",
        "environment_id": env.get("id", "") or deployment.get("environment_id", ""),
        "environment_name": env.get("name", "") or "production",
        "environment_version": version,
    }


def current_config(deployment: dict) -> dict:
    """The configuration the deployment actually shipped with."""
    config = dict(deployment.get("config") or {})
    return {
        "region": config.get("region") or deployment.get("region") or "",
        "branch": config.get("branch") or deployment.get("branch") or "",
        "runtime": config.get("runtime") or "",
        "environment_id": config.get("environment_id")
        or deployment.get("environment_id", ""),
        "environment_name": config.get("environment_name") or "production",
        "environment_version": int(config.get("environment_version")
                                   or deployment.get("environment_version") or 0),
    }


def diff_config(current: dict, expected: dict) -> list[dict]:
    """Field-by-field drift, ignoring fields the expectation does not pin down."""
    drift = []
    for field in ("region", "branch", "runtime", "environment_version"):
        want, have = expected.get(field), current.get(field)
        if want in (None, "", 0):
            continue
        if have in (None, ""):
            continue
        if str(want) != str(have):
            drift.append({"field": field, "deployed": have, "expected": want})
    return drift


def detect_container_startup_failure(deployment: dict, logs: list[dict]) -> dict | None:
    """A release that ended failed, or whose logs show the container never came up."""
    if deployment.get("status") == "failed":
        return {
            "failure_type": "container_startup_failure",
            "severity": "critical",
            "detail": deployment.get("error_message")
            or "the build produced no runnable container image",
        }
    for line in logs:
        message = (line.get("message") or "").lower()
        if line.get("level") == "error" and (
                "container" in message or "exited with code" in message
                or "health check" in message):
            return {
                "failure_type": "container_startup_failure",
                "severity": "critical",
                "detail": line.get("message") or "the container failed to start",
            }
    return None


def detect_resource_provisioning_error(deployment: dict, logs: list[dict]) -> dict | None:
    """Region/quota rejections surface as provisioning errors in the log stream."""
    for line in logs:
        message = (line.get("message") or "").lower()
        if line.get("level") == "error" and (
                "provision" in message or "quota" in message or "capacity" in message):
            return {
                "failure_type": "resource_provisioning_error",
                "severity": "high",
                "detail": f"the {deployment.get('region') or 'target'} region rejected the "
                          f"instance request",
            }
    return None


def detect_configuration_drift(project: dict, deployment: dict) -> dict | None:
    """Compare the shipped config against what the project/environment now expects."""
    drift = diff_config(current_config(deployment), expected_config(project, deployment))
    if not drift:
        return None
    parts = [f"{d['field']} is {d['deployed']} but should be {d['expected']}" for d in drift]
    return {
        "failure_type": "configuration_drift",
        "severity": "medium",
        "detail": "; ".join(parts),
        "drift": drift,
    }


def detect_threshold_breaches(deployment: dict, limits: dict) -> list[dict]:
    """Sustained resource/error-rate breaches across the most recent samples."""
    points = _by_time(_all(CLOUD_METRICS, {"deployment_id": deployment.get("id", "")}))[-6:]
    if not points:
        return []
    stats = rollup(points)
    found = []
    if stats.averages["cpu_percent"] > limits["cpu_threshold_percent"]:
        found.append({"failure_type": "cpu_threshold_breach", "severity": "high",
                      "detail": f"cpu averaged {stats.averages['cpu_percent']}% over the last "
                                f"{len(points)} samples"})
    memory_percent = round(stats.averages["memory_mb"]
                           / max(1.0, limits["memory_limit_mb"]) * 100, 2)
    if memory_percent > limits["memory_threshold_percent"]:
        found.append({"failure_type": "memory_threshold_breach", "severity": "high",
                      "detail": f"memory averaged {memory_percent}% of the container limit"})
    if stats.averages["error_rate"] > limits["error_rate_threshold"]:
        found.append({"failure_type": "error_rate_threshold_breach", "severity": "critical",
                      "detail": f"error rate held at {stats.averages['error_rate']}% across "
                                f"{len(points)} samples"})
    return found


def detect_failures(project: dict, deployment: dict, limits: dict | None = None) -> list[dict]:
    """Pure detection — returns candidate failures without writing anything."""
    limits = limits or thresholds_for(project.get("owner_id", ""))
    logs = _all("deployment_logs", {"deployment_id": deployment.get("id", "")})
    found: list[dict] = []
    for candidate in (detect_container_startup_failure(deployment, logs),
                      detect_resource_provisioning_error(deployment, logs),
                      detect_configuration_drift(project, deployment)):
        if candidate:
            found.append(candidate)
    found.extend(detect_threshold_breaches(deployment, limits))
    return found


def open_failures(project_id: str = "", deployment_id: str = "") -> list[dict]:
    flt = {k: v for k, v in (("project_id", project_id),
                             ("deployment_id", deployment_id)) if v}
    rows = [f for f in _all(FAILURE_EVENTS, flt) if not f.get("resolved")]
    return sorted(rows, key=lambda f: int(f.get("detected_at") or 0), reverse=True)


def record_failure(project: dict, deployment: dict, candidate: dict, *,
                   user: dict | None = None, notify: bool = True) -> dict:
    """Persist a FailureEvent, notify the owner and append an audit row.

    Duplicate-safe: an unresolved event of the same type on the same deployment is
    returned untouched instead of being written twice.
    """
    failure_type = candidate.get("failure_type", "container_startup_failure")
    if failure_type not in FAILURE_TYPES:
        failure_type = "container_startup_failure"
    severity = candidate.get("severity", "medium")
    if severity not in FAILURE_SEVERITIES:
        severity = "medium"

    for existing in open_failures(deployment_id=deployment.get("id", "")):
        if existing.get("failure_type") == failure_type:
            return existing

    event = db.insert(FAILURE_EVENTS, {
        "project_id": project.get("id", ""),
        "deployment_id": deployment.get("id", ""),
        "failure_type": failure_type,
        "label": FAILURE_LABELS.get(failure_type, failure_type),
        "severity": severity,
        "detail": candidate.get("detail", ""),
        "detected_at": core.now(),
        "resolved": False,
        "recovery_action": "",
        "created_at": core.iso(),
    })
    if candidate.get("drift"):
        db.update(FAILURE_EVENTS, {"id": event["id"]}, {"drift": candidate["drift"]})
        event["drift"] = candidate["drift"]

    core.log_event(deployment.get("id", ""), f"failure.{failure_type}",
                   project_id=project.get("id", ""), user_id=(user or {}).get("id", ""),
                   details=event["detail"], status=deployment.get("status", ""))
    if notify:
        for target in {project.get("owner_id", ""), (user or {}).get("id", "")}:
            if target:
                core.notify(target, type="failure",
                            severity="error" if severity == "critical" else "warning",
                            title=f"{project.get('name', 'Project')} · "
                                  f"{FAILURE_LABELS.get(failure_type, 'failure detected')}",
                            message=event["detail"],
                            meta={"project_id": project.get("id", ""),
                                  "deployment_id": deployment.get("id", ""),
                                  "failure_id": event["id"],
                                  "failure_type": failure_type})
    core.audit("failure.detected", user=user, resource_type="failure_event",
               resource_id=event["id"], project_id=project.get("id", ""),
               changes={"failure_type": failure_type, "severity": severity,
                        "detail": event["detail"]},
               category="deployment")
    return event


def scan_deployment(project: dict, deployment: dict, *, user: dict | None = None,
                    limits: dict | None = None) -> list[dict]:
    """Detect + record every failure on one deployment."""
    return [record_failure(project, deployment, candidate, user=user)
            for candidate in detect_failures(project, deployment, limits)]


def scan_project(project: dict, *, user: dict | None = None, limit: int = 10) -> list[dict]:
    """Detect + record failures across a project's most relevant deployments."""
    limits = thresholds_for(project.get("owner_id", ""))
    deps = _all("deployments", {"project_id": project.get("id", "")})
    deps.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
    unhealthy = [d for d in deps if d.get("status") in ("failed", "paused")
                 or d.get("sync_state") == "out_of_sync"]
    seen, picked = set(), []
    for dep in deps[:5] + unhealthy:
        if dep["id"] not in seen:
            seen.add(dep["id"])
            picked.append(dep)
    recorded: list[dict] = []
    for dep in picked[:limit]:
        recorded.extend(scan_deployment(project, dep, user=user, limits=limits))
    return recorded


def resolve_failure(failure_id: str, *, recovery_action: str = "",
                    user: dict | None = None) -> dict | None:
    """Mark a failure resolved (the recovery loop in app.routes.deployments also does this)."""
    event = db.find_one(FAILURE_EVENTS, {"id": failure_id})
    if not event:
        return None
    db.update(FAILURE_EVENTS, {"id": failure_id},
              {"resolved": True, "resolved_at": core.now(),
               "recovery_action": recovery_action or event.get("recovery_action", "")})
    core.audit("failure.resolved", user=user, resource_type="failure_event",
               resource_id=failure_id, project_id=event.get("project_id", ""),
               changes={"recovery_action": recovery_action}, category="deployment")
    return db.find_one(FAILURE_EVENTS, {"id": failure_id})
