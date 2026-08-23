"""Platform configuration — the public catalogues: auth providers, pricing and SLAs.

Three read-only endpoints the landing page, the transparent authentication hub and the
billing screen render *before* anyone signs in. They are split out of `app.routes.access`
(which keeps the write side: provider toggles, the mock OAuth adapters, API keys and the
SLA metrics recomputed from the auth event log) so the published configuration lives in
one module.

    GET /api/auth-providers   every sign-in method, in display order
    GET /api/pricing          the marketing tier table, cheapest first
    GET /api/sla              the published SLA documents

Collections owned here
    pricing_tiers   {id, name, price_monthly, price_annual, currency, deployment_limit,
                     seat_limit, build_minutes, support_level, auth_mau_included,
                     overage_fee, features, highlighted}
    sla_documents   {id, name, uptime_guarantee, support_response, credit_policy, scope,
                     updated_at}

`auth_providers` is seeded here but shared with `app.routes.access`: the provider
catalogue doubles as the source of its seeded auth-event history, so the AUTH_PROVIDERS
blueprint stays there and is imported (never copied) — same for the idempotent
`_seed_collection` guard. Shapes are mirrored by the types in `app.models.config`.
"""

from __future__ import annotations

from fastapi import APIRouter

from app import core, db
from app.routes.access import AUTH_PROVIDERS, _seed_collection

router = APIRouter(tags=["config"])


# ================================================================ catalogues

@router.get("/api/auth-providers")
def list_auth_providers():
    return db.find("auth_providers", sort=("order", 1), limit=100)


@router.get("/api/pricing")
def list_pricing():
    return db.find("pricing_tiers", sort=("price_monthly", 1), limit=50)


@router.get("/api/sla")
def list_sla_documents():
    return db.find("sla_documents", sort=("name", 1), limit=50)


# ================================================================ seed data

PRICING_TIERS = [
    {
        "id": "tier-free", "name": "Free", "price_monthly": 0, "price_annual": 0,
        "deployment_limit": 30, "seat_limit": 1, "build_minutes": 200,
        "support_level": "Community", "auth_mau_included": 500,
        "overage_fee": "$0.01 per extra build minute", "highlighted": False,
        "features": ["1 developer seat", "30 deploys / month", "Email + password and OAuth",
                     "Preview environments", "Community Discord support"],
    },
    {
        "id": "tier-indie", "name": "Indie", "price_monthly": 5, "price_annual": 50,
        "deployment_limit": 300, "seat_limit": 3, "build_minutes": 1000,
        "support_level": "Email (48h)", "auth_mau_included": 5000,
        "overage_fee": "$0.008 per extra build minute", "highlighted": True,
        "features": ["3 seats", "300 deploys / month", "Custom domains + free TLS",
                     "Magic link sign-in", "Deployment rollbacks", "Email support in 48h"],
    },
    {
        "id": "tier-studio", "name": "Studio", "price_monthly": 19, "price_annual": 190,
        "deployment_limit": 1500, "seat_limit": 10, "build_minutes": 5000,
        "support_level": "Priority email (12h)", "auth_mau_included": 25000,
        "overage_fee": "$0.006 per extra build minute", "highlighted": False,
        "features": ["10 seats", "1,500 deploys / month", "Role-based access control",
                     "Audit log export", "API keys + IDE plugins", "Priority email in 12h"],
    },
    {
        "id": "tier-scale", "name": "Scale", "price_monthly": 49, "price_annual": 490,
        "deployment_limit": 0, "seat_limit": 0, "build_minutes": 20000,
        "support_level": "Slack channel (2h)", "auth_mau_included": 100000,
        "overage_fee": "$0.004 per extra build minute", "highlighted": False,
        "features": ["Unlimited seats and deploys", "Okta + Azure AD SSO", "SCIM provisioning",
                     "99.95% uptime SLA with credits", "Shared Slack channel in 2h"],
    },
]

SLA_DOCUMENTS = [
    {
        "id": "sla-platform", "name": "Platform Availability SLA",
        "uptime_guarantee": "99.95% monthly for deploy, build and dashboard APIs",
        "support_response": "Sev-1 acknowledged in 30 minutes, 24/7",
        "credit_policy": "10% credit under 99.95%, 25% under 99.5%, 50% under 99.0%",
        "scope": "Studio and Scale plans",
    },
    {
        "id": "sla-authentication", "name": "Authentication SLA",
        "uptime_guarantee": "99.99% for password and magic-link sign-in",
        "support_response": "Sev-1 acknowledged in 15 minutes, 24/7",
        "credit_policy": "25% credit for any month below 99.9% auth availability",
        "scope": "All paid plans (OAuth availability follows the upstream provider)",
    },
    {
        "id": "sla-support", "name": "Support Response SLA",
        "uptime_guarantee": "Not applicable — response-time commitment only",
        "support_response": "Free: best effort · Indie: 48h · Studio: 12h · Scale: 2h",
        "credit_policy": "One month of plan credit after three consecutive misses",
        "scope": "All plans",
    },
]


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    _seed_collection("auth_providers", AUTH_PROVIDERS, updated_at=core.now())
    _seed_collection("pricing_tiers", PRICING_TIERS, currency="USD")
    _seed_collection("sla_documents", SLA_DOCUMENTS, updated_at=core.iso())
