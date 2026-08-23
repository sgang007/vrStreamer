"""Shared type definitions for deployment / cloud metrics and failure events.

These are *descriptions of documents that already exist* — every collection named here is
written today by `app.routes.deployments`, so nothing in this module invents a parallel
store. Import these constants instead of hard-coding collection names or failure strings.

Collection mapping (existing name on the left is authoritative)
    deployment_status  <- the "deployment metric point" stream (status/phase/progress
                          snapshots written by the build pipeline). Aliased below as
                          DEPLOYMENT_METRICS so callers can speak either vocabulary.
    cloud_metrics      <- CloudWatch-style resource samples (cpu/memory/disk/rps/errors).
    failure_events     <- detected failures awaiting or holding a recovery outcome.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- collections

DEPLOYMENT_METRICS = "deployment_status"   # canonical name of the deployment metric stream
CLOUD_METRICS = "cloud_metrics"
FAILURE_EVENTS = "failure_events"

# Kept for readability at call sites that think in "metrics" rather than "status".
DEPLOYMENT_METRICS_COLLECTION = DEPLOYMENT_METRICS
CLOUD_METRICS_COLLECTION = CLOUD_METRICS
FAILURE_EVENTS_COLLECTION = FAILURE_EVENTS

# ---------------------------------------------------------------- vocabularies

METRIC_FIELDS = ("cpu_percent", "memory_mb", "disk_gb", "requests_per_min", "error_rate")

FAILURE_TYPES = (
    "container_startup_failure",
    "resource_provisioning_error",
    "configuration_drift",
    "cpu_threshold_breach",
    "memory_threshold_breach",
    "error_rate_threshold_breach",
)

FAILURE_LABELS = {
    "container_startup_failure": "Container failed to start",
    "resource_provisioning_error": "Resource provisioning error",
    "configuration_drift": "Configuration drift",
    "cpu_threshold_breach": "CPU threshold breached",
    "memory_threshold_breach": "Memory threshold breached",
    "error_rate_threshold_breach": "Error rate threshold breached",
}

FAILURE_SEVERITIES = ("low", "medium", "high", "critical")

# ---------------------------------------------------------------- document schemas

DOCUMENT_SCHEMAS: dict[str, tuple[str, ...]] = {
    DEPLOYMENT_METRICS: ("id", "deployment_id", "project_id", "status", "phase",
                         "progress_percent", "sync_state", "message", "timestamp"),
    CLOUD_METRICS: ("id", "deployment_id", "project_id", "cpu_percent", "memory_mb",
                    "memory_limit_mb", "disk_gb", "requests_per_min", "error_rate",
                    "timestamp", "created_at"),
    FAILURE_EVENTS: ("id", "project_id", "deployment_id", "failure_type", "label",
                     "severity", "detail", "detected_at", "resolved", "recovery_action",
                     "created_at"),
}


def schema_for(collection: str) -> tuple[str, ...]:
    """The documented field list of a metrics collection ( () when unknown )."""
    return DOCUMENT_SCHEMAS.get(collection, ())


def project_document(collection: str, doc: dict) -> dict:
    """Keep only the documented fields of `doc` — handy before returning raw rows."""
    fields = schema_for(collection)
    if not fields:
        return dict(doc)
    return {k: doc.get(k) for k in fields if k in doc}


# ---------------------------------------------------------------- dataclasses

@dataclass
class MetricWindow:
    """A resolved time window: `label` is what the caller asked for ("24h")."""

    label: str
    seconds: int
    start_ts: int
    end_ts: int

    def contains(self, ts: int | float | None) -> bool:
        return self.start_ts <= int(ts or 0) <= self.end_ts

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class MetricRollup:
    """Aggregated view of a metric series (averages + peaks + sample count)."""

    count: int = 0
    averages: dict = field(default_factory=dict)
    peaks: dict = field(default_factory=dict)
    minimums: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- pydantic models

class DeploymentMetricPoint(BaseModel):
    """One snapshot of a deployment's live status (collection: deployment_status)."""

    id: str = ""
    deployment_id: str = ""
    project_id: str = ""
    status: str = ""
    phase: str = ""
    progress_percent: float = 0
    sync_state: str = "synced"
    message: str = ""
    timestamp: int = 0


class CloudMetricPoint(BaseModel):
    """One CloudWatch-style resource sample (collection: cloud_metrics)."""

    id: str = ""
    deployment_id: str = ""
    project_id: str = ""
    cpu_percent: float = 0
    memory_mb: float = 0
    memory_limit_mb: float = 1024
    disk_gb: float = 0
    requests_per_min: float = 0
    error_rate: float = 0
    timestamp: int = 0
    created_at: str = ""


class FailureEvent(BaseModel):
    """A detected failure (collection: failure_events)."""

    id: str = ""
    project_id: str = ""
    deployment_id: str = ""
    failure_type: str = Field(default="container_startup_failure")
    label: str = ""
    severity: str = "medium"
    detail: str = ""
    detected_at: int = 0
    resolved: bool = False
    recovery_action: str = ""
    created_at: str = ""


class FailureEventIn(BaseModel):
    """Body accepted when a failure is reported rather than detected."""

    project_id: str = Field(min_length=1)
    deployment_id: str = ""
    failure_type: str = "container_startup_failure"
    severity: str = "medium"
    detail: str = ""


class MetricSeries(BaseModel):
    """The payload shape returned by the metrics endpoints."""

    deployment_id: str = ""
    project_id: str = ""
    window: str = "24h"
    points: list[dict] = Field(default_factory=list)
    current: dict = Field(default_factory=dict)
    averages: dict = Field(default_factory=dict)
    peak: dict = Field(default_factory=dict)
    count: int = 0
