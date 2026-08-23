"""Shared pydantic / dataclass type definitions.

Nothing here touches the database or FastAPI: these modules describe the shapes the
routers in `app.routes.*` already read and write, so services and other routers can agree
on a contract without importing each other.

    app.models.metrics      metric points, failure events, metric collection names
    app.models.permissions  role constants + project membership models
    app.models.deployment   deployment pause/resume + connectivity state
    app.models.environment  environments and their immutable version snapshots
    app.models.config       auth providers, pricing tiers, SLA documents
"""

from app.models import config, deployment, environment, metrics, permissions

__all__ = ["config", "deployment", "environment", "metrics", "permissions"]
