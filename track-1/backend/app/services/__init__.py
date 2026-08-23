"""Business logic that outlives any single route module.

    app.services.metrics       metric collection (mockable CloudWatchAdapter), aggregation
                               helpers and failure detection
    app.services.permissions   project membership CRUD + the action -> role matrix
    app.services.connectivity  link monitoring (mockable probe) and deployment
                               pause/resume orchestration

Services only depend on `app.db`, `app.core` and `app.models` — never on routers — so any
router can import them without creating a cycle.
"""

from app.services import connectivity, metrics, permissions

__all__ = ["connectivity", "metrics", "permissions"]
