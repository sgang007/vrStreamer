"""The deploy loop — one-click deployments, git sync, resilient upload, monitoring, settings.

This module owns everything between "developer clicks Deploy" and "the app is live and
watched": the simulated build pipeline, its log stream, git webhook ingestion, chunked
resumable uploads, connectivity resilience, failure detection with automatic recovery, and
the per-user recovery/notification policy that drives it all.

Every simulation here is DETERMINISTIC and offline: the pipeline is a scripted state
machine seeded from the deployment id (no sleeps, no threads, no network), the git
providers are payload parsers, and connectivity is a stored flag the UI can flip to
demonstrate resilience.

Collections owned here
    deployments         {id, project_id, user_id, status, trigger, commit_sha,
                         commit_message, branch, author, environment_id,
                         environment_version, region, started_at, finished_at,
                         duration_seconds, url, error_message, sync_state, retry_count,
                         is_stable, cost_estimate_usd, created_at, phase,
                         progress_percent, config}
    deployment_logs     {id, deployment_id, timestamp, level, message, phase, line_no}
    deployment_status   {id, deployment_id, project_id, status, phase, progress_percent,
                         message, timestamp}
    deployment_attempts {id, deployment_id, attempt_number, status, error_message,
                         retry_count, timestamp, bandwidth_kbps}
    rollback_history    {id, project_id, deployment_id, from_deployment_id,
                         to_deployment_id, reason, outcome, triggered_by, timestamp}
    webhook_deliveries  {id, provider, project_id, event, ref, commit_sha, status,
                         payload_summary, error, received_at}
    webhook_secrets     {id, project_id, secret, provider, created_at}
    deployment_state    {id, project_id, deployment_id, git_commit_hash, git_branch,
                         ide_change_detected, synced_at, drift}
    uploads             {id, user_id, project_id, filename, total_chunks, total_bytes,
                         received_chunks, bytes_received, complete, sha256, created_at}
    upload_chunks       {id, upload_id, chunk_index, size, checksum, data, received_at}
    connectivity_checks {id, online, latency_ms, bandwidth_kbps, degraded, checked_at,
                         timestamp, source, paused_deployments}
    cloud_metrics       {id, deployment_id, project_id, cpu_percent, memory_mb, disk_gb,
                         requests_per_min, error_rate, timestamp}
    failure_events      {id, project_id, deployment_id, failure_type, severity, detail,
                         detected_at, resolved, recovery_action}
    deployment_recovery {id, deployment_id, project_id, action, attempt, status, detail,
                         started_at, finished_at, outcome}
    deployment_actions  {id, user_id, project_id, deployment_id, action, context, target,
                         metadata, timestamp}
    user_settings       {id, user_id, recovery_policy, max_retries, ...}

`deployment_events` is written through core.log_event (declared in app.core).

RBAC: reads need viewer+ on the project; every *mutating* endpoint goes through
`_assert_deploy`, which asks `app.services.permissions` for the `deploy` action, writes a
`category="permission"` audit row on refusal and answers 403 naming the required role. The
git webhook is machine-to-machine — it authenticates with an HMAC signature instead of a
bearer token and acts as the project owner.

Two collaborating services keep this module thin:
    app.services.deploy_sync  git/IDE state alignment (webhook, /sync, deployment-state)
    app.services.metrics      failure detection used by /api/monitoring/scan
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets

import yaml
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import core, db
from app.auth import require_user
from app.services import deploy_sync
from app.services import metrics as metrics_service
from app.services import permissions as permissions_service

router = APIRouter(tags=["deployments"])

# ---------------------------------------------------------------- vocabularies

STATUSES = ("queued", "building", "deploying", "success", "failed", "rolled_back",
            "cancelled", "paused")
IN_FLIGHT = ("queued", "building", "deploying")
TRIGGERS = ("manual", "git_push", "webhook", "auto_recovery", "rollback")
SYNC_STATES = ("synced", "syncing", "out_of_sync", "paused")
LOG_LEVELS = ("info", "warn", "error", "success", "debug")

# The build pipeline as an ordered state machine. `progress` is what /status reports once
# the phase completes, so the dashboard progress bar moves in believable steps.
PHASES = (
    {"key": "resolve_commit", "label": "Resolving commit", "progress": 8},
    {"key": "install_deps", "label": "Installing dependencies", "progress": 28},
    {"key": "build", "label": "Building application", "progress": 55},
    {"key": "push_image", "label": "Pushing image", "progress": 72},
    {"key": "deploy", "label": "Deploying to region", "progress": 88},
    {"key": "health_check", "label": "Running health checks", "progress": 100},
)
PHASE_KEYS = tuple(p["key"] for p in PHASES)
PHASE_BY_KEY = {p["key"]: p for p in PHASES}

RUNTIME_COMMANDS = {
    "python-3.12": ("pip install -r requirements.txt", "python -m compileall -q app"),
    "node-20": ("npm ci --prefer-offline", "npm run build"),
    "go-1.22": ("go mod download", "go build -trimpath ./..."),
}
_DEFAULT_COMMANDS = ("make deps", "make build")

RECOVERY_POLICIES = [
    {"key": "retry_then_rollback", "label": "Retry, then roll back",
     "description": "Retry the failed deploy up to max_retries; if it still fails, roll "
                    "back to the last stable release. The safe default."},
    {"key": "retry_only", "label": "Retry only",
     "description": "Retry the failed deploy up to max_retries and stop. Nothing is ever "
                    "rolled back automatically."},
    {"key": "rollback_only", "label": "Roll back immediately",
     "description": "Skip retries and return to the last stable release as soon as a "
                    "failure is detected."},
    {"key": "manual", "label": "Manual — notify me",
     "description": "Detect and record failures but change nothing; recovery waits for "
                    "you to acknowledge it."},
]
POLICY_KEYS = tuple(p["key"] for p in RECOVERY_POLICIES)

SETTINGS_DEFAULTS = {
    "recovery_policy": "retry_then_rollback",
    "max_retries": 2,
    "retry_backoff_seconds": 30,
    "timeout_seconds": 900,
    "health_check_interval_seconds": 60,
    "cpu_threshold_percent": 85,
    "memory_threshold_percent": 85,
    "error_rate_threshold": 5,
    "auto_pause_on_connectivity_loss": True,
    "notify_email": True,
    "notify_in_app": True,
    "notify_on": {"deploy_success": True, "deploy_failure": True, "sla_breach": True,
                  "recovery": True, "community": False, "billing": True},
}
NOTIFY_KEYS = tuple(SETTINGS_DEFAULTS["notify_on"])

# Inclusive validation ranges for PATCH /api/settings.
SETTINGS_RANGES = {
    "max_retries": (0, 10),
    "retry_backoff_seconds": (1, 600),
    "timeout_seconds": (30, 3600),
    "health_check_interval_seconds": (5, 3600),
    "cpu_threshold_percent": (1, 100),
    "memory_threshold_percent": (1, 100),
    "error_rate_threshold": (1, 100),
}

DEFAULT_LATENCY_MS = 46
DEFAULT_BANDWIDTH_KBPS = 8400
PROBE_INTERVAL_SECONDS = 15
BIG_LIMIT = 100_000


# ================================================================ pydantic bodies

class DeployIn(BaseModel):
    project_id: str = Field(min_length=1)
    branch: str | None = None
    commit_sha: str | None = None
    commit_message: str | None = None
    environment_id: str | None = None
    trigger: str = "manual"
    simulate_failure: bool = False


class RetryIn(BaseModel):
    simulate_failure: bool = False
    reason: str = ""


class RollbackIn(BaseModel):
    reason: str = ""


class CancelIn(BaseModel):
    reason: str = ""


class UploadInitIn(BaseModel):
    filename: str = Field(min_length=1)
    total_chunks: int = Field(ge=1, le=10_000)
    total_bytes: int = 0
    project_id: str = ""


class UploadChunkIn(BaseModel):
    upload_id: str = Field(min_length=1)
    chunk_index: int = Field(ge=0)
    total_chunks: int | None = None
    data: str = ""
    checksum: str = ""


class ConnectivityIn(BaseModel):
    online: bool
    latency_ms: int | None = None
    bandwidth_kbps: int | None = None


class ScanIn(BaseModel):
    project_id: str = ""


class IdeChangeIn(BaseModel):
    """An edit the IDE plugin observed in the developer's workspace."""

    project_id: str = Field(min_length=1)
    deployment_id: str = ""
    files: list[str] = Field(default_factory=list)
    summary: str = ""
    branch: str = ""
    commit_sha: str = ""
    dirty: bool = True


class ValidateConfigIn(BaseModel):
    content: str = ""
    format: str = "auto"
    project_id: str = ""
    deployment_id: str = ""


class ActionIn(BaseModel):
    action: str = Field(min_length=1)
    project_id: str = ""
    deployment_id: str = ""
    context: str = ""
    target: str = ""
    metadata: dict = Field(default_factory=dict)


class SettingsIn(BaseModel):
    recovery_policy: str | None = None
    max_retries: int | None = None
    retry_backoff_seconds: int | None = None
    timeout_seconds: int | None = None
    health_check_interval_seconds: int | None = None
    cpu_threshold_percent: float | None = None
    memory_threshold_percent: float | None = None
    error_rate_threshold: float | None = None
    auto_pause_on_connectivity_loss: bool | None = None
    notify_email: bool | None = None
    notify_in_app: bool | None = None
    notify_on: dict | None = None


# ================================================================ small helpers

def _all(collection: str, flt: dict | None = None,
         sort: tuple[str, int] | None = None) -> list[dict]:
    """db.find without the 200-row default cap — these collections are query-filtered."""
    return db.find(collection, flt, sort=sort, limit=BIG_LIMIT)


def _rng(*parts: str):
    """A deterministic random stream keyed by stable strings (ids, shas)."""
    import random

    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return random.Random(int(digest[:16], 16))


def _sha(*parts: str) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _project(project_id: str) -> dict:
    return db.find_one("projects", {"id": project_id}) or {}


def _project_names() -> dict[str, str]:
    return {p["id"]: p.get("name", "") for p in _all("projects")}


def _visible_project_ids(user: dict) -> set[str]:
    return {p["id"] for p in core.visible_projects(user)}


def _user(user_id: str) -> dict:
    return db.find_one("users", {"id": user_id}) or {}


def _environment(environment_id: str) -> dict:
    """Environments are owned by another module — always tolerate them being absent."""
    if not environment_id:
        return {}
    return db.find_one("environments", {"id": environment_id}) or {}


def _env_version(env: dict) -> int:
    """Revision of an environment — `app.routes.environments` stores `version_number`."""
    return deploy_sync.env_version(env)


def _default_environment(project_id: str) -> dict:
    rows = _all("environments", {"project_id": project_id}, sort=("created_at", 1))
    for row in rows:
        if (row.get("name") or "").lower() in ("production", "prod"):
            return row
    return rows[0] if rows else {}


def _deployment_view(dep: dict, names: dict[str, str] | None = None) -> dict:
    names = names if names is not None else _project_names()
    return {**dep, "project_name": names.get(dep.get("project_id", ""), "")}


def _get_deployment(deployment_id: str) -> dict:
    return core.get_or_404("deployments", deployment_id, "deployment")


def _assert_permission(user: dict, project_id: str, action: str = "deploy", *,
                       request: Request | None = None, resource_id: str = "",
                       resource_type: str = "deployment") -> str:
    """The one permission gate every mutating deployment endpoint goes through.

    Delegates the verdict to `app.services.permissions` (single action -> role matrix), and
    on refusal records a `category="permission"` audit row *before* raising a 403 whose
    message names the caller's role and the role the action needs.
    """
    verdict = permissions_service.check_permission(user, project_id, action)
    if verdict["reason"] == "project not found":
        raise HTTPException(404, "project not found")
    if not verdict["allowed"]:
        core.audit("permission.denied", user=user, resource_type=resource_type,
                   resource_id=resource_id, project_id=project_id,
                   changes={"action": action, "role": verdict["role"],
                            "min_role": verdict["min_role"], "reason": verdict["reason"]},
                   category="permission", request=request)
        raise HTTPException(403, verdict["reason"])
    return verdict["role"] or "viewer"


def _read_deployment(deployment_id: str, user: dict) -> dict:
    """Load a deployment and assert the caller can read its project (viewer+)."""
    dep = _get_deployment(deployment_id)
    core.assert_role(user, dep.get("project_id", ""), "viewer")
    return dep


def _write_deployment(deployment_id: str, user: dict, request: Request | None = None) -> dict:
    """Load a deployment and assert the caller may deploy on its project (deployer+).

    These routes carry no `{project_id}` path parameter, so the project is resolved from
    the deployment record before the permission check runs.
    """
    dep = _get_deployment(deployment_id)
    _assert_permission(user, dep.get("project_id", ""), "deploy", request=request,
                       resource_id=deployment_id)
    return dep


def _touch(deployment_id: str, changes: dict) -> dict:
    db.update("deployments", {"id": deployment_id}, {**changes, "updated_at": core.now()})
    return db.find_one("deployments", {"id": deployment_id}) or {}


def _should_notify(user_id: str, key: str) -> bool:
    """Honour the recipient's notification preferences (settings screen)."""
    row = db.find_one("user_settings", {"user_id": user_id})
    if not row:
        return True
    if not row.get("notify_in_app", True):
        return False
    return bool((row.get("notify_on") or {}).get(key, True))


def _notify_project(project: dict, actor_id: str, *, key: str, type: str, title: str,
                    message: str, severity: str = "info", meta: dict | None = None) -> None:
    """Notify the actor and (when different) the project owner, respecting preferences."""
    for target in {actor_id, project.get("owner_id", "")}:
        if target and _should_notify(target, key):
            core.notify(target, type=type, severity=severity, title=title,
                        message=message, meta=meta or {})


# ================================================================ build pipeline

def _pipeline_context(dep: dict, project: dict) -> dict:
    """Everything the log templates interpolate — derived, never stored twice."""
    rng = _rng("ctx", dep["id"])
    sha7 = (dep.get("commit_sha") or "0000000")[:7]
    runtime = project.get("runtime") or "node-20"
    install_cmd, build_cmd = RUNTIME_COMMANDS.get(runtime, _DEFAULT_COMMANDS)
    env = _environment(dep.get("environment_id", ""))
    bundle_kb = rng.randint(210, 1480)
    return {
        "sha7": sha7,
        "commit_message": dep.get("commit_message") or "no commit message",
        "author": dep.get("author") or "unknown",
        "branch": dep.get("branch") or project.get("branch") or "main",
        "trigger": dep.get("trigger") or "manual",
        "runtime": runtime,
        "region": dep.get("region") or project.get("region") or "us-east-1",
        "repo": project.get("repo_url") or f"github.com/demo/{project.get('name', 'app')}",
        "project_name": project.get("name") or "app",
        "url": dep.get("url") or f"https://{project.get('name', 'app')}-{sha7}.cloudlaunch.app",
        "env_name": env.get("name") or "production",
        "env_version": dep.get("environment_version") or _env_version(env) or 1,
        "env_vars": int(env.get("variable_count") or len(env.get("variables") or []) or 14),
        "install_cmd": install_cmd,
        "build_cmd": build_cmd,
        "image": f"registry.cloudlaunch.dev/{project.get('name', 'app')}:{sha7}",
        "digest": "sha256:" + _sha(dep["id"], sha7)[:32],
        "modules": rng.randint(120, 940),
        "bundle_kb": bundle_kb,
        "gzip_kb": int(bundle_kb * 0.31) or 1,
        "image_mb": rng.randint(38, 210),
        "instances": rng.choice((2, 2, 3, 4)),
        "revision": f"r{rng.randint(11, 98)}",
        "probe_ms": rng.randint(38, 240),
        "cache_hits": rng.randint(8, 14),
    }


