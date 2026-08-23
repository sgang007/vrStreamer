"""Platform configuration types: auth providers, pricing tiers and SLA documents.

These mirror the documents seeded and served by `app.routes.access` (`auth_providers`,
`pricing_tiers`, `sla_documents`, `sla_metrics`) and the billing plans in
`app.routes.subscriptions`. Shared type definitions only — the routers are untouched.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

AUTH_PROVIDERS = "auth_providers"
PRICING_TIERS = "pricing_tiers"
SLA_DOCUMENTS = "sla_documents"
SLA_METRICS = "sla_metrics"

PROVIDER_TYPES = ("password", "oauth", "sso", "magic_link")
PROVIDER_STATUSES = ("connected", "disabled", "beta", "planned")


class AuthProvider(BaseModel):
    """A sign-in method offered by the transparent authentication hub."""

    id: str = ""
    name: str = ""
    type: str = "oauth"
    status: str = "connected"
    enabled: bool = True
    order: int = 0
    logo: str = ""
    description: str = ""
    setup_steps: list[str] = Field(default_factory=list)
    pricing_note: str = ""
    sla_uptime_percent: float = 99.9
    sla_response_time_minutes: int = 60
    docs_url: str = ""
    pricing_url: str = ""
    updated_at: int = 0


class PricingTier(BaseModel):
    """A marketing pricing tier (collection: pricing_tiers).

    Prices intentionally match `subscription_plans` in app.routes.subscriptions so the
    marketing table and the billing screen never disagree. A limit of 0 means unlimited.
    """

    id: str = ""
    name: str = ""
    price_monthly: float = 0
    price_annual: float = 0
    currency: str = "USD"
    deployment_limit: int = 0
    seat_limit: int = 0
    build_minutes: int = 0
    support_level: str = ""
    auth_mau_included: int = 0
    overage_fee: str = ""
    highlighted: bool = False
    features: list[str] = Field(default_factory=list)

    @property
    def is_unlimited(self) -> bool:
        return self.deployment_limit == 0 and self.seat_limit == 0


class SLAInfo(BaseModel):
    """A published SLA document (collection: sla_documents)."""

    id: str = ""
    name: str = ""
    uptime_guarantee: str = ""
    support_response: str = ""
    credit_policy: str = ""
    scope: str = ""
    updated_at: str = ""


class SLAMetric(BaseModel):
    """Measured SLA performance per auth provider (collection: sla_metrics)."""

    id: str = ""
    provider_id: str = ""
    name: str = ""
    uptime_percentage: float = 100.0
    incident_response_time_minutes: int = 0
    events_24h: int = 0
    failed_events_24h: int = 0
    sla_uptime_percent: float = 99.9
    meets_sla: bool = True
    last_updated: str = ""
