"""Deployment metrics API — real-time status + historical resource series.

Thin HTTP surface over `app.services.metrics`: the router resolves the deployment,
enforces `viewer` on its project and hands off. All numbers come from the mockable
`CloudWatchAdapter`, so nothing here touches the network.

Not defined here on purpose (they already exist elsewhere — redefining would silently
shadow them):
    GET  /api/metrics/cloud/{project_id}   app.routes.deployments (shares
                                           services.metrics.project_metrics)
    GET  /api/deployments/{id}/metrics     app.routes.deployments
    GET  /api/monitoring/failures          app.routes.deployments
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app import core, db
from app.auth import require_user
from app.models.metrics import CLOUD_METRICS, DEPLOYMENT_METRICS, FAILURE_EVENTS
from app.services import metrics as metrics_service

router = APIRouter(tags=["metrics"])


# ================================================================ endpoints

@router.get("/api/metrics/deployment/{deployment_id}")
def deployment_metrics(deployment_id: str, window: str = Query(default="24h"),
                       user: dict = Depends(require_user)):
    """Real-time snapshot + historical series for one deployment.

    404 when the id is unknown, 403 when the caller has no role on its project.
    """
    deployment = core.get_or_404("deployments", deployment_id, "deployment")
    core.assert_role(user, deployment.get("project_id", ""), "viewer")
    payload = metrics_service.deployment_metrics(deployment, window)
    project = db.find_one("projects", {"id": deployment.get("project_id", "")}) or {}
    payload["project_name"] = project.get("name", "")
    return payload


@router.post("/api/metrics/deployment/{deployment_id}/collect")
def collect_deployment_metrics(deployment_id: str, request: Request,
                               user: dict = Depends(require_user)):
    """Take a fresh sample now — one status point plus one resource sample."""
    deployment = core.get_or_404("deployments", deployment_id, "deployment")
    core.assert_role(user, deployment.get("project_id", ""), "deployer")
    collected = metrics_service.collect(deployment, message="manual metric collection")
    core.audit("metrics.collected", user=user, resource_type="deployment",
               resource_id=deployment_id, project_id=deployment.get("project_id", ""),
               changes={"adapter": metrics_service.get_adapter().name},
               category="deployment", request=request)
    return {
        "deployment_id": deployment_id,
        "project_id": deployment.get("project_id", ""),
        "collected_at": core.iso(),
        "source": metrics_service.get_adapter().describe(),
        **collected,
    }


@router.post("/api/metrics/deployment/{deployment_id}/detect")
def detect_deployment_failures(deployment_id: str, request: Request,
                               user: dict = Depends(require_user)):
    """Run failure detection (startup, provisioning, config drift, thresholds) on one
    deployment and record whatever it finds as FailureEvents."""
    deployment = core.get_or_404("deployments", deployment_id, "deployment")
    core.assert_role(user, deployment.get("project_id", ""), "deployer")
    project = db.find_one("projects", {"id": deployment.get("project_id", "")}) or {}
    recorded = metrics_service.scan_deployment(project, deployment, user=user)
    return {
        "deployment_id": deployment_id,
        "project_id": deployment.get("project_id", ""),
        "detected": recorded,
        "count": len(recorded),
        "open_failures": metrics_service.open_failures(deployment_id=deployment_id),
        "expected_config": metrics_service.expected_config(project, deployment),
        "current_config": metrics_service.current_config(deployment),
        "scanned_at": core.iso(),
    }


# ================================================================ seed data

# (project index, phase, progress, status, minutes-ago, message)
SEED_STATUS_POINTS = [
    ("resolve_commit", 8, "building", 9, "Resolved the target commit"),
    ("install_deps", 28, "building", 8, "Installed dependencies from the lockfile"),
    ("build", 55, "building", 6, "Compiled the application bundle"),
    ("push_image", 72, "deploying", 4, "Pushed the container image to the registry"),
    ("deploy", 88, "deploying", 2, "Rolled the new revision into the region"),
    ("health_check", 100, "success", 1, "Health checks passed — the release is live"),
]


def _latest_deployment(project_id: str) -> dict | None:
    deps = db.find("deployments", {"project_id": project_id}, limit=100_000)
    if not deps:
        return None
    deps.sort(key=lambda d: int(d.get("started_at") or 0), reverse=True)
    return deps[0]


def _seed_status_points(deployment: dict) -> None:
    """A believable status timeline so the live-progress panel is never empty."""
    if db.count(DEPLOYMENT_METRICS, {"deployment_id": deployment["id"]}) > 0:
        return
    end = int(deployment.get("finished_at") or deployment.get("started_at") or core.now())
    final = deployment.get("status", "success")
    for phase, progress, status, minutes_ago, message in SEED_STATUS_POINTS:
        is_last = progress == 100
        db.insert(DEPLOYMENT_METRICS, {
            "deployment_id": deployment["id"],
            "project_id": deployment.get("project_id", ""),
            "status": final if is_last else status,
            "phase": phase,
            "progress_percent": progress,
            "sync_state": deployment.get("sync_state", "synced"),
            "message": message,
            "timestamp": end - minutes_ago * 60,
        })


def _seed_cloud_points(deployment: dict) -> None:
    """Guarantee every deployment chart has a shape, even ones created outside the seeder."""
    if db.count(CLOUD_METRICS, {"deployment_id": deployment["id"]}) >= 6:
        return
    metrics_service.backfill_cloud_metrics(deployment, points=24, interval_seconds=3600)


def _seed_drift_failure(project: dict, deployment: dict) -> None:
    """One unresolved configuration-drift event so the failure panel has real content."""
    existing = db.find(FAILURE_EVENTS, {"project_id": project["id"]}, limit=1000)
    if any(f.get("failure_type") == "configuration_drift" for f in existing):
        return
    candidate = metrics_service.detect_configuration_drift(project, deployment)
    if not candidate:
        candidate = {
            "failure_type": "configuration_drift",
            "severity": "medium",
            "detail": f"the running release targets {deployment.get('region') or 'a region'} "
                      f"but {project.get('name', 'the project')} now targets "
                      f"{project.get('region', 'another region')}",
        }
    metrics_service.record_failure(project, deployment, candidate, notify=False)


def seed() -> None:
    """Idempotent boot seeding — guarded per deployment so reboots never duplicate rows."""
    for index, project_id in enumerate(core.DEMO_PROJECTS):
        project = db.find_one("projects", {"id": project_id})
        if not project:
            continue
        deployment = _latest_deployment(project_id)
        if not deployment:
            continue
        _seed_status_points(deployment)
        _seed_cloud_points(deployment)
        if index == len(core.DEMO_PROJECTS) - 1:
            # Exactly one demo project carries drift, so "healthy" projects stay healthy.
            _seed_drift_failure(project, deployment)