def _phase_lines(phase_key: str, ctx: dict) -> list[tuple[str, str]]:
    """The scripted (level, message) pairs a phase emits on a healthy run."""
    if phase_key == "resolve_commit":
        return [
            ("info", f"Resolving {ctx['branch']}@{ctx['sha7']} from {ctx['repo']}"),
            ("debug", f"$ git fetch --depth=50 origin {ctx['branch']}"),
            ("success", f"Checked out {ctx['sha7']} — {ctx['commit_message']}"),
            ("info", f"Author {ctx['author']} · trigger {ctx['trigger']}"),
        ]
    if phase_key == "install_deps":
        return [
            ("info", f"Runtime detected: {ctx['runtime']}"),
            ("debug", f"Restoring dependency cache (key deps-{ctx['runtime']}-{ctx['sha7']})"),
            ("info", f"$ {ctx['install_cmd']}"),
            ("warn", f"{ctx['cache_hits']} of 16 cache layers reused — cold layers rebuilt"),
            ("success", "Dependencies installed"),
        ]
    if phase_key == "build":
        return [
            ("info", f"$ {ctx['build_cmd']}"),
            ("debug", f"Compiling {ctx['modules']} modules"),
            ("info", f"Bundle {ctx['bundle_kb']} kB (gzip {ctx['gzip_kb']} kB)"),
            ("warn", "Source maps excluded from the production bundle"),
            ("success", "Build completed without errors"),
        ]
    if phase_key == "push_image":
        return [
            ("info", f"Packaging container image {ctx['image']}"),
            ("debug", f"Pushed 6 layers ({ctx['image_mb']} MB) to registry.cloudlaunch.dev"),
            ("success", f"Image digest {ctx['digest']}"),
        ]
    if phase_key == "deploy":
        return [
            ("info", f"Provisioning {ctx['instances']} instances in {ctx['region']}"),
            ("debug", f"Applying environment '{ctx['env_name']}' "
                      f"(v{ctx['env_version']}, {ctx['env_vars']} variables)"),
            ("info", f"Shifting traffic to revision {ctx['revision']}"),
            ("success", f"Release {ctx['revision']} is serving traffic"),
        ]
    if phase_key == "health_check":
        return [
            ("info", f"Probing {ctx['url']}/health"),
            ("debug", f"HTTP 200 in {ctx['probe_ms']} ms"),
            ("success", "Health check passed (3/3 probes)"),
            ("success", f"Deployment live at {ctx['url']}"),
        ]
    return []


def _build_script(dep: dict, project: dict, outcome: str) -> tuple[list[dict], dict]:
    """Return the full log script for `outcome` plus the interpolation context.

    outcome: success | failed | cancelled | in_flight. Failures stop three lines into the
    build phase, cancellations two, and in-flight runs simply stop there with no verdict.
    """
    ctx = _pipeline_context(dep, project)
    full: list[dict] = []
    for phase in PHASE_KEYS:
        for level, message in _phase_lines(phase, ctx):
            full.append({"phase": phase, "level": level, "message": message})

    if outcome == "success":
        script = full
    else:
        keep = {"failed": 3, "cancelled": 2, "in_flight": 3}.get(outcome, 3)
        script, seen = [], 0
        for entry in full:
            if entry["phase"] == "build":
                if seen >= keep:
                    break
                seen += 1
            script.append(entry)
        if outcome == "failed":
            script.append({"phase": "build", "level": "error",
                           "message": f"{ctx['build_cmd']} failed: "
                                      f"module '{ctx['project_name']}/config' not found"})
            script.append({"phase": "build", "level": "error",
                           "message": "Build exited with code 1 — no image was pushed"})
        elif outcome == "cancelled":
            script.append({"phase": "build", "level": "warn",
                           "message": "Cancellation requested — stopping the build runner"})
            script.append({"phase": "build", "level": "warn",
                           "message": "Build cancelled; the previous release keeps serving"})
    return script, ctx


def _write_logs(dep: dict, script: list[dict], started_at: int) -> tuple[int, list[str]]:
    """Persist the script as deployment_logs. Returns (duration_seconds, phases seen)."""
    rng = _rng("clock", dep["id"])
    offset, line_no, phases = 0, 0, []
    for entry in script:
        offset += rng.randint(1, 9)
        line_no += 1
        if entry["phase"] not in phases:
            phases.append(entry["phase"])
        db.insert("deployment_logs", {
            "deployment_id": dep["id"],
            "timestamp": started_at + offset,
            "created_at": core.iso(started_at + offset),
            "level": entry["level"] if entry["level"] in LOG_LEVELS else "info",
            "message": entry["message"],
            "phase": entry["phase"],
            "line_no": line_no,
        })
    return offset + rng.randint(1, 6), phases


def _append_log(deployment_id: str, message: str, *, level: str = "info",
                phase: str = "", ts: int | None = None) -> dict:
    """Append one line after the fact (cancel / pause / rollback annotations)."""
    ts = ts if ts is not None else core.now()
    existing = _all("deployment_logs", {"deployment_id": deployment_id})
    line_no = max((int(r.get("line_no") or 0) for r in existing), default=0) + 1
    return db.insert("deployment_logs", {
        "deployment_id": deployment_id,
        "timestamp": ts,
        "created_at": core.iso(ts),
        "level": level if level in LOG_LEVELS else "info",
        "message": message,
        "phase": phase or "post_deploy",
        "line_no": line_no,
    })


def _snapshot(dep: dict, message: str) -> dict:
    return db.insert("deployment_status", {
        "deployment_id": dep["id"],
        "project_id": dep.get("project_id", ""),
        "status": dep.get("status", ""),
        "phase": dep.get("phase", ""),
        "progress_percent": dep.get("progress_percent", 0),
        "sync_state": dep.get("sync_state", "synced"),
        "message": message,
        "timestamp": core.now(),
    })


def _record_attempt(dep: dict, status: str, *, error_message: str = "",
                    ts: int | None = None) -> dict:
    prior = len(_all("deployment_attempts", {"deployment_id": dep["id"]}))
    return db.insert("deployment_attempts", {
        "deployment_id": dep["id"],
        "attempt_number": prior + 1,
        "status": status,
        "error_message": error_message,
        "retry_count": int(dep.get("retry_count") or 0),
        "timestamp": ts if ts is not None else core.now(),
        "bandwidth_kbps": _connectivity_state()["bandwidth_kbps"],
    })


# ================================================================ connectivity state

def _connectivity_state() -> dict:
    """The authoritative simulated link state (latest /connectivity/simulate flip)."""
    rows = _all("connectivity_checks", {"source": "simulated"}, sort=("timestamp", -1))
    row = rows[0] if rows else None
    if not row:
        return {"online": True, "latency_ms": DEFAULT_LATENCY_MS,
                "bandwidth_kbps": DEFAULT_BANDWIDTH_KBPS, "timestamp": 0}
    return {
        "online": bool(row.get("online", True)),
        "latency_ms": int(row.get("latency_ms") or DEFAULT_LATENCY_MS),
        "bandwidth_kbps": int(row.get("bandwidth_kbps") or DEFAULT_BANDWIDTH_KBPS),
        "timestamp": int(row.get("timestamp") or 0),
    }


def _probe() -> dict:
    """A deterministic health probe: jitter is a pure function of the current minute."""
    state = _connectivity_state()
    minute = core.now() // 60
    jitter = _rng("probe", str(minute))
    if state["online"]:
        latency = max(8, state["latency_ms"] + jitter.randint(-9, 14))
        bandwidth = max(64, state["bandwidth_kbps"] + jitter.randint(-420, 420))
    else:
        latency, bandwidth = 0, 0
    degraded = bool(state["online"] and (latency > 300 or bandwidth < 512))
    paused = [d["id"] for d in _all("deployments", {"sync_state": "paused"})]
    return {
        "online": state["online"],
        "latency_ms": latency,
        "bandwidth_kbps": bandwidth,
        "degraded": degraded,
        "checked_at": core.iso(),
        "timestamp": core.now(),
        "paused_deployments": paused,
    }


# ================================================================ deployment creation

_COMMIT_SUBJECTS = (
    "feat(api): stream large payloads",
    "fix(build): pin the lockfile to the CI runner",
    "chore(deps): bump framework to the latest patch",
    "perf(cache): warm the edge cache on boot",
    "refactor(worker): split the queue consumer",
    "fix(auth): refresh tokens before they expire",
    "feat(ui): add the deployment timeline panel",
)


def _synthetic_commit(project_id: str, seed: str) -> tuple[str, str]:
    sha = _sha("commit", project_id, seed)[:40]
    rng = _rng("subject", sha)
    return sha, rng.choice(_COMMIT_SUBJECTS)


def _finalize(dep: dict, project: dict, outcome: str, ctx: dict, duration: int,
              phases: list[str]) -> dict:
    """Write the terminal status/event/notification for a simulated run."""
    started_at = int(dep.get("started_at") or core.now())
    finished_at = started_at + duration
    last_phase = phases[-1] if phases else "resolve_commit"
    changes: dict = {
        "phase": last_phase,
        "progress_percent": PHASE_BY_KEY[last_phase]["progress"],
        "cost_estimate_usd": round(duration / 60 * 0.0125 + 0.02, 4),
    }
    if outcome == "success":
        changes.update({
            "status": "success", "finished_at": finished_at, "duration_seconds": duration,
            "url": ctx["url"], "error_message": "", "is_stable": True,
            "sync_state": "synced", "progress_percent": 100, "phase": "health_check",
        })
        message = f"Deployed {ctx['sha7']} to {ctx['region']} in {duration}s"
        severity, notify_key, event = "success", "deploy_success", "deployment.succeeded"
    elif outcome == "failed":
        changes.update({
            "status": "failed", "finished_at": finished_at, "duration_seconds": duration,
            "url": "", "is_stable": False, "sync_state": "out_of_sync",
            "error_message": f"build failed during '{ctx['build_cmd']}' (exit code 1)",
        })
        message = f"Build failed for {ctx['sha7']} — no traffic was shifted"
        severity, notify_key, event = "error", "deploy_failure", "deployment.failed"
    elif outcome == "cancelled":
        changes.update({
            "status": "cancelled", "finished_at": finished_at,
            "duration_seconds": duration, "url": "", "is_stable": False,
            "sync_state": "out_of_sync", "error_message": "cancelled by the operator",
        })
        message = f"Deployment of {ctx['sha7']} was cancelled"
        severity, notify_key, event = "warning", "deploy_failure", "deployment.cancelled"
    else:  # in_flight
        changes.update({
            "status": "building", "finished_at": None, "duration_seconds": None,
            "url": "", "error_message": "", "is_stable": False, "sync_state": "syncing",
        })
        message = f"Building {ctx['sha7']} — {PHASE_BY_KEY[last_phase]['label'].lower()}"
        severity, notify_key, event = "info", "deploy_success", "deployment.building"

    dep = _touch(dep["id"], changes)
    core.log_event(dep["id"], event, project_id=dep.get("project_id", ""),
                   user_id=dep.get("user_id", ""), details=message,
                   status=dep.get("status", ""), ts=finished_at)
    _snapshot(dep, message)
    _record_attempt(dep, dep.get("status", ""),
                    error_message=dep.get("error_message", ""), ts=finished_at)
    _notify_project(project, dep.get("user_id", ""), key=notify_key, type="deployment",
                    title=f"{project.get('name', 'Project')} · {dep.get('status')}",
                    message=message, severity=severity,
                    meta={"deployment_id": dep["id"], "project_id": dep.get("project_id", ""),
                          "commit_sha": dep.get("commit_sha", "")})
    return dep


