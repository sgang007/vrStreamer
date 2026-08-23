"""Deployment pause/resume state types.

Mirrors the fields `app.routes.deployments` already stores on a `deployments` document
when a deploy is paused (manually or automatically by connectivity loss) and resumed.
These are shared type definitions — the router keeps writing plain dicts.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# Sync states used by the deploy loop (mirrors deployments.SYNC_STATES).
SYNC_SYNCED = "synced"
SYNC_SYNCING = "syncing"
SYNC_OUT_OF_SYNC = "out_of_sync"
SYNC_PAUSED = "paused"
SYNC_STATES = (SYNC_SYNCED, SYNC_SYNCING, SYNC_OUT_OF_SYNC, SYNC_PAUSED)

# Reasons a deployment may be paused — `auto_paused` is only set by connectivity loss.
PAUSE_REASONS = ("manual", "connectivity_lost", "policy", "operator")


class DeploymentPauseState(BaseModel):
    """The pause-related slice of a `deployments` document."""

    deployment_id: str = ""
    project_id: str = ""
    status: str = ""
    sync_state: str = SYNC_SYNCED
    paused: bool = False
    auto_paused: bool = False
    paused_from_status: str = ""
    paused_at: int = 0
    resumed_at: int = 0
    reason: str = ""

    @classmethod
    def from_deployment(cls, dep: dict) -> "DeploymentPauseState":
        return cls(
            deployment_id=dep.get("id", ""),
            project_id=dep.get("project_id", ""),
            status=dep.get("status", ""),
            sync_state=dep.get("sync_state", SYNC_SYNCED),
            paused=dep.get("sync_state") == SYNC_PAUSED,
            auto_paused=bool(dep.get("auto_paused")),
            paused_from_status=dep.get("paused_from_status", "") or "",
            paused_at=int(dep.get("paused_at") or 0),
            resumed_at=int(dep.get("resumed_at") or 0),
            reason=dep.get("pause_reason", "") or "",
        )


class PauseRequest(BaseModel):
    """Body accepted when a pause/resume is requested explicitly."""

    reason: str = ""


class ConnectivityState(BaseModel):
    """A `connectivity_checks` sample — what the offline banner renders."""

    online: bool = True
    latency_ms: int = 0
    bandwidth_kbps: int = 0
    degraded: bool = False
    source: str = "probe"
    checked_at: str = ""
    timestamp: int = 0
    paused_deployments: list[str] = Field(default_factory=list)


class PauseOutcome(BaseModel):
    """Result of a pause/resume orchestration pass across many deployments."""

    action: str = "none"          # "paused" | "resumed" | "none"
    online: bool = True
    reason: str = ""
    affected: list[dict] = Field(default_factory=list)
    count: int = 0