def _simulate(dep: dict, project: dict, outcome: str) -> dict:
    """Run the whole pipeline for `dep`: logs, phase events, terminal state."""
    started_at = int(dep.get("started_at") or core.now())
    script, ctx = _build_script(dep, project, outcome)
    duration, phases = _write_logs(dep, script, started_at)

    core.log_event(dep["id"], "deployment.queued", project_id=dep.get("project_id", ""),
                   user_id=dep.get("user_id", ""),
                   details=f"{dep.get('trigger')} deploy of {ctx['sha7']} on "
                           f"{ctx['branch']} queued",
                   status="queued", ts=started_at)
    step = max(1, duration // max(1, len(phases)))
    for index, phase in enumerate(phases):
        core.log_event(dep["id"], f"phase.{phase}", project_id=dep.get("project_id", ""),
                       user_id=dep.get("user_id", ""),
                       details=PHASE_BY_KEY[phase]["label"],
                       status="running", ts=started_at + index * step)
    return _finalize(dep, project, outcome, ctx, duration, phases)


def _create_deployment(project: dict, *, user: dict, outcome: str = "success",
                       branch: str = "", commit_sha: str = "", commit_message: str = "",
                       author: str = "", environment_id: str = "", trigger: str = "manual",
                       started_at: int | None = None, retry_count: int = 0,
                       request: Request | None = None, extra: dict | None = None) -> dict:
    """Insert a deployment row and immediately run its deterministic pipeline."""
    started_at = started_at if started_at is not None else core.now()
    branch = branch or project.get("branch") or "main"
    if not commit_sha:
        commit_sha, generated = _synthetic_commit(project["id"], f"{started_at}-{branch}")
        commit_message = commit_message or generated
    env = _environment(environment_id) or _default_environment(project["id"])
    dep = db.insert("deployments", {
        "project_id": project["id"],
        "user_id": user.get("id", ""),
        "status": "queued",
        "trigger": trigger if trigger in TRIGGERS else "manual",
        "commit_sha": commit_sha,
        "commit_message": commit_message or "no commit message",
        "branch": branch,
        "author": author or user.get("name") or user.get("email") or "CloudLaunch",
        "environment_id": env.get("id", "") or environment_id,
        "environment_version": _env_version(env),
        "region": project.get("region") or "us-east-1",
        "started_at": started_at,
        "finished_at": None,
        "duration_seconds": None,
        "url": "",
        "error_message": "",
        "sync_state": "syncing",
        "retry_count": retry_count,
        "is_stable": False,
        "cost_estimate_usd": 0.0,
        "phase": "resolve_commit",
        "progress_percent": 0,
        "config": {
            "region": project.get("region") or "us-east-1",
            "runtime": project.get("runtime") or "node-20",
            "environment_id": env.get("id", "") or environment_id,
            "environment_version": _env_version(env),
            "environment_name": env.get("name") or "production",
        },
        "created_at": started_at,
        "updated_at": started_at,
        **(extra or {}),
    })
    dep = _simulate(dep, project, outcome)
    core.audit(f"deployment.{dep.get('status')}", user=user, resource_type="deployment",
               resource_id=dep["id"], project_id=project["id"],
               changes={"commit_sha": commit_sha[:7], "branch": branch,
                        "trigger": dep.get("trigger"), "status": dep.get("status")},
               category="deployment", request=request)
    return dep


# ================================================================ deployments API

@router.get("/api/deployments")
def list_deployments(project_id: str = Query(default=""), status: str = Query(default=""),
                     page: int = 1, page_size: int = 25,
                     user: dict = Depends(require_user)):
    """Deployment history, newest first. Scoped to one project or everything visible."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = _all("deployments", {"project_id": project_id})
    else:
        visible = _visible_project_ids(user)
        rows = [d for d in _all("deployments") if d.get("project_id") in visible]
    if status:
        wanted = {s.strip() for s in status.split(",") if s.strip()}
        rows = [d for d in rows if d.get("status") in wanted]
    rows.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
    names = _project_names()
    payload = core.paginate([_deployment_view(d, names) for d in rows], page, page_size)
    payload["statuses"] = list(STATUSES)
    return payload


@router.post("/api/deployments")
def create_deployment(body: DeployIn, request: Request, user: dict = Depends(require_user)):
    """ONE-CLICK DEPLOY — the product's core action. Requires the `deploy` permission.

    The project comes from the body rather than the path, so the gate is called explicitly
    instead of through `permissions.require_permission("deploy")`.
    """
    _assert_permission(user, body.project_id, "deploy", request=request)
    project = core.get_or_404("projects", body.project_id, "project")
    trigger = (body.trigger or "manual").strip().lower()
    if trigger not in TRIGGERS:
        raise HTTPException(422, f"unknown trigger '{trigger}' — choose one of "
                                 f"{', '.join(TRIGGERS)}")
    dep = _create_deployment(
        project, user=user, outcome="failed" if body.simulate_failure else "success",
        branch=(body.branch or "").strip(), commit_sha=(body.commit_sha or "").strip(),
        commit_message=(body.commit_message or "").strip(),
        environment_id=(body.environment_id or "").strip(), trigger=trigger,
        request=request)
    return _deployment_view(dep)


@router.get("/api/rollbacks")
def list_rollbacks(project_id: str = Query(default=""), user: dict = Depends(require_user)):
    """Rollback history, newest first — the audit trail behind every restored release."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = _all("rollback_history", {"project_id": project_id})
    else:
        visible = _visible_project_ids(user)
        rows = [r for r in _all("rollback_history") if r.get("project_id") in visible]
    rows.sort(key=lambda r: int(r.get("timestamp") or 0), reverse=True)
    names = _project_names()
    return [{**r, "project_name": names.get(r.get("project_id", ""), "")} for r in rows]


# ================================================================ user-action monitoring
# Every meaningful thing a developer does in the deploy surface lands in one collection so
# the studio can replay a session and the tutor can see what the user was doing when a
# deployment broke. Writing an action never fails a request.

ACTION_CONTEXTS = ("deployment_config", "deployments", "logs", "environment", "editor",
                   "monitoring", "general")


def record_action(user: dict, action: str, *, project_id: str = "", deployment_id: str = "",
                  context: str = "general", target: str = "",
                  metadata: dict | None = None) -> dict:
    """Append one real-time user-action row. Shared by the API and by validate-config."""
    try:
        return db.insert("deployment_actions", {
            "user_id": (user or {}).get("id", ""),
            "project_id": project_id or "",
            "deployment_id": deployment_id or "",
            "action": (action or "").strip() or "unknown",
            "context": context if context in ACTION_CONTEXTS else "general",
            "target": target or "",
            "metadata": metadata or {},
            "timestamp": core.now(),
            "created_at": core.iso(),
        })
    except Exception:  # pragma: no cover - monitoring must never break the request
        return {}


@router.post("/api/deployments/actions", summary="Record a deployment-surface user action")
def create_deployment_action(body: ActionIn, request: Request,
                             user: dict = Depends(require_user)):
    """Record a user action from the studio (button press, edit, filter, validation…).

    Writing into a project's action stream is part of the deployment workflow, so it needs
    the `deploy` permission; reading the stream back (GET) only needs `viewer`.
    """
    project_id = (body.project_id or "").strip()
    deployment_id = (body.deployment_id or "").strip()
    if deployment_id:
        dep = db.find_one("deployments", {"id": deployment_id})
        if not dep:
            raise HTTPException(404, "deployment not found")
        project_id = project_id or dep.get("project_id", "")
    if project_id:
        _assert_permission(user, project_id, "deploy", request=request,
                           resource_id=deployment_id, resource_type="deployment_action")
    row = record_action(user, body.action, project_id=project_id,
                        deployment_id=deployment_id,
                        context=(body.context or "general").strip().lower(),
                        target=body.target, metadata=body.metadata)
    if not row:
        raise HTTPException(500, "could not record the action")
    return row


@router.get("/api/deployments/actions")
def list_deployment_actions(project_id: str = Query(default=""),
                            deployment_id: str = Query(default=""),
                            action: str = Query(default=""),
                            page: int = 1, page_size: int = 25,
                            user: dict = Depends(require_user)):
    """The user's action stream, newest first — filterable and paginated."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = _all("deployment_actions", {"project_id": project_id})
    else:
        visible = _visible_project_ids(user)
        rows = [r for r in _all("deployment_actions")
                if not r.get("project_id") or r.get("project_id") in visible]
    if deployment_id:
        rows = [r for r in rows if r.get("deployment_id") == deployment_id]
    if action:
        wanted = {a.strip() for a in action.split(",") if a.strip()}
        rows = [r for r in rows if r.get("action") in wanted]
    # `timestamp` is whole seconds, so two actions in the same second would order
    # arbitrarily — the microsecond-precision `created_at` breaks the tie deterministically.
    rows.sort(key=lambda r: (int(r.get("timestamp") or 0), str(r.get("created_at") or "")),
              reverse=True)
    payload = core.paginate(rows, page, page_size)
    payload["actions"] = sorted({r.get("action", "") for r in rows if r.get("action")})
    return payload


# ================================================================ config validation
# A deterministic linter for deployment manifests. Parses YAML or JSON, then walks a fixed
# rule set; every finding names the offending line and carries a concrete fix.

CONFIG_FORMATS = ("yaml", "json", "auto")

REQUIRED_TOP_LEVEL = ("runtime", "build", "start")
RECOMMENDED_TOP_LEVEL = ("name", "region")

# Provided by the platform at boot — referencing them without declaring them is correct.
PLATFORM_VARS = {"PORT", "HOME", "PATH", "PWD", "HOSTNAME", "USER", "LANG", "TZ",
                 "CLOUDLAUNCH_REGION", "CLOUDLAUNCH_DEPLOYMENT_ID"}

SECRET_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|apikey|private[_-]?key|credential|dsn)",
    re.IGNORECASE)
# ${VAR}, $VAR — the two forms a shell/compose file expands.
ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)[^}]*\}|\$([A-Za-z_][A-Za-z0-9_]*)")
PLACEHOLDER_HINTS = ("changeme", "change-me", "replace", "your-", "your_", "xxx", "todo",
                     "placeholder", "example", "dummy", "<", "***", "redacted", "secret-here")

HEALTHCHECK_KEYS = ("healthcheck", "health_check", "health", "livenessprobe",
                    "liveness_probe", "readinessprobe", "readiness_probe")
RESOURCE_KEYS = ("resources", "limits", "cpu", "memory", "mem_limit", "cpus")


def _finding(line: int, severity: str, code: str, message: str, suggestion: str) -> dict:
    return {"line": int(line or 0), "severity": severity, "code": code,
            "message": message, "suggestion": suggestion}


def _line_of(lines: list[str], *needles: str) -> int:
    """1-based line number of the first line mentioning any needle (0 = whole document)."""
    for index, text in enumerate(lines):
        lowered = text.lower()
        if any(n and n.lower() in lowered for n in needles):
            return index + 1
    return 0


def _detect_format(content: str, requested: str) -> str:
    requested = (requested or "auto").strip().lower()
    if requested in ("yaml", "json"):
        return requested
    stripped = content.strip()
    return "json" if stripped[:1] in ("{", "[") else "yaml"


def _parse_config(content: str, fmt: str) -> tuple[object, dict | None]:
    """Return (parsed, syntax_error_finding). The line number comes from the parser."""
    try:
        if fmt == "json":
            return json.loads(content), None
        return yaml.safe_load(content), None
    except json.JSONDecodeError as exc:
        return None, _finding(
            exc.lineno, "error", "syntax_error",
            f"The document is not valid JSON: {exc.msg} (column {exc.colno}).",
            "Check for a trailing comma, an unquoted key or a missing brace on this line.")
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        return None, _finding(
            (mark.line + 1) if mark else 0, "error", "syntax_error",
            f"The document is not valid YAML: {problem}.",
            "YAML is indentation-sensitive — use spaces (never tabs), keep sibling keys at "
            "the same indent, and quote any value containing `:` or `#`.")


def _declared_env_keys(parsed: dict) -> set[str]:
    """Keys under `env:` — accepts a mapping, a `KEY=value` list or a list of {name,value}."""
    keys: set[str] = set()
    for container in ("env", "environment", "env_vars"):
        block = parsed.get(container)
        if isinstance(block, dict):
            keys |= {str(k) for k in block}
        elif isinstance(block, list):
            for item in block:
                if isinstance(item, str):
                    keys.add(item.split("=", 1)[0].strip())
                elif isinstance(item, dict):
                    for key in ("name", "key"):
                        if item.get(key):
                            keys.add(str(item[key]))
    return keys


def _walk(node, path: str = ""):
    """Yield (dotted_path, key, value) for every scalar leaf in the parsed document."""
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if isinstance(value, (dict, list)):
                yield from _walk(value, child)
            else:
                yield child, str(key), value
    elif isinstance(node, list):
        for index, value in enumerate(node):
            child = f"{path}[{index}]"
            if isinstance(value, (dict, list)):
                yield from _walk(value, child)
            else:
                yield child, "", value


def _is_placeholder(value: str) -> bool:
    text = value.strip()
    if not text or ENV_REF_RE.search(text):
        return True
    lowered = text.lower()
    return any(hint in lowered for hint in PLACEHOLDER_HINTS)


def _has_key(node, names: tuple[str, ...]) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower().replace("-", "_") in names:
                return True
            if _has_key(value, names):
                return True
    elif isinstance(node, list):
        return any(_has_key(item, names) for item in node)
    return False


def validate_deployment_config(content: str, fmt: str = "auto") -> dict:
    """Lint one deployment manifest — pure, deterministic, no I/O."""
    lines = content.splitlines()
    resolved = _detect_format(content, fmt)
    findings: list[dict] = []

    if not content.strip():
        findings.append(_finding(
            0, "error", "empty_config", "The configuration is empty.",
            "Paste your cloudlaunch.yaml (or the JSON equivalent) — at minimum it needs "
            "`runtime`, `build` and `start`."))
        return {"valid": False, "format": resolved, "parsed": None,
                "errors": findings, "warnings": [], "suggestions": [], "score": 0}

    parsed, syntax_error = _parse_config(content, resolved)
    if syntax_error is not None:
        return {"valid": False, "format": resolved, "parsed": None,
                "errors": [syntax_error], "warnings": [], "suggestions": [], "score": 0}

    if not isinstance(parsed, dict):
        return {
            "valid": False, "format": resolved, "parsed": parsed,
            "errors": [_finding(
                1, "error", "not_a_mapping",
                f"The document parses to a {type(parsed).__name__}, not a set of top-level "
                "keys.",
                "A deployment config is a mapping — start the file with `runtime: …` rather "
                "than a list or a bare value.")],
            "warnings": [], "suggestions": [], "score": 0,
        }

    normalised = {str(k).lower().replace("-", "_"): v for k, v in parsed.items()}

    # ---- required + recommended top-level keys
    for key in REQUIRED_TOP_LEVEL:
        if not normalised.get(key):
            findings.append(_finding(
                0, "error", "missing_required_key",
                f"Required top-level key `{key}` is missing.",
                {
                    "runtime": "Add `runtime: python-3.12` (see GET /api/runtimes for the "
                               "ids CloudLaunch accepts).",
                    "build": "Add the command that produces your artefact, e.g. "
                             "`build: npm ci && npm run build`.",
                    "start": "Add the command that boots the service and binds "
                             "`0.0.0.0:$PORT`, e.g. `start: uvicorn app.main:app --host "
                             "0.0.0.0 --port $PORT`.",
                }[key]))
    for key in RECOMMENDED_TOP_LEVEL:
        if not normalised.get(key):
            findings.append(_finding(
                0, "warning", "missing_metadata_key",
                f"Top-level key `{key}` is not set, so CloudLaunch has to guess it.",
                f"Add `{key}: …` — "
                + ("naming the service keeps deployments and logs readable."
                   if key == "name" else
                   "pick a region close to your users, e.g. `region: us-east-1`.")))

    # ---- environment variables referenced but never declared
    declared = _declared_env_keys(normalised)
    seen: set[str] = set()
    for index, text in enumerate(lines):
        for match in ENV_REF_RE.finditer(text):
            name = match.group(1) or match.group(2)
            if not name or name in seen:
                continue
            seen.add(name)
            if name in PLATFORM_VARS or name in declared:
                continue
            findings.append(_finding(
                index + 1, "error", "undeclared_env_var",
                f"`{match.group(0)}` is referenced here but `{name}` is not declared under "
                "`env:`.",
                f"Add `{name}` to the `env:` block (or set it as a secret on the "
                f"environment) — an undeclared variable expands to an empty string at boot."))

    # ---- hardcoded secrets
    for path, key, value in _walk(normalised):
        if not key or not SECRET_KEY_RE.search(key) or not isinstance(value, str):
            continue
        if _is_placeholder(value):
            continue
        findings.append(_finding(
            _line_of(lines, f"{key}:", f'"{key}"'), "error", "hardcoded_secret",
            f"`{path}` holds a literal secret value in the config file.",
            f"Replace the literal with `${{{key.upper()}}}` and store the real value as a "
            "secret environment variable — anything committed here is in your git history "
            "forever."))

    # ---- healthcheck
    if not _has_key(normalised, HEALTHCHECK_KEYS):
        findings.append(_finding(
            0, "warning", "missing_healthcheck",
            "No healthcheck is configured, so a process that boots but cannot serve traffic "
            "is still reported healthy.",
            "Add `healthcheck:\\n  path: /healthz\\n  interval_seconds: 30` and expose a "
            "route that returns 200 only when your dependencies are reachable."))

    # ---- floating image tags
    for path, key, value in _walk(normalised):
        if not isinstance(value, str):
            continue
        text = value.strip()
        is_image_field = key.lower() in ("image", "tag", "from", "base_image")
        if text.endswith(":latest") or (is_image_field and text.lower() == "latest"):
            findings.append(_finding(
                _line_of(lines, text), "warning", "latest_image_tag",
                f"`{path}` pins the floating `latest` tag.",
                "Pin an immutable tag or digest (e.g. `:1.27.3` or `@sha256:…`) so a rebuild "
                "next month deploys the same image you tested today."))
        elif is_image_field and text and ":" not in text and "@" not in text:
            findings.append(_finding(
                _line_of(lines, text), "warning", "latest_image_tag",
                f"`{path}` has no tag, which resolves to `latest`.",
                f"Write `{text}:<explicit-version>` so the build is reproducible."))

    # ---- resource limits
    if not _has_key(normalised, RESOURCE_KEYS):
        findings.append(_finding(
            0, "warning", "missing_resource_limits",
            "No CPU or memory limits are declared — the scheduler falls back to 256Mi, which "
            "builds fine and then OOM-kills under load.",
            "Add `resources:\\n  cpu: 0.5\\n  memory: 512Mi` sized from the p95 you see on "
            "the deployment metrics page."))

    # ---- informational polish
    if not _has_key(normalised, ("dockerignore", "ignore")) and normalised.get("build"):
        findings.append(_finding(
            0, "info", "suggest_dockerignore",
            "No ignore list is declared, so `.git`, `node_modules` and local `.env` files are "
            "shipped into the build context.",
            "Commit a `.dockerignore` with `.git`, `node_modules`, `.venv` and `.env` to cut "
            "build time and avoid leaking local secrets."))
    start_command = str(normalised.get("start") or "")
    if start_command and ("127.0.0.1" in start_command or "localhost" in start_command):
        findings.append(_finding(
            _line_of(lines, "start"), "warning", "loopback_bind",
            "The start command binds a loopback address, so the health check can never reach "
            "the process.",
            "Bind `0.0.0.0` and read the injected `$PORT` instead of a hard-coded host."))
    elif start_command and "$PORT" not in start_command and "${PORT}" not in start_command:
        findings.append(_finding(
            _line_of(lines, "start"), "info", "suggest_port_env",
            "The start command does not read `$PORT`.",
            "CloudLaunch injects `$PORT` at boot — bind it rather than a fixed port number."))

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    suggestions = [f for f in findings if f["severity"] == "info"]
    score = max(0, 100 - 25 * len(errors) - 8 * len(warnings) - 2 * len(suggestions))
    return {
        "valid": not errors,
        "format": resolved,
        "parsed": parsed,
        "errors": errors,
        "warnings": warnings,
        "suggestions": suggestions,
        "score": score,
    }


@router.post("/api/deployments/validate-config")
def validate_config(body: ValidateConfigIn, user: dict = Depends(require_user)):
    """Lint a deployment manifest before it ever reaches a build agent."""
    fmt = (body.format or "auto").strip().lower()
    if fmt not in CONFIG_FORMATS:
        raise HTTPException(422, f"format must be one of {', '.join(CONFIG_FORMATS)}")
    project_id = (body.project_id or "").strip()
    if project_id:
        core.assert_role(user, project_id, "viewer")
    deployment_id = (body.deployment_id or "").strip()
    if deployment_id:
        _read_deployment(deployment_id, user)

    report = validate_deployment_config(body.content or "", fmt)
    report["summary"] = (
        f"{len(report['errors'])} error(s), {len(report['warnings'])} warning(s), "
        f"{len(report['suggestions'])} suggestion(s) — config score {report['score']}/100.")
    record_action(user, "config_validated", project_id=project_id,
                  deployment_id=deployment_id, context="deployment_config",
                  target=report["format"],
                  metadata={"valid": report["valid"], "score": report["score"],
                            "errors": len(report["errors"]),
                            "warnings": len(report["warnings"]),
                            "codes": sorted({f["code"] for f in report["errors"]
                                             + report["warnings"]})})
    return report


@router.get("/api/deployments/{deployment_id}")
def get_deployment(deployment_id: str, user: dict = Depends(require_user)):
    dep = _read_deployment(deployment_id, user)
    project = _project(dep.get("project_id", ""))
    return {
        **_deployment_view(dep),
        "project": {"id": project.get("id", ""), "name": project.get("name", ""),
                    "repo_url": project.get("repo_url", ""),
                    "runtime": project.get("runtime", ""),
                    "region": project.get("region", "")},
        "log_count": len(_all("deployment_logs", {"deployment_id": deployment_id})),
        "attempt_count": len(_all("deployment_attempts", {"deployment_id": deployment_id})),
    }


@router.get("/api/deployments/{deployment_id}/status")
def deployment_status(deployment_id: str, user: dict = Depends(require_user)):
    """Polling endpoint for the dashboard progress bar and the IDE panel."""
    dep = _read_deployment(deployment_id, user)
    status = dep.get("status", "queued")
    phase = dep.get("phase") or "resolve_commit"
    label = PHASE_BY_KEY.get(phase, PHASES[0])["label"]
    messages = {
        "success": f"Live at {dep.get('url') or 'the project URL'}",
        "failed": dep.get("error_message") or "Deployment failed",
        "cancelled": "Cancelled — the previous release is still serving",
        "rolled_back": "Rolled back to the last stable release",
        "paused": "Paused — waiting for connectivity to return",
    }
    return {
        "deployment_id": dep["id"],
        "status": status,
        "phase": phase,
        "phase_label": label,
        "progress_percent": int(dep.get("progress_percent") or 0),
        "sync_state": dep.get("sync_state") or "synced",
        "message": messages.get(status, f"{label} ({dep.get('progress_percent', 0)}%)"),
        "updated_at": core.iso(int(dep.get("updated_at") or dep.get("started_at") or 0)),
        "is_paused": dep.get("sync_state") == "paused" or status == "paused",
    }


@router.get("/api/deployments/{deployment_id}/logs")
def deployment_logs(deployment_id: str, after: int = Query(default=0),
                    level: str = Query(default=""), user: dict = Depends(require_user)):
    """Tailable log stream — pass the last line_no you saw as `after`."""
    dep = _read_deployment(deployment_id, user)
    rows = _all("deployment_logs", {"deployment_id": deployment_id})
    rows.sort(key=lambda r: int(r.get("line_no") or 0))
    last_line_no = max((int(r.get("line_no") or 0) for r in rows), default=0)
    if after:
        rows = [r for r in rows if int(r.get("line_no") or 0) > int(after)]
    if level:
        wanted = {lvl.strip() for lvl in level.split(",") if lvl.strip()}
        unknown = wanted - set(LOG_LEVELS)
        if unknown:
            raise HTTPException(422, f"unknown log level '{sorted(unknown)[0]}' — choose "
                                     f"from {', '.join(LOG_LEVELS)}")
        rows = [r for r in rows if r.get("level") in wanted]
    return {
        "deployment_id": deployment_id,
        "items": rows,
        "count": len(rows),
        "last_line_no": last_line_no,
        "status": dep.get("status", ""),
        "streaming": dep.get("status") in IN_FLIGHT,
        "levels": list(LOG_LEVELS),
    }


@router.get("/api/deployments/{deployment_id}/events")
def deployment_events(deployment_id: str, user: dict = Depends(require_user)):
    _read_deployment(deployment_id, user)
    rows = _all("deployment_events", {"deployment_id": deployment_id})
    rows.sort(key=lambda r: int(r.get("timestamp") or 0), reverse=True)
    return rows


@router.get("/api/deployments/{deployment_id}/attempts")
def deployment_attempts(deployment_id: str, user: dict = Depends(require_user)):
    """Every attempt made for this deployment — deploy, retry, pause and resume."""
    _read_deployment(deployment_id, user)
    rows = _all("deployment_attempts", {"deployment_id": deployment_id})
    rows.sort(key=lambda r: int(r.get("attempt_number") or 0))
    return rows


@router.get("/api/deployments/{deployment_id}/summary")
def deployment_summary(deployment_id: str, user: dict = Depends(require_user)):
    """Template-driven post-deployment debrief (no AI call — derived from logs + config)."""
    dep = _read_deployment(deployment_id, user)
    project = _project(dep.get("project_id", ""))
    logs = _all("deployment_logs", {"deployment_id": deployment_id})
    warnings = [line for line in logs if line.get("level") == "warn"]
    errors = [line for line in logs if line.get("level") == "error"]
    config = dep.get("config") or {}
    sha7 = (dep.get("commit_sha") or "")[:7]
    duration = dep.get("duration_seconds")
    status = dep.get("status", "")

    headlines = {
        "success": f"{project.get('name', 'Your app')} shipped {sha7} to "
                   f"{dep.get('region', '')} in {duration}s",
        "failed": f"{project.get('name', 'Your app')} could not build {sha7} — "
                  f"the previous release is still live",
        "cancelled": f"You cancelled {sha7} before it reached production",
        "rolled_back": f"{sha7} was rolled back to the last stable release",
        "paused": f"{sha7} is paused waiting for connectivity",
    }
    learnings = [
        f"The pipeline ran {len({line.get('phase') for line in logs})} phases and produced "
        f"{len(logs)} log lines.",
        f"Triggered by {dep.get('trigger', 'manual')} on branch {dep.get('branch', 'main')}.",
    ]
    if warnings:
        learnings.append(f"{len(warnings)} warning(s) worth reading — the first was "
                         f"\"{warnings[0].get('message', '')}\".")
    if errors:
        learnings.append(f"The build stopped at the '{errors[0].get('phase', 'build')}' "
                         f"phase: {errors[0].get('message', '')}")
    if int(dep.get("retry_count") or 0):
        learnings.append(f"This was retry #{dep.get('retry_count')} of the same commit.")
    if status == "success":
        learnings.append(f"Estimated build cost ${dep.get('cost_estimate_usd', 0)} — "
                         f"roughly {round((duration or 0) / 60, 1)} build minutes.")

    next_steps = {
        "success": [f"Open {dep.get('url', '')} and click through the critical path.",
                    "Watch CPU, memory and error rate for the next 15 minutes.",
                    "Tag this commit — it is now your rollback target."],
        "failed": ["Read the error lines in the build phase of the log.",
                   "Fix the build locally, then use Retry to re-run the same commit.",
                   "If you need production green now, roll back to the last stable release."],
        "cancelled": ["Re-run the deploy when you are ready — nothing was changed.",
                      "Check whether the cancellation left an in-progress upload to resume."],
        "rolled_back": ["Confirm the restored release is healthy.",
                        "Reproduce the failure locally before redeploying the bad commit."],
    }.get(status, ["Wait for the run to finish, then re-open this summary."])

    highlights = [
        {"label": "Commit", "value": f"{sha7} — {dep.get('commit_message', '')}"},
        {"label": "Branch", "value": dep.get("branch", "")},
        {"label": "Runtime", "value": config.get("runtime") or project.get("runtime", "")},
        {"label": "Region", "value": dep.get("region", "")},
        {"label": "Environment", "value": f"{config.get('environment_name', 'production')} "
                                          f"(v{config.get('environment_version', 1)})"},
        {"label": "Trigger", "value": dep.get("trigger", "manual")},
        {"label": "Sync state", "value": dep.get("sync_state", "synced")},
        {"label": "Estimated cost", "value": f"${dep.get('cost_estimate_usd', 0)}"},
    ]
    return {
        "deployment_id": deployment_id,
        "headline": headlines.get(status, f"Deployment {sha7} is {status}"),
        "key_learnings": learnings,
        "config_highlights": highlights,
        "next_steps": next_steps,
        "duration_seconds": duration,
        "status": status,
        "warning_count": len(warnings),
        "error_count": len(errors),
    }


@router.post("/api/deployments/{deployment_id}/cancel")
def cancel_deployment(deployment_id: str, request: Request, body: CancelIn | None = None,
                      user: dict = Depends(require_user)):
    """Stop an in-flight deployment. The previously live release keeps serving."""
    dep = _write_deployment(deployment_id, user, request)
    if dep.get("status") not in IN_FLIGHT and dep.get("status") != "paused":
        raise HTTPException(400, f"deployment is already {dep.get('status')} — only queued, "
                                 f"building, deploying or paused runs can be cancelled")
    project = _project(dep.get("project_id", ""))
    reason = ((body.reason if body else "") or "").strip() or "cancelled from the dashboard"
    ts = core.now()
    _append_log(deployment_id, f"Cancellation requested by {user.get('email', 'operator')}",
                level="warn", phase=dep.get("phase") or "build", ts=ts)
    _append_log(deployment_id, f"Build cancelled — {reason}", level="warn",
                phase=dep.get("phase") or "build", ts=ts)
    started_at = int(dep.get("started_at") or ts)
    dep = _touch(deployment_id, {
        "status": "cancelled", "finished_at": ts, "duration_seconds": max(1, ts - started_at),
        "sync_state": "out_of_sync", "is_stable": False, "error_message": reason,
    })
    core.log_event(deployment_id, "deployment.cancelled", project_id=dep.get("project_id", ""),
                   user_id=user["id"], details=reason, status="cancelled")
    _snapshot(dep, f"Cancelled — {reason}")
    _record_attempt(dep, "cancelled", error_message=reason)
    _notify_project(project, user["id"], key="deploy_failure", type="deployment",
                    severity="warning",
                    title=f"{project.get('name', 'Project')} · deploy cancelled",
                    message=f"{(dep.get('commit_sha') or '')[:7]} was cancelled — {reason}",
                    meta={"deployment_id": deployment_id})
    core.audit("deployment.cancelled", user=user, resource_type="deployment",
               resource_id=deployment_id, project_id=dep.get("project_id", ""),
               changes={"reason": reason}, category="deployment", request=request)
    return _deployment_view(dep)


@router.post("/api/deployments/{deployment_id}/retry")
def retry_deployment(deployment_id: str, request: Request, body: RetryIn | None = None,
                     user: dict = Depends(require_user)):
    """Re-run the same commit as a brand new deployment, carrying the retry counter."""
    dep = _write_deployment(deployment_id, user, request)
    project = core.get_or_404("projects", dep.get("project_id", ""), "project")
    simulate_failure = bool(body.simulate_failure) if body else False
    retry = _create_deployment(
        project, user=user, outcome="failed" if simulate_failure else "success",
        branch=dep.get("branch", ""), commit_sha=dep.get("commit_sha", ""),
        commit_message=dep.get("commit_message", ""), author=dep.get("author", ""),
        environment_id=dep.get("environment_id", ""), trigger=dep.get("trigger", "manual"),
        retry_count=int(dep.get("retry_count") or 0) + 1, request=request,
        extra={"retried_from": deployment_id})
    core.log_event(deployment_id, "deployment.retried", project_id=project["id"],
                   user_id=user["id"],
                   details=f"retry #{retry.get('retry_count')} started as {retry['id']}",
                   status=dep.get("status", ""))
    _touch(deployment_id, {"retried_by": retry["id"]})
    return {**_deployment_view(retry), "retried_from": deployment_id,
            "retry_count": retry.get("retry_count")}


def _last_stable(project_id: str, before: dict | None = None) -> dict | None:
    """The newest successful, still-stable deployment to roll back to."""
    rows = [d for d in _all("deployments", {"project_id": project_id})
            if d.get("status") == "success" and d.get("is_stable")]
    if before:
        rows = [d for d in rows
                if d["id"] != before["id"]
                and int(d.get("started_at") or 0) <= int(before.get("started_at") or 0)]
    rows.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
    return rows[0] if rows else None


@router.post("/api/deployments/{deployment_id}/rollback")
def rollback_deployment(deployment_id: str, request: Request, body: RollbackIn | None = None,
                        user: dict = Depends(require_user)):
    """Restore the previous stable release and record why."""
    dep = _write_deployment(deployment_id, user, request)
    project = core.get_or_404("projects", dep.get("project_id", ""), "project")
    target = _last_stable(project["id"], before=dep)
    if not target:
        raise HTTPException(404, "no earlier stable deployment to roll back to — this "
                                 "project has no successful release before this one")
    reason = ((body.reason if body else "") or "").strip() or "manual rollback from the dashboard"

    _append_log(deployment_id,
                f"Rolling back to {(target.get('commit_sha') or '')[:7]} — {reason}",
                level="warn", phase="post_deploy")
    dep = _touch(deployment_id, {"status": "rolled_back", "is_stable": False,
                                 "sync_state": "out_of_sync",
                                 "error_message": dep.get("error_message") or reason,
                                 "rolled_back_to": target["id"]})

    restored = _create_deployment(
        project, user=user, outcome="success", branch=target.get("branch", ""),
        commit_sha=target.get("commit_sha", ""),
        commit_message=f"rollback to {(target.get('commit_sha') or '')[:7]} — "
                       f"{target.get('commit_message', '')}",
        author=user.get("name") or user.get("email", ""),
        environment_id=target.get("environment_id", ""), trigger="rollback",
        request=request, extra={"rollback_of": deployment_id,
                                "rollback_target_id": target["id"]})

    history = db.insert("rollback_history", {
        "project_id": project["id"],
        "deployment_id": restored["id"],
        "from_deployment_id": deployment_id,
        "to_deployment_id": target["id"],
        "reason": reason,
        "outcome": restored.get("status", "success"),
        "triggered_by": user.get("email") or user.get("id", ""),
        "timestamp": core.now(),
    })
    core.log_event(deployment_id, "deployment.rolled_back", project_id=project["id"],
                   user_id=user["id"],
                   details=f"rolled back to {(target.get('commit_sha') or '')[:7]}: {reason}",
                   status="rolled_back")
    _notify_project(project, user["id"], key="recovery", type="deployment", severity="warning",
                    title=f"{project.get('name', 'Project')} · rolled back",
                    message=f"Restored {(target.get('commit_sha') or '')[:7]} — {reason}",
                    meta={"deployment_id": restored["id"], "from": deployment_id,
                          "to": target["id"]})
    core.audit("deployment.rolled_back", user=user, resource_type="deployment",
               resource_id=deployment_id, project_id=project["id"],
               changes={"to_deployment_id": target["id"], "reason": reason},
               category="deployment", request=request)
    return {
        "rolled_back": _deployment_view(dep),
        "restored": _deployment_view(restored),
        "target": _deployment_view(target),
        "history": history,
    }


def _set_paused(dep: dict, user: dict, *, paused: bool, reason: str,
                request: Request | None = None, actor_label: str = "") -> dict:
    """Shared pause/resume transition used by the endpoint and by connectivity loss."""
    deployment_id = dep["id"]
    project = _project(dep.get("project_id", ""))
    if paused:
        changes = {"sync_state": "paused", "paused_from_status": dep.get("status", ""),
                   "paused_at": core.now()}
        if dep.get("status") in IN_FLIGHT:
            changes["status"] = "paused"
        level, event, severity = "warn", "deployment.paused", "warning"
        message = f"Sync paused — {reason}"
    else:
        restored = dep.get("paused_from_status") or dep.get("status", "")
        changes = {"sync_state": "synced", "paused_from_status": "", "resumed_at": core.now()}
        if dep.get("status") == "paused":
            changes["status"] = restored if restored in STATUSES else "building"
        level, event, severity = "success", "deployment.resumed", "success"
        message = f"Sync resumed — {reason}"

    _append_log(deployment_id, message, level=level, phase="sync")
    dep = _touch(deployment_id, changes)
    core.log_event(deployment_id, event, project_id=dep.get("project_id", ""),
                   user_id=user.get("id", ""), details=reason,
                   status=dep.get("status", ""))
    _snapshot(dep, message)
    _record_attempt(dep, "paused" if paused else "resumed", error_message=reason if paused else "")
    core.audit(event, user=user, resource_type="deployment", resource_id=deployment_id,
               project_id=dep.get("project_id", ""),
               changes={"sync_state": dep.get("sync_state"), "reason": reason},
               category="deployment", request=request)
    _notify_project(project, user.get("id", ""), key="recovery", type="deployment",
                    severity=severity,
                    title=f"{project.get('name', 'Project')} · "
                          f"{'paused' if paused else 'resumed'}",
                    message=f"{actor_label or message}",
                    meta={"deployment_id": deployment_id})
    return dep


@router.post("/api/deployments/{deployment_id}/pause")
def pause_deployment(deployment_id: str, request: Request, user: dict = Depends(require_user)):
    dep = _write_deployment(deployment_id, user, request)
    if dep.get("sync_state") == "paused":
        raise HTTPException(400, "this deployment is already paused")
    dep = _set_paused(dep, user, paused=True,
                      reason=f"paused by {user.get('email', 'an operator')}", request=request)
    return _deployment_view(dep)


@router.post("/api/deployments/{deployment_id}/resume")
def resume_deployment(deployment_id: str, request: Request, user: dict = Depends(require_user)):
    dep = _write_deployment(deployment_id, user, request)
    if dep.get("sync_state") != "paused":
        raise HTTPException(400, "this deployment is not paused")
    dep = _set_paused(dep, user, paused=False,
                      reason=f"resumed by {user.get('email', 'an operator')}", request=request)
    return _deployment_view(dep)


# ================================================================ git webhook + sync

# The parsing / matching / delivery-recording primitives now live in
# `app.services.deploy_sync` so the webhook, the per-deployment /sync endpoint and the
# project deployment-state view all share one implementation. These aliases keep the
# in-module call sites (and the seeders) reading the same as before.

_normalize_repo = deploy_sync.normalize_repo
_parse_push = deploy_sync.parse_push
_match_project = deploy_sync.match_project
_webhook_secret = deploy_sync.webhook_secret
_record_delivery = deploy_sync.record_delivery
_latest_commit = deploy_sync.latest_commit


@router.post("/api/deployments/git-webhook")
@router.post("/api/webhooks/github")
@router.post("/api/webhooks/gitlab")
async def git_webhook(request: Request,
                      x_hub_signature_256: str = Header(default="",
                                                        alias="X-Hub-Signature-256")):
    """Ingest a push from GitHub/GitLab and auto-deploy the tracked branch.

    Machine-to-machine: authenticated by HMAC signature (when the project has a secret)
    rather than a bearer token, and the deployment is attributed to the project owner.
    """
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "webhook payload is not valid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(400, "webhook payload must be a JSON object")

    path = request.url.path
    hint = "gitlab" if path.endswith("/gitlab") else ("github" if path.endswith("/github") else "")
    parsed = _parse_push(payload, hint)
    project = _match_project(parsed)

    if not project:
        _record_delivery(parsed, "", "ignored", error="no matching project")
        return JSONResponse(status_code=202, content={
            "triggered": False, "reason": "no matching project",
            "repo": parsed.get("full_name") or parsed.get("repo_url", ""),
            "provider": parsed.get("provider", "github")})

    secret = _webhook_secret(project["id"])
    if secret and x_hub_signature_256:
        expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, x_hub_signature_256.strip()):
            _record_delivery(parsed, project["id"], "rejected",
                             error="invalid webhook signature")
            core.audit("webhook.rejected", resource_type="project",
                       resource_id=project["id"], project_id=project["id"],
                       changes={"reason": "invalid signature"}, category="deployment")
            raise HTTPException(401, "invalid webhook signature")

    tracked = project.get("branch") or "main"
    if not parsed.get("branch"):
        delivery = _record_delivery(parsed, project["id"], "ignored",
                                    error="payload carries no branch ref")
        return {"triggered": False, "reason": "payload carries no branch ref",
                "project_id": project["id"], "delivery_id": delivery["id"]}
    if parsed["branch"] != tracked:
        delivery = _record_delivery(parsed, project["id"], "ignored")
        return {"triggered": False,
                "reason": f"branch '{parsed['branch']}' is not the tracked branch "
                          f"'{tracked}'",
                "project_id": project["id"], "delivery_id": delivery["id"]}

    owner = _user(project.get("owner_id", "")) or {"id": project.get("owner_id", ""),
                                                   "email": "webhook@cloudlaunch.dev"}
    dep = _create_deployment(project, user=owner, outcome="success",
                             branch=parsed["branch"], commit_sha=parsed.get("commit_sha", ""),
                             commit_message=parsed.get("commit_message", ""),
                             author=parsed.get("author", "git"), trigger="git_push")
    delivery = _record_delivery(parsed, project["id"], "accepted", deployment_id=dep["id"])
    db.insert("deployment_state", {
        "project_id": project["id"],
        "deployment_id": dep["id"],
        "git_commit_hash": dep.get("commit_sha", ""),
        "git_branch": dep.get("branch", ""),
        "ide_change_detected": False,
        "synced_at": core.iso(),
        "timestamp": core.now(),
        "drift": [],
    })
    return {
        "triggered": True,
        "deployment_id": dep["id"],
        "project_id": project["id"],
        "project_name": project.get("name", ""),
        "branch": dep.get("branch", ""),
        "commit_sha": dep.get("commit_sha", ""),
        "status": dep.get("status", ""),
        "provider": parsed.get("provider", "github"),
        "delivery_id": delivery["id"],
    }


@router.get("/api/webhooks/deliveries")
def webhook_deliveries(project_id: str = Query(default=""), limit: int = 50,
                       user: dict = Depends(require_user)):
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = _all("webhook_deliveries", {"project_id": project_id})
    else:
        visible = _visible_project_ids(user) | {""}
        rows = [r for r in _all("webhook_deliveries") if r.get("project_id") in visible]
    rows.sort(key=lambda r: int(r.get("received_at") or 0), reverse=True)
    names = _project_names()
    return [{**r, "project_name": names.get(r.get("project_id", ""), "unmatched repo")}
            for r in rows[:max(1, min(500, limit))]]


def _latest_commit(project_id: str, fallback: str = "") -> tuple[str, str]:
    """Latest known commit for a project: newest accepted delivery, else newest deploy."""
    deliveries = [d for d in _all("webhook_deliveries", {"project_id": project_id})
                  if d.get("commit_sha")]
    deliveries.sort(key=lambda d: int(d.get("received_at") or 0), reverse=True)
    if deliveries:
        return deliveries[0]["commit_sha"], "webhook"
    deps = _all("deployments", {"project_id": project_id})
    deps.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
    if deps:
        return deps[0].get("commit_sha", fallback), "deployment"
    return fallback, "none"


@router.post("/api/deployments/{deployment_id}/sync")
def sync_deployment(deployment_id: str, request: Request, user: dict = Depends(require_user)):
    """Re-sync a deployment's recorded state against the latest known commit."""
    dep = _write_deployment(deployment_id, user, request)
    project = _project(dep.get("project_id", ""))
    latest, source = _latest_commit(project.get("id", ""), dep.get("commit_sha", ""))
    drift: list[dict] = []
    if latest and latest != dep.get("commit_sha"):
        drift.append({"field": "commit_sha", "deployed": (dep.get("commit_sha") or "")[:7],
                      "latest": latest[:7],
                      "detail": f"the {source} reports a newer commit"})
    env = _environment(dep.get("environment_id", ""))
    if env and _env_version(env) != int(dep.get("environment_version") or 0):
        drift.append({"field": "environment_version",
                      "deployed": dep.get("environment_version"),
                      "latest": _env_version(env),
                      "detail": "environment variables changed since this deploy"})
    if project.get("region") and project.get("region") != dep.get("region"):
        drift.append({"field": "region", "deployed": dep.get("region"),
                      "latest": project.get("region"),
                      "detail": "the project moved to another region"})

    sync_state = "out_of_sync" if drift else "synced"
    dep = _touch(deployment_id, {"sync_state": sync_state, "last_synced_commit": latest,
                                 "last_synced_at": core.now()})
    state = db.insert("deployment_state", {
        "project_id": project.get("id", ""),
        "deployment_id": deployment_id,
        "git_commit_hash": latest or dep.get("commit_sha", ""),
        "git_branch": dep.get("branch", ""),
        "ide_change_detected": bool(drift),
        "synced_at": core.iso(),
        "timestamp": core.now(),
        "drift": drift,
    })
    _append_log(deployment_id,
                f"Sync complete — {len(drift)} drift item(s) against {(latest or '')[:7]}",
                level="warn" if drift else "success", phase="sync")
    core.log_event(deployment_id, "deployment.synced", project_id=project.get("id", ""),
                   user_id=user["id"], details=f"sync_state={sync_state}",
                   status=dep.get("status", ""))
    core.audit("deployment.synced", user=user, resource_type="deployment",
               resource_id=deployment_id, project_id=project.get("id", ""),
               changes={"sync_state": sync_state, "drift": len(drift)},
               category="deployment", request=request)
    return {"deployment_id": deployment_id, "sync_state": sync_state,
            "last_synced_commit": latest, "drift": drift, "state": state}


@router.get("/api/deployments/{deployment_id}/sync-status")
def sync_status(deployment_id: str, user: dict = Depends(require_user)):
    dep = _read_deployment(deployment_id, user)
    rows = _all("deployment_state", {"deployment_id": deployment_id})
    rows.sort(key=lambda r: int(r.get("timestamp") or 0), reverse=True)
    latest_state = rows[0] if rows else {}
    latest_commit, _ = _latest_commit(dep.get("project_id", ""), dep.get("commit_sha", ""))
    drift = latest_state.get("drift") or []
    if latest_commit and latest_commit != dep.get("commit_sha") and not drift:
        drift = [{"field": "commit_sha", "deployed": (dep.get("commit_sha") or "")[:7],
                  "latest": latest_commit[:7], "detail": "a newer commit is available"}]
    return {
        "deployment_id": deployment_id,
        "sync_state": dep.get("sync_state") or "synced",
        "last_synced_commit": dep.get("last_synced_commit")
        or latest_state.get("git_commit_hash") or dep.get("commit_sha", ""),
        "drift_detected": bool(drift),
        "drift": drift,
        "last_checked_at": core.iso(int(dep.get("last_synced_at")
                                        or latest_state.get("timestamp")
                                        or dep.get("updated_at")
                                        or dep.get("started_at") or 0)),
        "connectivity": _probe(),
    }


@router.get("/api/projects/{project_id}/deployment-state")
def project_deployment_state(project_id: str,
                             user: dict = Depends(core.require_role("viewer"))):
    rows = _all("deployment_state", {"project_id": project_id})
    rows.sort(key=lambda r: int(r.get("timestamp") or 0), reverse=True)
    return rows


# ================================================================ resumable uploads

def _decode_chunk(data: str) -> bytes:
    """Accept base64 or plain text — whichever the client sent."""
    payload = (data or "").strip()
    if not payload:
        return b""
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return payload.encode("utf-8")


def _upload_view(upload: dict) -> dict:
    received = sorted({int(i) for i in (upload.get("received_chunks") or [])})
    total = int(upload.get("total_chunks") or 0)
    missing = [i for i in range(total) if i not in set(received)]
    return {
        "upload_id": upload["id"],
        "filename": upload.get("filename", ""),
        "project_id": upload.get("project_id", ""),
        "received_chunks": received,
        "missing_chunks": missing,
        "received": len(received),
        "total": total,
        "complete": bool(upload.get("complete")),
        "bytes_received": int(upload.get("bytes_received") or 0),
        "total_bytes": int(upload.get("total_bytes") or 0),
        "sha256": upload.get("sha256", ""),
        "assembled_bytes": int(upload.get("assembled_bytes") or 0),
        "status": upload.get("status", "in_progress"),
        "resumable": True,
        "created_at": upload.get("created_at", 0),
        "updated_at": upload.get("updated_at", 0),
    }


def _owned_upload(upload_id: str, user: dict) -> dict:
    upload = core.get_or_404("uploads", upload_id, "upload")
    if upload.get("user_id") and upload["user_id"] != user["id"] \
            and not core.is_platform_admin(user):
        raise HTTPException(403, "this upload belongs to another user")
    return upload


@router.post("/api/upload/init")
def upload_init(body: UploadInitIn, user: dict = Depends(require_user)):
    """Start a resumable upload. The client then sends chunks in any order."""
    if body.project_id:
        core.assert_role(user, body.project_id, "deployer")
    upload = db.insert("uploads", {
        "user_id": user["id"],
        "project_id": body.project_id,
        "filename": body.filename.strip(),
        "total_chunks": int(body.total_chunks),
        "total_bytes": max(0, int(body.total_bytes or 0)),
        "received_chunks": [],
        "bytes_received": 0,
        "assembled_bytes": 0,
        "sha256": "",
        "complete": False,
        "status": "in_progress",
        "created_at": core.now(),
        "updated_at": core.now(),
    })
    core.audit("upload.started", user=user, resource_type="upload", resource_id=upload["id"],
               project_id=body.project_id,
               changes={"filename": upload["filename"], "chunks": upload["total_chunks"]},
               category="deployment")
    return _upload_view(upload)


@router.post("/api/upload/chunk")
def upload_chunk(body: UploadChunkIn, user: dict = Depends(require_user)):
    """Store one chunk. Re-sending a chunk is a no-op, so a dropped link can just resume."""
    upload = _owned_upload(body.upload_id, user)
    total = int(body.total_chunks or upload.get("total_chunks") or 0)
    if body.chunk_index >= total:
        raise HTTPException(422, f"chunk_index {body.chunk_index} is out of range for an "
                                 f"upload of {total} chunks")
    raw = _decode_chunk(body.data)
    checksum = body.checksum.strip() or hashlib.sha256(raw).hexdigest()

    existing = db.find_one("upload_chunks", {"upload_id": upload["id"],
                                             "chunk_index": body.chunk_index})
    if existing:
        db.update("upload_chunks", {"id": existing["id"]},
                  {"data": base64.b64encode(raw).decode(), "size": len(raw),
                   "checksum": checksum, "received_at": core.now(), "duplicate": True})
    else:
        db.insert("upload_chunks", {
            "upload_id": upload["id"],
            "chunk_index": int(body.chunk_index),
            "size": len(raw),
            "checksum": checksum,
            "data": base64.b64encode(raw).decode(),
            "received_at": core.now(),
            "duplicate": False,
        })

    chunks = _all("upload_chunks", {"upload_id": upload["id"]})
    chunks.sort(key=lambda c: int(c.get("chunk_index") or 0))
    received = sorted({int(c["chunk_index"]) for c in chunks})
    bytes_received = sum(int(c.get("size") or 0) for c in chunks)
    changes: dict = {"received_chunks": received, "bytes_received": bytes_received,
                     "total_chunks": total, "updated_at": core.now()}
    if len(received) >= total:
        assembled = b"".join(base64.b64decode(c.get("data") or "") for c in chunks)
        changes.update({"complete": True, "status": "complete",
                        "assembled_bytes": len(assembled),
                        "sha256": hashlib.sha256(assembled).hexdigest(),
                        "completed_at": core.now()})
    db.update("uploads", {"id": upload["id"]}, changes)
    view = _upload_view(db.find_one("uploads", {"id": upload["id"]}) or {**upload, **changes})
    if view["complete"] and not upload.get("complete"):
        core.audit("upload.completed", user=user, resource_type="upload",
                   resource_id=upload["id"], project_id=upload.get("project_id", ""),
                   changes={"bytes": view["assembled_bytes"], "sha256": view["sha256"]},
                   category="deployment")
    return {**view, "chunk_index": body.chunk_index, "duplicate": bool(existing)}


@router.get("/api/upload/status/{upload_id}")
def upload_status(upload_id: str, user: dict = Depends(require_user)):
    return _upload_view(_owned_upload(upload_id, user))


@router.delete("/api/upload/{upload_id}")
def upload_abort(upload_id: str, user: dict = Depends(require_user)):
    upload = _owned_upload(upload_id, user)
    removed = db.delete("upload_chunks", {"upload_id": upload_id})
    db.delete("uploads", {"id": upload_id})
    core.audit("upload.aborted", user=user, resource_type="upload", resource_id=upload_id,
               project_id=upload.get("project_id", ""),
               changes={"chunks_discarded": removed}, category="deployment")
    return {"aborted": upload_id, "chunks_discarded": removed,
            "filename": upload.get("filename", "")}


# ================================================================ connectivity

@router.get("/api/connectivity")
def connectivity(user: dict = Depends(require_user)):
    """Simulated link health — drives the offline banner and the resilience demo."""
    probe = _probe()
    rows = _all("connectivity_checks", {"source": "probe"}, sort=("timestamp", -1))
    if not rows or core.now() - int(rows[0].get("timestamp") or 0) >= PROBE_INTERVAL_SECONDS:
        db.insert("connectivity_checks", {**probe, "source": "probe"})
    return probe


@router.post("/api/connectivity/simulate")
def simulate_connectivity(body: ConnectivityIn, request: Request,
                          user: dict = Depends(require_user)):
    """Flip the simulated link. Offline auto-pauses in-flight work; online resumes it."""
    online = bool(body.online)
    latency = int(body.latency_ms if body.latency_ms is not None
                  else (DEFAULT_LATENCY_MS if online else 0))
    bandwidth = int(body.bandwidth_kbps if body.bandwidth_kbps is not None
                    else (DEFAULT_BANDWIDTH_KBPS if online else 0))
    if latency < 0 or bandwidth < 0:
        raise HTTPException(422, "latency_ms and bandwidth_kbps must be zero or greater")

    visible = _visible_project_ids(user)
    affected: list[dict] = []
    if not online:
        for dep in _all("deployments"):
            if dep.get("project_id") not in visible:
                continue
            if dep.get("sync_state") == "paused" or dep.get("status") not in IN_FLIGHT:
                continue
            updated = _set_paused(dep, user, paused=True,
                                  reason="connectivity lost — upload and sync paused",
                                  request=request,
                                  actor_label="Connection lost — the deploy was paused and "
                                              "will resume automatically.")
            db.update("deployments", {"id": dep["id"]}, {"auto_paused": True})
            affected.append(_deployment_view(updated))
    else:
        for dep in _all("deployments", {"auto_paused": True}):
            if dep.get("project_id") not in visible:
                continue
            updated = _set_paused(dep, user, paused=False,
                                  reason="connectivity restored — resuming from the last "
                                         "acknowledged chunk", request=request,
                                  actor_label="Back online — the paused deploy resumed "
                                              "where it left off.")
            db.update("deployments", {"id": dep["id"]}, {"auto_paused": False})
            core.log_event(dep["id"], "connectivity.recovered",
                           project_id=dep.get("project_id", ""), user_id=user["id"],
                           details="link restored, sync resumed", status=updated.get("status", ""))
            affected.append(_deployment_view(updated))

    row = db.insert("connectivity_checks", {
        "online": online,
        "latency_ms": latency,
        "bandwidth_kbps": bandwidth,
        "degraded": bool(online and (latency > 300 or bandwidth < 512)),
        "checked_at": core.iso(),
        "timestamp": core.now(),
        "source": "simulated",
        "paused_deployments": [d["id"] for d in affected],
    })
    core.audit("connectivity.simulated", user=user, resource_type="connectivity",
               resource_id=row["id"],
               changes={"online": online, "latency_ms": latency,
                        "bandwidth_kbps": bandwidth, "affected": len(affected)},
               category="system", request=request)
    return {**_probe(), "simulated": True,
            "affected_deployments": affected,
            "action": "paused" if not online else "resumed"}


# ================================================================ metrics

_WINDOW_SECONDS = {"m": 60, "h": 3600, "d": 86400}


def _window_seconds(window: str) -> int:
    value = (window or "24h").strip().lower()
    try:
        return max(60, int(value[:-1]) * _WINDOW_SECONDS[value[-1]])
    except (KeyError, ValueError):
        return 24 * 3600


def _series_stats(points: list[dict]) -> dict:
    if not points:
        return {"cpu_percent": 0, "memory_mb": 0, "disk_gb": 0, "requests_per_min": 0,
                "error_rate": 0}
    def avg(field: str) -> float:
        return round(sum(float(p.get(field) or 0) for p in points) / len(points), 2)
    return {"cpu_percent": avg("cpu_percent"), "memory_mb": avg("memory_mb"),
            "disk_gb": avg("disk_gb"), "requests_per_min": avg("requests_per_min"),
            "error_rate": avg("error_rate")}


@router.get("/api/deployments/{deployment_id}/metrics")
def deployment_metrics(deployment_id: str, window: str = Query(default="24h"),
                       user: dict = Depends(require_user)):
    """Time series for one deployment plus its current sample and window averages."""
    dep = _read_deployment(deployment_id, user)
    points = _all("cloud_metrics", {"deployment_id": deployment_id})
    points.sort(key=lambda p: int(p.get("timestamp") or 0))
    cutoff = core.now() - _window_seconds(window)
    windowed = [p for p in points if int(p.get("timestamp") or 0) >= cutoff]
    # Never render an empty chart for an older deployment — fall back to its last samples.
    applied = bool(windowed)
    series = windowed if windowed else points[-24:]
    return {
        "deployment_id": deployment_id,
        "project_id": dep.get("project_id", ""),
        "window": window or "24h",
        "window_applied": applied,
        "points": series,
        "count": len(series),
        "current": series[-1] if series else {},
        "averages": _series_stats(series),
        "peak": {
            "cpu_percent": max((float(p.get("cpu_percent") or 0) for p in series), default=0),
            "memory_mb": max((float(p.get("memory_mb") or 0) for p in series), default=0),
            "error_rate": max((float(p.get("error_rate") or 0) for p in series), default=0),
        },
    }


@router.get("/api/metrics/cloud/{project_id}")
def project_metrics(project_id: str, window: str = Query(default="24h"),
                    user: dict = Depends(core.require_role("viewer"))):
    """Aggregated project metrics with a plain-language health verdict."""
    project = core.get_or_404("projects", project_id, "project")
    settings = _settings_for(project.get("owner_id") or user["id"])
    points = _all("cloud_metrics", {"project_id": project_id})
    points.sort(key=lambda p: int(p.get("timestamp") or 0))
    cutoff = core.now() - _window_seconds(window)
    series = [p for p in points if int(p.get("timestamp") or 0) >= cutoff] or points[-48:]
    averages = _series_stats(series)

    deps = _all("deployments", {"project_id": project_id})
    finished = [d for d in deps if d.get("status") in ("success", "failed", "rolled_back")]
    successes = [d for d in finished if d.get("status") == "success"]
    durations = [int(d.get("duration_seconds") or 0) for d in successes
                 if d.get("duration_seconds")]

    breaches = []
    if averages["cpu_percent"] > float(settings["cpu_threshold_percent"]):
        breaches.append("cpu")
    if averages["error_rate"] > float(settings["error_rate_threshold"]):
        breaches.append("error_rate")
    memory_percent = round(averages["memory_mb"] / 1024 * 100, 2)
    if memory_percent > float(settings["memory_threshold_percent"]):
        breaches.append("memory")
    open_failures = [f for f in _all("failure_events", {"project_id": project_id})
                     if not f.get("resolved")]

    if breaches or open_failures:
        verdict = "unhealthy" if len(breaches) > 1 or len(open_failures) > 2 else "degraded"
    else:
        verdict = "healthy"
    reasons = [f"{b} above the configured threshold" for b in breaches]
    reasons += [f"{len(open_failures)} unresolved failure event(s)"] if open_failures else []

    return {
        "project_id": project_id,
        "project_name": project.get("name", ""),
        "window": window or "24h",
        "points": series,
        "current": series[-1] if series else {},
        "averages": averages,
        "memory_percent": memory_percent,
        "deployments": {
            "total": len(deps),
            "success": len(successes),
            "failed": len([d for d in finished if d.get("status") == "failed"]),
            "rolled_back": len([d for d in deps if d.get("status") == "rolled_back"]),
            "in_flight": len([d for d in deps if d.get("status") in IN_FLIGHT]),
            "success_rate": round(len(successes) / len(finished) * 100, 1) if finished else 100.0,
            "avg_duration_seconds": round(sum(durations) / len(durations)) if durations else 0,
        },
        "health": {
            "verdict": verdict,
            "breaches": breaches,
            "reasons": reasons or ["all tracked signals are within their thresholds"],
            "open_failures": len(open_failures),
            "thresholds": {
                "cpu_percent": settings["cpu_threshold_percent"],
                "memory_percent": settings["memory_threshold_percent"],
                "error_rate": settings["error_rate_threshold"],
            },
        },
        "checked_at": core.iso(),
    }


# ================================================================ settings

def _settings_for(user_id: str) -> dict:
    """The caller's settings doc, created with sane defaults on first read."""
    row = db.find_one("user_settings", {"user_id": user_id})
    if row:
        merged = {**SETTINGS_DEFAULTS, **row}
        merged["notify_on"] = {**SETTINGS_DEFAULTS["notify_on"], **(row.get("notify_on") or {})}
        return merged
    return db.insert("user_settings", {
        "user_id": user_id,
        **SETTINGS_DEFAULTS,
        "notify_on": dict(SETTINGS_DEFAULTS["notify_on"]),
        "created_at": core.now(),
        "updated_at": core.now(),
    })


@router.get("/api/settings/recovery-policies")
def recovery_policies():
    """Catalogue rendered by the recovery-policy picker on /app/settings."""
    return RECOVERY_POLICIES


@router.get("/api/settings")
def get_settings(user: dict = Depends(require_user)):
    return _settings_for(user["id"])


@router.patch("/api/settings")
def update_settings(body: SettingsIn, request: Request, user: dict = Depends(require_user)):
    current = _settings_for(user["id"])
    supplied = body.model_dump(exclude_none=True)
    if not supplied:
        raise HTTPException(422, "supply at least one setting to update")

    changes: dict = {}
    for key, value in supplied.items():
        if key == "recovery_policy":
            policy = str(value).strip().lower()
            if policy not in POLICY_KEYS:
                raise HTTPException(422, f"unknown recovery policy '{value}' — choose one of "
                                         f"{', '.join(POLICY_KEYS)}")
            changes[key] = policy
        elif key in SETTINGS_RANGES:
            low, high = SETTINGS_RANGES[key]
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise HTTPException(422, f"{key} must be a number between {low} and {high}")
            if number < low or number > high:
                raise HTTPException(422, f"{key} must be between {low} and {high} "
                                         f"(received {value})")
            changes[key] = int(number) if float(number).is_integer() else round(number, 2)
        elif key == "notify_on":
            if not isinstance(value, dict):
                raise HTTPException(422, "notify_on must be an object of boolean flags")
            unknown = set(value) - set(NOTIFY_KEYS)
            if unknown:
                raise HTTPException(422, f"unknown notification channel "
                                         f"'{sorted(unknown)[0]}' — choose from "
                                         f"{', '.join(NOTIFY_KEYS)}")
            changes[key] = {**current["notify_on"],
                            **{k: bool(v) for k, v in value.items()}}
        else:
            changes[key] = bool(value)

    changes["updated_at"] = core.now()
    db.update("user_settings", {"user_id": user["id"]}, changes)
    core.audit("settings.updated", user=user, resource_type="user_settings",
               resource_id=user["id"], changes=changes, category="system", request=request)
    return _settings_for(user["id"])


# ================================================================ failure detection

FAILURE_LABELS = {
    "container_startup_failure": "Container failed to start",
    "resource_provisioning_error": "Resource provisioning error",
    "configuration_drift": "Configuration drift",
    "cpu_threshold_breach": "CPU threshold breached",
    "memory_threshold_breach": "Memory threshold breached",
    "error_rate_threshold_breach": "Error rate threshold breached",
}
# Failure class -> the recovery action taken when the policy allows automation.
FAILURE_ACTIONS = {
    "container_startup_failure": "policy",
    "error_rate_threshold_breach": "policy",
    "resource_provisioning_error": "scale_up",
    "cpu_threshold_breach": "scale_up",
    "memory_threshold_breach": "scale_up",
    "configuration_drift": "adjust_parameters",
}


def _scan_candidates(project_id: str) -> list[dict]:
    """Deployments worth inspecting: the newest few, plus anything unhealthy."""
    deps = _all("deployments", {"project_id": project_id})
    deps.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
    recent = deps[:5]
    unhealthy = [d for d in deps if d.get("status") in ("failed", "paused")
                 or d.get("sync_state") == "out_of_sync"]
    seen, picked = set(), []
    for dep in recent + unhealthy:
        if dep["id"] not in seen:
            seen.add(dep["id"])
            picked.append(dep)
    return picked[:10]


def _detect(project: dict, dep: dict, settings: dict) -> list[dict]:
    """Pure detection — returns candidate failures without writing anything."""
    found: list[dict] = []
    logs = _all("deployment_logs", {"deployment_id": dep["id"]})

    if dep.get("status") == "failed":
        found.append({
            "failure_type": "container_startup_failure", "severity": "critical",
            "detail": dep.get("error_message")
            or "the build produced no runnable container image",
        })
    if any("provision" in (line.get("message") or "").lower()
           and line.get("level") == "error" for line in logs):
        found.append({
            "failure_type": "resource_provisioning_error", "severity": "high",
            "detail": f"the {dep.get('region')} region rejected the instance request",
        })

    config = dep.get("config") or {}
    env = _environment(dep.get("environment_id", ""))
    if env and _env_version(env) != int(config.get("environment_version")
                                        or dep.get("environment_version") or 0):
        found.append({
            "failure_type": "configuration_drift", "severity": "medium",
            "detail": f"environment '{config.get('environment_name', 'production')}' is at "
                      f"v{_env_version(env)} but this release deployed "
                      f"v{config.get('environment_version', 0)}",
        })
    elif config.get("region") and config["region"] != (project.get("region") or ""):
        found.append({
            "failure_type": "configuration_drift", "severity": "medium",
            "detail": f"deployed to {config['region']} but the project now targets "
                      f"{project.get('region')}",
        })

    points = _all("cloud_metrics", {"deployment_id": dep["id"]})
    points.sort(key=lambda p: int(p.get("timestamp") or 0))
    recent = points[-6:]
    if recent:
        stats = _series_stats(recent)
        limit_mb = float(recent[-1].get("memory_limit_mb") or 1024)
        memory_percent = round(stats["memory_mb"] / limit_mb * 100, 1)
        if stats["cpu_percent"] > float(settings["cpu_threshold_percent"]):
            found.append({
                "failure_type": "cpu_threshold_breach", "severity": "high",
                "detail": f"CPU averaged {stats['cpu_percent']}% over the last "
                          f"{len(recent)} samples (limit "
                          f"{settings['cpu_threshold_percent']}%)"})
        if memory_percent > float(settings["memory_threshold_percent"]):
            found.append({
                "failure_type": "memory_threshold_breach", "severity": "high",
                "detail": f"memory averaged {stats['memory_mb']} MB of {int(limit_mb)} MB "
                          f"({memory_percent}%, limit "
                          f"{settings['memory_threshold_percent']}%)"})
        if stats["error_rate"] > float(settings["error_rate_threshold"]):
            found.append({
                "failure_type": "error_rate_threshold_breach", "severity": "critical",
                "detail": f"error rate averaged {stats['error_rate']}% (limit "
                          f"{settings['error_rate_threshold']}%)"})
    return found


def _policy_action(dep: dict, settings: dict) -> tuple[str, str]:
    """Map the configured recovery policy onto a concrete action for `dep`."""
    policy = settings.get("recovery_policy", "retry_then_rollback")
    retries = int(dep.get("retry_count") or 0)
    budget = int(settings.get("max_retries") or 0)
    if policy == "manual":
        return "retry", "manual policy — waiting for your acknowledgement"
    if policy == "rollback_only":
        return "rollback", "policy rolls back immediately without retrying"
    if retries < budget:
        return "retry", f"retry {retries + 1} of {budget} per the {policy} policy"
    if policy == "retry_only":
        return "retry", f"retry budget of {budget} is exhausted — no rollback under retry_only"
    return "rollback", f"retry budget of {budget} exhausted — rolling back to the last stable"


def _recover(project: dict, dep: dict, failure: dict, settings: dict, user: dict,
             request: Request | None = None) -> dict:
    """Execute (or defer) the recovery for one failure and record the attempt."""
    started_at = core.now()
    action = FAILURE_ACTIONS.get(failure["failure_type"], "policy")
    reason = ""
    if action == "policy":
        action, reason = _policy_action(dep, settings)
    policy = settings.get("recovery_policy", "retry_then_rollback")
    attempt = len(_all("deployment_recovery", {"deployment_id": dep["id"]})) + 1

    status, outcome, detail, new_deployment_id = "completed", "recovered", reason, ""
    exhausted = (action == "retry"
                 and int(dep.get("retry_count") or 0) >= int(settings.get("max_retries") or 0)
                 and policy in ("retry_only", "retry_then_rollback"))

    if policy == "manual":
        status, outcome = "awaiting_acknowledgement", "deferred"
        detail = (f"{FAILURE_LABELS.get(failure['failure_type'], failure['failure_type'])} "
                  f"detected — the manual policy leaves recovery to you")
    elif exhausted and policy == "retry_only":
        status, outcome = "skipped", "exhausted"
        detail = f"retry budget of {settings.get('max_retries')} is exhausted"
    elif action == "retry":
        restored = _create_deployment(
            project, user=user, outcome="success", branch=dep.get("branch", ""),
            commit_sha=dep.get("commit_sha", ""), commit_message=dep.get("commit_message", ""),
            author=dep.get("author", ""), environment_id=dep.get("environment_id", ""),
            trigger="auto_recovery", retry_count=int(dep.get("retry_count") or 0) + 1,
            request=request, extra={"retried_from": dep["id"], "auto_recovered": True})
        new_deployment_id = restored["id"]
        detail = f"{reason or 'automatic retry'} — re-ran {(dep.get('commit_sha') or '')[:7]}"
    elif action == "rollback":
        target = _last_stable(project["id"], before=dep)
        if not target:
            status, outcome = "failed", "no_stable_release"
            detail = "no earlier stable release exists to roll back to"
        else:
            _touch(dep["id"], {"status": "rolled_back", "is_stable": False,
                               "sync_state": "out_of_sync"})
            restored = _create_deployment(
                project, user=user, outcome="success", branch=target.get("branch", ""),
                commit_sha=target.get("commit_sha", ""),
                commit_message=f"auto-rollback to {(target.get('commit_sha') or '')[:7]}",
                author="CloudLaunch auto-recovery",
                environment_id=target.get("environment_id", ""), trigger="rollback",
                request=request, extra={"rollback_of": dep["id"],
                                        "rollback_target_id": target["id"],
                                        "auto_recovered": True})
            new_deployment_id = restored["id"]
            db.insert("rollback_history", {
                "project_id": project["id"], "deployment_id": restored["id"],
                "from_deployment_id": dep["id"], "to_deployment_id": target["id"],
                "reason": f"auto-recovery: {failure['detail']}",
                "outcome": restored.get("status", "success"),
                "triggered_by": "auto-recovery", "timestamp": core.now(),
            })
            detail = f"{reason or 'policy rollback'} — restored " \
                     f"{(target.get('commit_sha') or '')[:7]}"
    elif action == "scale_up":
        instances = int((dep.get("config") or {}).get("instances") or 2) + 1
        _touch(dep["id"], {"config": {**(dep.get("config") or {}), "instances": instances}})
        detail = f"scaled {project.get('name', 'the service')} to {instances} instances to " \
                 f"absorb the load"
        _append_log(dep["id"], f"Auto-recovery: {detail}", level="warn", phase="post_deploy")
    else:  # adjust_parameters
        env = _environment(dep.get("environment_id", ""))
        version = _env_version(env) or int(dep.get("environment_version") or 0)
        _touch(dep["id"], {"environment_version": version, "sync_state": "synced",
                           "config": {**(dep.get("config") or {}),
                                      "environment_version": version}})
        detail = f"re-applied environment configuration at v{version}"
        _append_log(dep["id"], f"Auto-recovery: {detail}", level="warn", phase="sync")

    recovery = db.insert("deployment_recovery", {
        "deployment_id": dep["id"],
        "project_id": project["id"],
        "failure_id": failure.get("id", ""),
        "failure_type": failure["failure_type"],
        "action": action,
        "attempt": attempt,
        "status": status,
        "detail": detail,
        "policy": policy,
        "new_deployment_id": new_deployment_id,
        "started_at": started_at,
        "finished_at": core.now(),
        "outcome": outcome,
        "acknowledged": False,
        "created_at": core.now(),
    })
    if failure.get("id"):
        db.update("failure_events", {"id": failure["id"]},
                  {"resolved": outcome == "recovered", "recovery_action": action,
                   "recovery_id": recovery["id"], "resolved_at": core.now()})
    core.log_event(dep["id"], f"recovery.{action}", project_id=project["id"],
                   user_id=user.get("id", ""), details=detail, status=status)
    _notify_project(project, user.get("id", ""), key="recovery", type="recovery",
                    severity="warning" if outcome != "recovered" else "success",
                    title=f"{project.get('name', 'Project')} · auto-recovery {outcome}",
                    message=f"{FAILURE_LABELS.get(failure['failure_type'], 'Failure')}: "
                            f"{detail}",
                    meta={"deployment_id": dep["id"], "recovery_id": recovery["id"],
                          "action": action})
    core.audit("deployment.recovery", user=user, resource_type="deployment_recovery",
               resource_id=recovery["id"], project_id=project["id"],
               changes={"action": action, "outcome": outcome,
                        "failure_type": failure["failure_type"]},
               category="deployment", request=request)
    return recovery


@router.post("/api/monitoring/scan")
def monitoring_scan(body: ScanIn | None = None, request: Request = None,
                    user: dict = Depends(require_user)):
    """Run failure detection across a project (or every project you can deploy to)."""
    project_id = ((body.project_id if body else "") or "").strip()
    if project_id:
        core.assert_role(user, project_id, "deployer")
        projects = [core.get_or_404("projects", project_id, "project")]
    else:
        projects = [p for p in core.visible_projects(user)
                    if core.rank(core.role_for(user["id"], p["id"])
                                 or ("admin" if core.is_platform_admin(user) else None))
                    >= core.rank("deployer")]

    settings = _settings_for(user["id"])
    failures: list[dict] = []
    recoveries: list[dict] = []
    for project in projects:
        open_rows = [f for f in _all("failure_events", {"project_id": project["id"]})
                     if not f.get("resolved")]
        open_keys = {(f.get("deployment_id"), f.get("failure_type")) for f in open_rows}
        for dep in _scan_candidates(project["id"]):
            for candidate in _detect(project, dep, settings):
                key = (dep["id"], candidate["failure_type"])
                if key in open_keys:
                    continue  # already tracked and unresolved — do not duplicate
                open_keys.add(key)
                failure = db.insert("failure_events", {
                    "project_id": project["id"],
                    "deployment_id": dep["id"],
                    "failure_type": candidate["failure_type"],
                    "label": FAILURE_LABELS.get(candidate["failure_type"],
                                                candidate["failure_type"]),
                    "severity": candidate["severity"],
                    "detail": candidate["detail"],
                    "detected_at": core.now(),
                    "resolved": False,
                    "recovery_action": "",
                    "created_at": core.iso(),
                })
                failures.append(failure)
                recoveries.append(_recover(project, dep, failure, settings, user, request))

    core.audit("monitoring.scanned", user=user, resource_type="project",
               resource_id=project_id, project_id=project_id,
               changes={"projects": len(projects), "failures": len(failures),
                        "recoveries": len(recoveries)},
               category="deployment", request=request)
    return {
        "failures": failures,
        "recoveries": recoveries,
        "scanned_projects": [{"id": p["id"], "name": p.get("name", "")} for p in projects],
        "policy": settings.get("recovery_policy"),
        "scanned_at": core.iso(),
    }


@router.get("/api/monitoring/failures")
def monitoring_failures(project_id: str = Query(default=""),
                        resolved: bool | None = Query(default=None),
                        user: dict = Depends(require_user)):
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = _all("failure_events", {"project_id": project_id})
    else:
        visible = _visible_project_ids(user)
        rows = [f for f in _all("failure_events") if f.get("project_id") in visible]
    if resolved is not None:
        rows = [f for f in rows if bool(f.get("resolved")) is bool(resolved)]
    rows.sort(key=lambda f: int(f.get("detected_at") or 0), reverse=True)
    names = _project_names()
    return [{**f, "project_name": names.get(f.get("project_id", ""), "")} for f in rows]


@router.get("/api/monitoring/recoveries")
def monitoring_recoveries(project_id: str = Query(default=""),
                          deployment_id: str = Query(default=""),
                          user: dict = Depends(require_user)):
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = _all("deployment_recovery", {"project_id": project_id})
    else:
        visible = _visible_project_ids(user)
        rows = [r for r in _all("deployment_recovery") if r.get("project_id") in visible]
    if deployment_id:
        rows = [r for r in rows if r.get("deployment_id") == deployment_id]
    rows.sort(key=lambda r: int(r.get("started_at") or 0), reverse=True)
    names = _project_names()
    return [{**r, "project_name": names.get(r.get("project_id", ""), "")} for r in rows]


@router.post("/api/monitoring/recoveries/{recovery_id}/ack")
def acknowledge_recovery(recovery_id: str, request: Request,
                         user: dict = Depends(require_user)):
    """Acknowledge a recovery — the manual policy waits for exactly this."""
    recovery = core.get_or_404("deployment_recovery", recovery_id, "recovery")
    core.assert_role(user, recovery.get("project_id", ""), "deployer")
    db.update("deployment_recovery", {"id": recovery_id},
              {"acknowledged": True, "acknowledged_by": user.get("email", ""),
               "acknowledged_at": core.now(), "status": "acknowledged"})
    db.update("failure_events", {"id": recovery.get("failure_id", "")},
              {"resolved": True, "resolved_at": core.now(),
               "recovery_action": recovery.get("action", "")})
    core.audit("recovery.acknowledged", user=user, resource_type="deployment_recovery",
               resource_id=recovery_id, project_id=recovery.get("project_id", ""),
               changes={"action": recovery.get("action")}, category="deployment",
               request=request)
    return db.find_one("deployment_recovery", {"id": recovery_id}) or recovery


# ================================================================ seed data

# (project index, days ago, sha, subject, author, trigger, outcome, final status, profile)
SEED_DEPLOYMENTS = [
    (0, 9.2, "a1f3c7d94b2e5608f71c33ad9b0e4415cc27de10",
     "feat(api): add the async job queue", "Maya Chen", "git_push", "success", "", "normal"),
    (0, 7.5, "b8e2905ff41c7d3a6520be99c1d47f0a3e6b8812",
     "fix(db): tighten the connection pool timeout", "Rui Alves", "git_push", "failed",
     "", "errors"),
    (0, 6.9, "c4d77ab1e8093f6ba2d5c07419fe62d8a3401bb7",
     "fix(db): raise the pool size to 20", "Rui Alves", "manual", "success", "", "normal"),
    (0, 2.1, "d90ff31c7e4b28a5610d3f9c88ba24e77105cd63",
     "perf(api): stream large payloads", "Demo User", "manual", "success", "rolled_back",
     "normal"),
    (0, 2.0, "c4d77ab1e8093f6ba2d5c07419fe62d8a3401bb7",
     "rollback to c4d77ab — restore the stable pool config", "Demo User", "rollback",
     "success", "", "normal"),
    (0, 0.3, "e77b104a95c2d8f30617be44a9c1d2035fe89a71",
     "chore(deps): bump the framework to 0.115", "Demo User", "manual", "in_flight",
     "", "normal"),
    (1, 8.1, "f21a9c86d05e3b47ca9128fd60b3e7419acd5502",
     "feat(blog): syntax-highlighted mdx code blocks", "Sam Okafor", "git_push", "success",
     "", "normal"),
    (1, 1.2, "2c9a7743be80f15d6c2a09e7f4318bd05c6721aa",
     "feat(cms): preview unpublished drafts", "Maya Chen", "git_push", "failed", "",
     "errors"),
    (1, 1.0, "2c9a7743be80f15d6c2a09e7f4318bd05c6721aa",
     "feat(cms): preview unpublished drafts", "CloudLaunch auto-recovery", "auto_recovery",
     "success", "", "normal"),
    (2, 5.6, "3e4b810cf27a94d6be013528fa7c6d9401eb3327",
     "feat(worker): batch the webhook retries", "Rui Alves", "git_push", "success", "",
     "normal"),
    (2, 3.3, "4f5c921ad38b06e7cf124639ab8d7e0512fc4438",
     "refactor(queue): switch to redis streams", "Maya Chen", "manual", "success",
     "rolled_back", "normal"),
    (2, 3.2, "3e4b810cf27a94d6be013528fa7c6d9401eb3327",
     "rollback to 3e4b810 — restore the batched retry worker", "Demo User", "rollback",
     "success", "", "hot"),
]

SEED_WEBHOOKS = [
    (0, "github", "refs/heads/main", "a1f3c7d94b2e5608f71c33ad9b0e4415cc27de10", "accepted",
     9.2, ""),
    (1, "github", "refs/heads/main", "f21a9c86d05e3b47ca9128fd60b3e7419acd5502", "accepted",
     8.1, ""),
    (2, "gitlab", "refs/heads/feature/redis-streams",
     "9ab13cc7f0d24e5b8317ac0645fe2d9013bb7742", "ignored", 4.1,
     "branch 'feature/redis-streams' is not the tracked branch 'develop'"),
    (1, "github", "refs/heads/main", "2c9a7743be80f15d6c2a09e7f4318bd05c6721aa", "accepted",
     1.2, ""),
    (0, "github", "refs/heads/main", "7cd0912ab4e63f5810d2c74e93ab150fd7602c88", "rejected",
     0.8, "invalid webhook signature"),
]


def _metric_profile(profile: str, rng) -> dict:
    if profile == "hot":
        return {"cpu": rng.randint(86, 95), "mem": rng.randint(760, 940),
                "err": round(rng.uniform(0.4, 1.6), 2)}
    if profile == "errors":
        return {"cpu": rng.randint(52, 74), "mem": rng.randint(520, 700),
                "err": round(rng.uniform(6.5, 13.0), 2)}
    return {"cpu": rng.randint(17, 58), "mem": rng.randint(180, 620),
            "err": round(rng.uniform(0.05, 1.4), 2)}


def _seed_metrics(dep: dict, profile: str, end_ts: int) -> None:
    """24 hourly samples per deployment so every chart has a real shape."""
    rng = _rng("metrics", dep["id"])
    base = _metric_profile(profile, rng)
    limit_mb = 1024
    for index in range(24):
        ts = end_ts - (23 - index) * 3600
        wave = (index % 6) - 2
        db.insert("cloud_metrics", {
            "deployment_id": dep["id"],
            "project_id": dep.get("project_id", ""),
            "cpu_percent": max(1.0, round(base["cpu"] + wave * 2.4 + rng.uniform(-4, 4), 2)),
            "memory_mb": max(48, round(base["mem"] + wave * 11 + rng.uniform(-24, 24), 1)),
            "memory_limit_mb": limit_mb,
            "disk_gb": round(1.6 + index * 0.03 + rng.uniform(0, 0.4), 2),
            "requests_per_min": max(0, int(140 + wave * 26 + rng.uniform(-40, 90))),
            "error_rate": max(0.0, round(base["err"] + rng.uniform(-0.4, 0.6), 2)),
            "timestamp": ts,
            "created_at": core.iso(ts),
        })


def _seed_deployments(demo: dict) -> list[dict]:
    created: list[dict] = []
    now = core.now()
    for spec in SEED_DEPLOYMENTS:
        (index, days, sha, subject, author, trigger, outcome, final, profile) = spec
        project = db.find_one("projects", {"id": core.DEMO_PROJECTS[index]})
        if not project:
            continue
        started_at = now - int(days * 86400)
        dep = _create_deployment(
            project, user=demo, outcome=outcome, branch=project.get("branch") or "main",
            commit_sha=sha, commit_message=subject, author=author, trigger=trigger,
            started_at=started_at,
            retry_count=1 if trigger == "auto_recovery" else 0)
        if final == "rolled_back":
            dep = _touch(dep["id"], {"status": "rolled_back", "is_stable": False,
                                     "sync_state": "out_of_sync"})
            _append_log(dep["id"], "Superseded by a rollback to the previous stable release",
                        level="warn", phase="post_deploy",
                        ts=started_at + int(dep.get("duration_seconds") or 60) + 900)
        created.append({**dep, "_profile": profile, "_index": index})

    # Metrics: the newest deployment per project reports right up to "now" so the
    # dashboard's 24h window is always populated.
    newest: dict[int, dict] = {}
    for dep in created:
        current = newest.get(dep["_index"])
        if not current or int(dep.get("started_at") or 0) > int(current.get("started_at") or 0):
            newest[dep["_index"]] = dep
    newest_ids = {d["id"] for d in newest.values()}
    for dep in created:
        finished = int(dep.get("finished_at") or dep.get("started_at") or now)
        end_ts = now if dep["id"] in newest_ids else min(now, finished + 24 * 3600)
        _seed_metrics(dep, dep["_profile"], end_ts)
    return created


def _seed_rollbacks(created: list[dict]) -> None:
    """Two historical rollbacks, wired to the deployments seeded above."""
    if db.count("rollback_history") > 0:
        return
    by_sha: dict[str, list[dict]] = {}
    for dep in created:
        by_sha.setdefault(dep.get("commit_sha", ""), []).append(dep)
    pairs = [
        ("d90ff31c7e4b28a5610d3f9c88ba24e77105cd63",
         "c4d77ab1e8093f6ba2d5c07419fe62d8a3401bb7",
         "p95 latency tripled after the streaming change"),
        ("4f5c921ad38b06e7cf124639ab8d7e0512fc4438",
         "3e4b810cf27a94d6be013528fa7c6d9401eb3327",
         "redis streams dropped jobs under back-pressure"),
    ]
    for bad_sha, good_sha, reason in pairs:
        bad = next((d for d in by_sha.get(bad_sha, [])), None)
        candidates = sorted(by_sha.get(good_sha, []),
                            key=lambda d: int(d.get("started_at") or 0))
        if not bad or not candidates:
            continue
        target = candidates[0]
        restored = candidates[-1] if len(candidates) > 1 else candidates[0]
        db.insert("rollback_history", {
            "project_id": bad.get("project_id", ""),
            "deployment_id": restored["id"],
            "from_deployment_id": bad["id"],
            "to_deployment_id": target["id"],
            "reason": reason,
            "outcome": "success",
            "triggered_by": core.DEMO_EMAIL,
            "timestamp": int(bad.get("started_at") or core.now()) + 5400,
        })


def _seed_failures(created: list[dict]) -> None:
    if db.count("failure_events") > 0:
        return
    failed = [d for d in created if d.get("status") == "failed"]
    rolled = [d for d in created if d.get("status") == "rolled_back"]
    now = core.now()

    if failed:
        dep = failed[0]
        failure = db.insert("failure_events", {
            "project_id": dep.get("project_id", ""), "deployment_id": dep["id"],
            "failure_type": "container_startup_failure",
            "label": FAILURE_LABELS["container_startup_failure"], "severity": "critical",
            "detail": "the container exited with code 1 before binding to the port",
            "detected_at": int(dep.get("finished_at") or now) + 60,
            "resolved": True, "recovery_action": "retry", "created_at": core.iso(),
        })
        db.insert("deployment_recovery", {
            "deployment_id": dep["id"], "project_id": dep.get("project_id", ""),
            "failure_id": failure["id"], "failure_type": "container_startup_failure",
            "action": "retry", "attempt": 1, "status": "completed",
            "detail": "retry 1 of 2 per the retry_then_rollback policy — the rebuild passed",
            "policy": "retry_then_rollback", "new_deployment_id": "",
            "started_at": int(dep.get("finished_at") or now) + 90,
            "finished_at": int(dep.get("finished_at") or now) + 240,
            "outcome": "recovered", "acknowledged": True, "created_at": core.now(),
        })
    if len(failed) > 1:
        dep = failed[1]
        db.insert("failure_events", {
            "project_id": dep.get("project_id", ""), "deployment_id": dep["id"],
            "failure_type": "error_rate_threshold_breach",
            "label": FAILURE_LABELS["error_rate_threshold_breach"], "severity": "critical",
            "detail": "error rate held above 9% for six consecutive samples",
            "detected_at": int(dep.get("finished_at") or now) + 120,
            "resolved": False, "recovery_action": "", "created_at": core.iso(),
        })
    if rolled:
        dep = rolled[-1]
        failure = db.insert("failure_events", {
            "project_id": dep.get("project_id", ""), "deployment_id": dep["id"],
            "failure_type": "configuration_drift",
            "label": FAILURE_LABELS["configuration_drift"], "severity": "medium",
            "detail": "the running release lagged the environment by one revision",
            "detected_at": int(dep.get("started_at") or now) + 7200,
            "resolved": True, "recovery_action": "adjust_parameters",
            "created_at": core.iso(),
        })
        db.insert("deployment_recovery", {
            "deployment_id": dep["id"], "project_id": dep.get("project_id", ""),
            "failure_id": failure["id"], "failure_type": "configuration_drift",
            "action": "adjust_parameters", "attempt": 1, "status": "completed",
            "detail": "re-applied the environment configuration and re-synced the release",
            "policy": "retry_then_rollback", "new_deployment_id": "",
            "started_at": int(dep.get("started_at") or now) + 7260,
            "finished_at": int(dep.get("started_at") or now) + 7380,
            "outcome": "recovered", "acknowledged": False, "created_at": core.now(),
        })


def _seed_webhook_secrets() -> None:
    """One HMAC secret per demo project so signature validation is demonstrable."""
    for project_id in core.DEMO_PROJECTS:
        project = db.find_one("projects", {"id": project_id})
        if not project or db.find_one("webhook_secrets", {"project_id": project_id}):
            continue
        db.insert("webhook_secrets", {
            "project_id": project_id,
            "provider": project.get("provider") or "github",
            "secret": _sha("webhook-secret", project_id)[:40],
            "created_at": core.now(),
        })


def _seed_webhook_deliveries() -> None:
    if db.count("webhook_deliveries") > 0:
        return
    now = core.now()
    for index, provider, ref, sha, status, days, error in SEED_WEBHOOKS:
        project = db.find_one("projects", {"id": core.DEMO_PROJECTS[index]})
        if not project:
            continue
        branch = ref.split("refs/heads/")[-1]
        deployment = None
        if status == "accepted":
            matches = [d for d in _all("deployments", {"project_id": project["id"]})
                       if d.get("commit_sha") == sha]
            deployment = matches[0] if matches else None
        _record_delivery({
            "provider": provider, "event": "push", "ref": ref, "commit_sha": sha,
            "branch": branch, "commit_count": 1 if status != "ignored" else 3,
            "author": "Maya Chen" if index != 2 else "Rui Alves",
        }, project["id"], status, error=error,
            deployment_id=deployment["id"] if deployment else "",
            ts=now - int(days * 86400))


def _seed_deployment_state() -> None:
    if db.count("deployment_state") > 0:
        return
    for project_id in core.DEMO_PROJECTS:
        deps = _all("deployments", {"project_id": project_id})
        deps.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
        for dep in deps[:2]:
            drift = []
            if dep.get("status") in ("failed", "rolled_back"):
                drift = [{"field": "commit_sha", "deployed": (dep.get("commit_sha") or "")[:7],
                          "latest": _sha("drift", dep["id"])[:7],
                          "detail": "the IDE has uncommitted changes for this project"}]
            ts = int(dep.get("finished_at") or dep.get("started_at") or core.now())
            db.insert("deployment_state", {
                "project_id": project_id,
                "deployment_id": dep["id"],
                "git_commit_hash": dep.get("commit_sha", ""),
                "git_branch": dep.get("branch", ""),
                "ide_change_detected": bool(drift),
                "synced_at": core.iso(ts),
                "timestamp": ts,
                "drift": drift,
            })


def _seed_upload(demo: dict) -> None:
    """A part-finished upload so the resume UI has something real to continue."""
    if db.count("uploads") > 0:
        return
    total_chunks = 8
    upload = db.insert("uploads", {
        "user_id": demo["id"],
        "project_id": core.DEMO_PROJECTS[0],
        "filename": "aurora-api-build-artifacts.tar.gz",
        "total_chunks": total_chunks,
        "total_bytes": total_chunks * 262_144,
        "received_chunks": [],
        "bytes_received": 0,
        "assembled_bytes": 0,
        "sha256": "",
        "complete": False,
        "status": "in_progress",
        "created_at": core.now() - 900,
        "updated_at": core.now() - 240,
    })
    received, size_total = [], 0
    for index in range(5):  # chunks 5-7 are still missing — the link dropped mid-upload
        blob = _sha("chunk", upload["id"], str(index)).encode() * 8
        db.insert("upload_chunks", {
            "upload_id": upload["id"],
            "chunk_index": index,
            "size": len(blob),
            "checksum": hashlib.sha256(blob).hexdigest(),
            "data": base64.b64encode(blob).decode(),
            "received_at": core.now() - 900 + index * 60,
            "duplicate": False,
        })
        received.append(index)
        size_total += len(blob)
    db.update("uploads", {"id": upload["id"]},
              {"received_chunks": received, "bytes_received": size_total})


def _seed_connectivity() -> None:
    if db.count("connectivity_checks") > 0:
        return
    db.insert("connectivity_checks", {
        "online": True, "latency_ms": DEFAULT_LATENCY_MS,
        "bandwidth_kbps": DEFAULT_BANDWIDTH_KBPS, "degraded": False,
        "checked_at": core.iso(core.now() - 3600), "timestamp": core.now() - 3600,
        "source": "simulated", "paused_deployments": [],
    })
    db.insert("connectivity_checks", {
        "online": True, "latency_ms": DEFAULT_LATENCY_MS + 12,
        "bandwidth_kbps": DEFAULT_BANDWIDTH_KBPS - 300, "degraded": False,
        "checked_at": core.iso(core.now() - 120), "timestamp": core.now() - 120,
        "source": "probe", "paused_deployments": [],
    })


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    demo = core.demo_user()
    if not demo:
        return
    _seed_webhook_secrets()
    _seed_connectivity()
    if db.count("user_settings", {"user_id": demo["id"]}) == 0:
        _settings_for(demo["id"])
    if db.count("deployments") == 0:
        created = _seed_deployments(demo)
        _seed_rollbacks(created)
        _seed_failures(created)
    _seed_webhook_deliveries()
    _seed_deployment_state()
    _seed_upload(demo)
