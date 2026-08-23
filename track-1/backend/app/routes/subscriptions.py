"""Affordable subscription plans — the billing half of CloudLaunch Studio.

`app.routes.access` owns `pricing_tiers`, the marketing table on the landing/auth pages.
This module owns the *billing* model behind it: the plan catalogue the product actually
charges against, each user's subscription, metered usage, tokenised payment methods and
invoices. Prices and names are deliberately identical to the marketing tiers
(Free $0 / Indie $5 / Studio $19 / Scale $49) so the two screens never disagree.

The payment adapter is a MOCK (`create_token` / `charge` / `refund`): deterministic, local
and offline. No card data ever reaches this service — a request carrying a raw card number
is rejected with 422 before it is stored anywhere.

Collections owned here
    subscription_plans        {id, key, name, price_monthly, price_annual, tier_level,
                               description, usage_limits{...}, features[], support_level,
                               highlighted, trial_days}
    user_subscriptions        {id, user_id, plan_id, plan_key, status, billing_cycle,
                               started_at, current_period_start, current_period_end,
                               cancel_at_period_end, cancelled_at, trial_ends_at, seats,
                               amount_usd}
    usage_records             {id, user_id, period, metric, used, limit, updated_at}
    payment_methods           {id, user_id, brand, last4, exp_month, exp_year, is_default,
                               token, created_at}
    invoices                  {id, user_id, number, amount_usd, status, period_start,
                               period_end, issued_at, paid_at, lines[]}
    cancellation_feedback     {id, user_id, plan_key, reason, feedback, created_at}
    billing_notification_marks{id, user_id, kind, period, created_at}

A usage limit of 0 means "unlimited" (matching the marketing tiers).
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import core, db
from app.auth import require_user

router = APIRouter(tags=["subscriptions"])

DAY = 24 * 3600
MONTH_DAYS = 30
YEAR_DAYS = 365
BILLING_CYCLES = ("monthly", "annual")
SUBSCRIPTION_STATUSES = ("active", "trialing", "past_due", "cancelled")
WARN_THRESHOLD = 0.8

# Metric key == usage_limits key, so the UI can join them without a lookup table.
USAGE_METRICS = ("deployments_per_month", "projects", "seats", "build_minutes",
                 "storage_gb", "bandwidth_gb")
METRIC_LABELS = {
    "deployments_per_month": "Deployments this month",
    "projects": "Projects",
    "seats": "Team seats",
    "build_minutes": "Build minutes",
    "storage_gb": "Storage (GB)",
    "bandwidth_gb": "Bandwidth (GB)",
}

# A card number anywhere in the body is a hard stop — CloudLaunch is not a card processor.
_CARD_RE = re.compile(r"(?:\d[ -]?){13,19}")


# ================================================================ pydantic bodies

class PlanChangeIn(BaseModel):
    plan_key: str = Field(min_length=1)
    billing_cycle: str | None = None


class TrialIn(BaseModel):
    plan_key: str = Field(min_length=1)


class CancelIn(BaseModel):
    reason: str = ""
    feedback: str = ""


class PaymentMethodIn(BaseModel):
    # extras are allowed on purpose: a client that posts `card_number` must reach
    # `_reject_raw_card` instead of having the field silently dropped by pydantic.
    model_config = {"extra": "allow"}

    token: str = ""
    brand: str = "visa"
    last4: str = ""
    exp_month: int = 12
    exp_year: int = 2030
    is_default: bool = True


# ================================================================ mock payment adapter
# Module-level on purpose: an integration test can import and assert on these directly.

def create_token(brand: str = "visa", last4: str = "4242", exp_month: int = 12,
                 exp_year: int = 2030) -> str:
    """Mint a deterministic fake vault token. No PAN is ever accepted or stored."""
    digest = hashlib.sha256(f"{brand}:{last4}:{exp_month}:{exp_year}".encode()).hexdigest()
    return f"tok_{digest[:24]}"


def charge(user_id: str, amount: float, description: str = "") -> dict:
    """Mock capture. Deterministic transaction id; zero-value charges are a no-op."""
    amount = round(float(amount or 0), 2)
    seed = f"{user_id}:{amount}:{description}:{db.count('invoices')}"
    txn = f"txn_{hashlib.sha256(seed.encode()).hexdigest()[:20]}"
    return {
        "status": "succeeded" if amount > 0 else "no_charge",
        "transaction_id": txn,
        "amount_usd": amount,
        "description": description,
        "receipt_url": f"https://billing.cloudlaunch.dev/receipts/{txn}",
        "processed_at": core.iso(),
    }


def refund(transaction_id: str, amount: float = 0.0, reason: str = "") -> dict:
    """Mock refund against a previous mock charge."""
    amount = round(float(amount or 0), 2)
    seed = f"refund:{transaction_id}:{amount}"
    txn = f"rfnd_{hashlib.sha256(seed.encode()).hexdigest()[:20]}"
    return {
        "status": "refunded",
        "transaction_id": txn,
        "original_transaction_id": transaction_id,
        "amount_usd": amount,
        "reason": reason,
        "receipt_url": f"https://billing.cloudlaunch.dev/receipts/{txn}",
        "processed_at": core.iso(),
    }


def _reject_raw_card(payload: dict) -> None:
    """422 the request if any value looks like a card number (13-19 digits)."""
    for key, value in (payload or {}).items():
        if isinstance(value, bool) or key in ("exp_month", "exp_year"):
            continue
        text = str(value)
        if key == "token" and text.startswith("tok_"):
            continue  # our own opaque vault reference, never a PAN
        if _CARD_RE.search(text) and len(re.sub(r"\D", "", text)) >= 13:
            raise HTTPException(422, "send a payment token, not raw card details")


# ================================================================ plan helpers

def _plans() -> list[dict]:
    return sorted(db.find("subscription_plans", limit=50),
                  key=lambda p: int(p.get("tier_level", 0)))


def _plan_by_key(key: str) -> dict:
    plan = db.find_one("subscription_plans", {"key": (key or "").strip().lower()})
    if not plan:
        known = ", ".join(p.get("key", "") for p in _plans())
        raise HTTPException(404, f"unknown plan '{key}' — available plans: {known}")
    return plan


def _plan_for(sub: dict) -> dict:
    return (db.find_one("subscription_plans", {"id": sub.get("plan_id", "")})
            or db.find_one("subscription_plans", {"key": sub.get("plan_key", "free")})
            or _plan_by_key("free"))


def _plan_price(plan: dict, cycle: str) -> float:
    return round(float(plan.get("price_annual" if cycle == "annual" else "price_monthly", 0)), 2)


def _cycle_days(cycle: str) -> int:
    return YEAR_DAYS if cycle == "annual" else MONTH_DAYS


def _ensure_subscription(user: dict) -> dict:
    """Every user has a subscription — a Free one is created on first read."""
    sub = db.find_one("user_subscriptions", {"user_id": user["id"]})
    if sub:
        return sub
    free = _plan_by_key("free")
    now = core.now()
    return db.insert("user_subscriptions", {
        "user_id": user["id"],
        "plan_id": free["id"],
        "plan_key": free["key"],
        "status": "active",
        "billing_cycle": "monthly",
        "started_at": now,
        "current_period_start": now,
        "current_period_end": now + MONTH_DAYS * DAY,
        "cancel_at_period_end": False,
        "cancelled_at": None,
        "trial_ends_at": None,
        "trial_used": False,
        "seats": 1,
        "amount_usd": 0.0,
        "created_at": now,
    })


# ================================================================ usage computation

def _period_key(ts: int | None = None) -> str:
    return datetime.fromtimestamp(ts or core.now(), tz=timezone.utc).strftime("%Y-%m")


def _month_start(ts: int | None = None) -> int:
    moment = datetime.fromtimestamp(ts or core.now(), tz=timezone.utc)
    return int(moment.replace(day=1, hour=0, minute=0, second=0,
                              microsecond=0).timestamp())


def _as_timestamp(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    if isinstance(value, str) and value:
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0
    return 0


def _row_timestamp(row: dict) -> int:
    """Best-effort creation timestamp for a row owned by another feature module."""
    for key in ("created_at", "started_at", "queued_at", "timestamp", "finished_at",
                "completed_at", "updated_at"):
        ts = _as_timestamp(row.get(key))
        if ts:
            return ts
    return 0


def _build_minutes(row: dict) -> float:
    """Minutes of build time recorded on a deployment row, whatever unit it used."""
    for key, divisor in (("build_minutes", 1), ("duration_minutes", 1),
                         ("duration_ms", 60_000), ("build_ms", 60_000),
                         ("duration_seconds", 60), ("build_seconds", 60), ("duration", 60)):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return round(float(value) / divisor, 2)
    return 0.0


def _live_usage(user: dict) -> dict[str, float]:
    """Current-period usage measured from the real collections other modules write."""
    since = _month_start()
    projects = [p for p in core.visible_projects(user)
                if p.get("owner_id") == user["id"]] or core.visible_projects(user)
    project_ids = {p["id"] for p in projects}

    deployments = [d for d in db.find("deployments", limit=100_000)
                   if d.get("project_id") in project_ids]
    this_month = [d for d in deployments if _row_timestamp(d) >= since]

    seats = {user["id"]}
    for member in db.find("project_members", limit=5000):
        if member.get("project_id") in project_ids and member.get("user_id"):
            seats.add(member["user_id"])

    bandwidth = 0.0
    for record in db.find("cost_records", limit=10_000):
        if record.get("project_id") in project_ids:
            for key in ("bandwidth_gb", "egress_gb"):
                value = record.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    bandwidth += float(value)
    if not bandwidth:
        bandwidth = round(len(this_month) * 2.5, 2)  # 2.5 GB egress per deploy, estimated

    return {
        "deployments_per_month": float(len(this_month)),
        "projects": float(len(project_ids)),
        "seats": float(len(seats)),
        "build_minutes": round(sum(_build_minutes(d) for d in this_month), 2),
        # storage is an estimate: artefacts per project plus per retained deployment
        "storage_gb": round(len(project_ids) * 0.4 + len(deployments) * 0.05, 2),
        "bandwidth_gb": round(bandwidth, 2),
    }


def _usage_report(user: dict, sub: dict | None = None, persist: bool = True) -> list[dict]:
    """Usage vs plan limits for the current period.

    The stored `usage_records` row acts as a floor: it carries the workspace's recorded
    position for the period (including the seeded snapshot) so a freshly booted demo shows
    a realistic mid-month bar instead of zeroes, while live counts push it up from there.
    """
    sub = sub or _ensure_subscription(user)
    plan = _plan_for(sub)
    limits = plan.get("usage_limits") or {}
    period = _period_key()
    live = _live_usage(user)
    report: list[dict] = []

    for metric in USAGE_METRICS:
        limit = float(limits.get(metric, 0) or 0)
        recorded = db.find_one("usage_records", {"user_id": user["id"], "period": period,
                                                 "metric": metric})
        baseline = float((recorded or {}).get("used", 0) or 0)
        used = round(max(live.get(metric, 0.0), baseline), 2)
        percent = 0 if limit <= 0 else round(min(999, used / limit * 100), 1)
        row = {
            "metric": metric,
            "label": METRIC_LABELS.get(metric, metric),
            "used": used,
            "limit": limit,
            "unlimited": limit <= 0,
            "percent": percent,
            "over": bool(limit > 0 and used > limit),
            "warning": bool(limit > 0 and used >= limit * WARN_THRESHOLD),
            "period": period,
        }
        report.append(row)
        if persist:
            if recorded:
                db.update("usage_records", {"id": recorded["id"]},
                          {"used": used, "limit": limit, "updated_at": core.now()})
            else:
                db.insert("usage_records", {"user_id": user["id"], "period": period,
                                            "metric": metric, "used": used, "limit": limit,
                                            "updated_at": core.now()})
    return report


# ================================================================ proration

def _proration(sub: dict, current_plan: dict, new_plan: dict, cycle: str,
               at: int | None = None) -> dict:
    """Honest pro-rata arithmetic for a mid-period plan change.

    The unused slice of what the customer already paid is credited, the same slice of the
    new plan is charged, and only the difference is captured.
    """
    at = at or core.now()
    start = int(sub.get("current_period_start") or at)
    end = int(sub.get("current_period_end") or (at + MONTH_DAYS * DAY))
    total_days = max(1.0, (end - start) / DAY)
    remaining_days = max(0.0, min(total_days, (end - at) / DAY))
    fraction = remaining_days / total_days

    current_cycle = sub.get("billing_cycle", "monthly")
    paid_for_period = float(sub.get("amount_usd", 0) or 0) or _plan_price(current_plan,
                                                                         current_cycle)
    new_period_price = _plan_price(new_plan, cycle)

    credit = round(paid_for_period * fraction, 2)
    remainder_cost = round(new_period_price * fraction, 2)
    charge_usd = round(max(0.0, remainder_cost - credit), 2)

    if cycle != current_cycle:
        # switching monthly <-> annual restarts the billing period today
        new_period_end = at + _cycle_days(cycle) * DAY
        charge_usd = round(max(0.0, new_period_price - credit), 2)
    else:
        new_period_end = end

    return {
        "credit_usd": credit,
        "charge_usd": charge_usd,
        "remainder_cost_usd": remainder_cost,
        "effective_immediately": True,
        "proration_days": int(round(remaining_days)),
        "period_days": int(round(total_days)),
        "new_period_end": new_period_end,
        "new_period_end_iso": core.iso(new_period_end),
        "new_plan_price_usd": new_period_price,
        "billing_cycle": cycle,
    }


def _next_invoice_number() -> str:
    year = datetime.fromtimestamp(core.now(), tz=timezone.utc).year
    return f"CL-{year}-{db.count('invoices') + 1:04d}"


def _write_invoice(user: dict, *, amount: float, lines: list[dict], period_start: int,
                   period_end: int, status: str = "paid") -> dict:
    now = core.now()
    return db.insert("invoices", {
        "user_id": user["id"],
        "number": _next_invoice_number(),
        "amount_usd": round(float(amount), 2),
        "status": status,
        "period_start": period_start,
        "period_end": period_end,
        "issued_at": now,
        "paid_at": now if status == "paid" else None,
        "lines": lines,
        "created_at": now,
    })


def _default_payment_method(user_id: str) -> dict | None:
    rows = db.find("payment_methods", {"user_id": user_id}, sort=("created_at", -1), limit=50)
    for row in rows:
        if row.get("is_default"):
            return row
    return rows[0] if rows else None


def _plan_summary(plan: dict) -> dict:
    return {"id": plan.get("id"), "key": plan.get("key"), "name": plan.get("name"),
            "price_monthly": plan.get("price_monthly"),
            "price_annual": plan.get("price_annual"),
            "tier_level": plan.get("tier_level")}


# ================================================================ plan catalogue

@router.get("/api/subscriptions/plans")
def list_plans():
    """Plan catalogue plus a comparison matrix the pricing table renders row by row."""
    plans = _plans()
    keys = [p["key"] for p in plans]

    def row(key: str, label: str, fmt: str, getter) -> dict:
        return {"key": key, "label": label, "format": fmt,
                "values": {p["key"]: getter(p) for p in plans}}

    rows = [
        row("price_monthly", "Monthly price", "currency",
            lambda p: p.get("price_monthly", 0)),
        row("price_annual", "Annual price", "currency", lambda p: p.get("price_annual", 0)),
    ]
    for metric in USAGE_METRICS:
        rows.append(row(metric, METRIC_LABELS.get(metric, metric), "limit",
                        lambda p, m=metric: (p.get("usage_limits") or {}).get(m, 0)))
    rows.append(row("support_level", "Support", "text", lambda p: p.get("support_level", "")))
    rows.append(row("trial_days", "Free trial", "days", lambda p: p.get("trial_days", 0)))

    all_features: list[str] = []
    for plan in plans:
        for feature in plan.get("features", []):
            if feature not in all_features:
                all_features.append(feature)
    feature_rows = [{"key": f"feature:{feature}", "label": feature, "format": "boolean",
                     "values": {p["key"]: feature in (p.get("features") or [])
                                for p in plans}}
                    for feature in all_features]

    return {
        "plans": plans,
        "comparison": {
            "plan_keys": keys,
            "plans": [_plan_summary(p) for p in plans],
            "rows": rows,
            "features": feature_rows,
            "legend": {"0": "Unlimited"},
        },
    }


# ================================================================ the caller's subscription

def _subscription_payload(user: dict) -> dict:
    sub = _ensure_subscription(user)
    plan = _plan_for(sub)
    usage = _usage_report(user, sub)
    plans = _plans()
    level = int(plan.get("tier_level", 0))
    method = _default_payment_method(user["id"])
    invoices = db.find("invoices", {"user_id": user["id"]}, sort=("issued_at", -1), limit=5)

    return {
        "subscription": sub,
        "plan": plan,
        "usage": usage,
        "warnings": [u for u in usage if u["warning"]],
        "next_renewal": core.iso(int(sub.get("current_period_end") or core.now())),
        "next_renewal_ts": int(sub.get("current_period_end") or core.now()),
        "next_amount_usd": _plan_price(plan, sub.get("billing_cycle", "monthly")),
        "payment_method": ({**method, "token": method.get("token", "")} if method else None),
        "invoices": invoices,
        "can_upgrade_to": [_plan_summary(p) for p in plans
                           if int(p.get("tier_level", 0)) > level],
        "can_downgrade_to": [_plan_summary(p) for p in plans
                             if int(p.get("tier_level", 0)) < level],
        "trial_available": not bool(sub.get("trial_used")),
    }


@router.get("/api/subscriptions/user")
def my_subscription(user: dict = Depends(require_user)):
    """Everything the billing screen needs — never empty, a Free plan is created on read."""
    return _subscription_payload(user)


@router.get("/api/subscriptions/me")
def my_subscription_alias(user: dict = Depends(require_user)):
    """Alias of /api/subscriptions/user."""
    return _subscription_payload(user)


@router.get("/api/subscriptions/usage")
def my_usage(user: dict = Depends(require_user)):
    """Current-period usage computed from real deployments, projects and members."""
    sub = _ensure_subscription(user)
    plan = _plan_for(sub)
    usage = _usage_report(user, sub)
    warnings = []
    for row in usage:
        if row["over"]:
            warnings.append({
                "metric": row["metric"], "severity": "error", "percent": row["percent"],
                "message": f"{row['label']} is over the {plan.get('name')} limit "
                           f"({row['used']:g} of {row['limit']:g}) — upgrade to keep "
                           f"shipping.",
            })
        elif row["warning"]:
            warnings.append({
                "metric": row["metric"], "severity": "warning", "percent": row["percent"],
                "message": f"{row['label']} is at {row['percent']}% of your "
                           f"{plan.get('name')} limit.",
            })
    return {
        "period": _period_key(),
        "period_start": _month_start(),
        "plan": _plan_summary(plan),
        "usage": usage,
        "warnings": warnings,
        "updated_at": core.iso(),
    }


# ================================================================ plan changes

def _change_plan(user: dict, body: PlanChangeIn, direction: str, request: Request) -> dict:
    sub = _ensure_subscription(user)
    current_plan = _plan_for(sub)
    new_plan = _plan_by_key(body.plan_key)
    cycle = (body.billing_cycle or sub.get("billing_cycle") or "monthly").strip().lower()
    if cycle not in BILLING_CYCLES:
        raise HTTPException(422, f"unknown billing_cycle '{cycle}' — choose monthly or annual")

    current_level = int(current_plan.get("tier_level", 0))
    new_level = int(new_plan.get("tier_level", 0))
    if new_level == current_level:
        raise HTTPException(422, f"you are already on the {current_plan.get('name')} plan")
    if direction == "upgrade" and new_level < current_level:
        raise HTTPException(422, f"{new_plan.get('name')} is below your current "
                                 f"{current_plan.get('name')} plan — use "
                                 f"/api/subscriptions/downgrade instead")
    if direction == "downgrade" and new_level > current_level:
        raise HTTPException(422, f"{new_plan.get('name')} is above your current "
                                 f"{current_plan.get('name')} plan — use "
                                 f"/api/subscriptions/upgrade instead")

    now = core.now()
    breakdown = _proration(sub, current_plan, new_plan, cycle, at=now)
    period_start = int(sub.get("current_period_start") or now)
    if breakdown["new_period_end"] != int(sub.get("current_period_end") or 0):
        period_start = now

    lines = [{
        "description": f"{new_plan.get('name')} ({cycle}) — {breakdown['proration_days']} "
                       f"day(s) prorated",
        "amount_usd": breakdown["remainder_cost_usd"],
    }]
    if breakdown["credit_usd"]:
        lines.append({
            "description": f"Credit for unused {current_plan.get('name')} time",
            "amount_usd": -breakdown["credit_usd"],
        })

    payment = charge(user["id"], breakdown["charge_usd"],
                     f"{direction} to {new_plan.get('name')}")
    invoice = _write_invoice(user, amount=breakdown["charge_usd"], lines=lines,
                             period_start=period_start,
                             period_end=breakdown["new_period_end"])

    db.update("user_subscriptions", {"id": sub["id"]}, {
        "plan_id": new_plan["id"],
        "plan_key": new_plan["key"],
        "status": "active",
        "billing_cycle": cycle,
        "current_period_start": period_start,
        "current_period_end": breakdown["new_period_end"],
        "cancel_at_period_end": False,
        "cancelled_at": None,
        "amount_usd": breakdown["new_plan_price_usd"],
        "updated_at": now,
    })
    core.audit(f"subscription.{direction}d", user=user, resource_type="subscription",
               resource_id=sub["id"],
               changes={"from": current_plan.get("key"), "to": new_plan.get("key"),
                        "billing_cycle": cycle, "charge_usd": breakdown["charge_usd"],
                        "credit_usd": breakdown["credit_usd"]},
               category="billing", request=request)
    core.notify(user["id"], type="billing",
                severity="success" if direction == "upgrade" else "info",
                title=f"You are now on {new_plan.get('name')}",
                message=(f"${breakdown['charge_usd']:.2f} charged today after a "
                         f"${breakdown['credit_usd']:.2f} credit for unused "
                         f"{current_plan.get('name')} time."),
                meta={"plan_key": new_plan["key"], "invoice_id": invoice["id"]})

    return {
        "subscription": db.find_one("user_subscriptions", {"id": sub["id"]}),
        "plan": new_plan,
        "previous_plan": _plan_summary(current_plan),
        "proration": breakdown,
        "invoice": invoice,
        "payment": payment,
    }


@router.post("/api/subscriptions/upgrade")
def upgrade(body: PlanChangeIn, request: Request, user: dict = Depends(require_user)):
    """Move up a tier with pro-rata billing, an invoice and a mock capture."""
    return _change_plan(user, body, "upgrade", request)


@router.post("/api/subscriptions/downgrade")
def downgrade(body: PlanChangeIn, request: Request, user: dict = Depends(require_user)):
    """Move down a tier. The unused portion of the old plan is credited on the invoice."""
    return _change_plan(user, body, "downgrade", request)


@router.post("/api/subscriptions/start-trial")
def start_trial(body: TrialIn, request: Request, user: dict = Depends(require_user)):
    sub = _ensure_subscription(user)
    plan = _plan_by_key(body.plan_key)
    trial_days = int(plan.get("trial_days", 0) or 0)
    if trial_days <= 0:
        raise HTTPException(422, f"the {plan.get('name')} plan does not offer a free trial")
    if sub.get("trial_used") or sub.get("status") == "trialing":
        raise HTTPException(409, "this account has already used its free trial")

    now = core.now()
    ends = now + trial_days * DAY
    db.update("user_subscriptions", {"id": sub["id"]}, {
        "plan_id": plan["id"],
        "plan_key": plan["key"],
        "status": "trialing",
        "trial_ends_at": ends,
        "trial_used": True,
        "current_period_start": now,
        "current_period_end": ends,
        "cancel_at_period_end": False,
        "cancelled_at": None,
        "amount_usd": 0.0,
        "updated_at": now,
    })
    core.audit("subscription.trial_started", user=user, resource_type="subscription",
               resource_id=sub["id"], changes={"plan": plan["key"], "days": trial_days},
               category="billing", request=request)
    core.notify(user["id"], type="billing", severity="success",
                title=f"{trial_days}-day {plan.get('name')} trial started",
                message=f"No card required. Your trial ends {core.iso(ends)[:10]}.",
                meta={"plan_key": plan["key"], "trial_ends_at": ends})
    return {"subscription": db.find_one("user_subscriptions", {"id": sub["id"]}),
            "plan": plan, "trial_ends_at": core.iso(ends), "trial_days": trial_days}


@router.post("/api/subscriptions/cancel")
def cancel(body: CancelIn, request: Request, user: dict = Depends(require_user)):
    """Cancel at period end — access is kept until the customer has used what they paid."""
    sub = _ensure_subscription(user)
    plan = _plan_for(sub)
    if sub.get("cancel_at_period_end"):
        raise HTTPException(409, "this subscription is already scheduled to cancel")

    now = core.now()
    ends = int(sub.get("current_period_end") or now)
    db.update("user_subscriptions", {"id": sub["id"]},
              {"cancel_at_period_end": True, "cancelled_at": now, "updated_at": now})
    feedback = db.insert("cancellation_feedback", {
        "user_id": user["id"],
        "subscription_id": sub["id"],
        "plan_key": sub.get("plan_key", ""),
        "reason": body.reason.strip(),
        "feedback": body.feedback.strip(),
        "created_at": now,
    })
    core.audit("subscription.cancelled", user=user, resource_type="subscription",
               resource_id=sub["id"],
               changes={"plan": sub.get("plan_key"), "reason": body.reason.strip(),
                        "effective_at": ends},
               category="billing", request=request)
    core.notify(user["id"], type="billing", severity="warning",
                title=f"{plan.get('name')} cancels on {core.iso(ends)[:10]}",
                message="You keep every feature until then — reactivate any time with one "
                        "click and nothing changes.",
                meta={"subscription_id": sub["id"], "effective_at": ends,
                      "reactivate_url": "/api/subscriptions/reactivate"})
    return {
        "subscription": db.find_one("user_subscriptions", {"id": sub["id"]}),
        "effective_at": core.iso(ends),
        "feedback_id": feedback["id"],
        "retention": {
            "message": f"Your {plan.get('name')} features stay on until "
                       f"{core.iso(ends)[:10]}.",
            "reactivate_url": "/api/subscriptions/reactivate",
            "downgrade_instead": [_plan_summary(p) for p in _plans()
                                  if int(p.get("tier_level", 0))
                                  < int(plan.get("tier_level", 0))],
        },
    }


@router.post("/api/subscriptions/reactivate")
def reactivate(request: Request, user: dict = Depends(require_user)):
    """One-click renewal — clears a pending cancellation or restarts a lapsed period."""
    sub = _ensure_subscription(user)
    plan = _plan_for(sub)
    now = core.now()
    changes: dict = {"cancel_at_period_end": False, "cancelled_at": None,
                     "status": "active", "updated_at": now}
    if int(sub.get("current_period_end") or 0) <= now:
        changes["current_period_start"] = now
        changes["current_period_end"] = now + _cycle_days(
            sub.get("billing_cycle", "monthly")) * DAY
        changes["amount_usd"] = _plan_price(plan, sub.get("billing_cycle", "monthly"))
    db.update("user_subscriptions", {"id": sub["id"]}, changes)
    core.audit("subscription.reactivated", user=user, resource_type="subscription",
               resource_id=sub["id"], changes={"plan": sub.get("plan_key")},
               category="billing", request=request)
    core.notify(user["id"], type="billing", severity="success",
                title=f"{plan.get('name')} reactivated",
                message="Nothing was interrupted — your plan renews as normal.",
                meta={"subscription_id": sub["id"]})
    return {"subscription": db.find_one("user_subscriptions", {"id": sub["id"]}),
            "plan": plan}


# ================================================================ payment methods

def _public_method(row: dict) -> dict:
    """Only the tokenised reference and display digits ever leave the API."""
    return {
        "id": row["id"], "user_id": row.get("user_id", ""),
        "brand": row.get("brand", "visa"), "last4": row.get("last4", "0000"),
        "exp_month": row.get("exp_month", 12), "exp_year": row.get("exp_year", 2030),
        "is_default": bool(row.get("is_default")), "token": row.get("token", ""),
        "display": f"{str(row.get('brand', 'card')).title()} •••• {row.get('last4', '0000')}",
        "created_at": row.get("created_at", 0),
    }


@router.get("/api/payment-methods")
def list_payment_methods(user: dict = Depends(require_user)):
    rows = db.find("payment_methods", {"user_id": user["id"]},
                   sort=("created_at", -1), limit=50)
    return [_public_method(r) for r in rows]


@router.post("/api/payment-methods")
def add_payment_method(body: PaymentMethodIn, request: Request,
                       user: dict = Depends(require_user)):
    """Store a tokenised card reference. Raw PANs are rejected before anything is written."""
    _reject_raw_card(body.model_dump())
    last4 = re.sub(r"\D", "", body.last4 or "")[-4:] or "4242"
    brand = (body.brand or "visa").strip().lower()
    token = body.token.strip() or create_token(brand, last4, body.exp_month, body.exp_year)
    if not token.startswith("tok_"):
        raise HTTPException(422, "send a payment token, not raw card details")

    existing = db.find("payment_methods", {"user_id": user["id"]}, limit=50)
    make_default = bool(body.is_default) or not existing
    if make_default:
        db.update("payment_methods", {"user_id": user["id"]}, {"is_default": False})

    row = db.insert("payment_methods", {
        "user_id": user["id"], "brand": brand, "last4": last4,
        "exp_month": int(body.exp_month), "exp_year": int(body.exp_year),
        "is_default": make_default, "token": token, "created_at": core.now(),
    })
    core.audit("payment_method.added", user=user, resource_type="payment_method",
               resource_id=row["id"], changes={"brand": brand, "last4": last4},
               category="billing", request=request)
    return _public_method(row)


@router.delete("/api/payment-methods/{method_id}")
def delete_payment_method(method_id: str, request: Request,
                          user: dict = Depends(require_user)):
    row = db.find_one("payment_methods", {"id": method_id})
    if not row or row.get("user_id") != user["id"]:
        raise HTTPException(404, "payment method not found")
    db.delete("payment_methods", {"id": method_id})
    remaining = db.find("payment_methods", {"user_id": user["id"]},
                        sort=("created_at", -1), limit=50)
    if row.get("is_default") and remaining:
        db.update("payment_methods", {"id": remaining[0]["id"]}, {"is_default": True})
    core.audit("payment_method.removed", user=user, resource_type="payment_method",
               resource_id=method_id, changes={"last4": row.get("last4", "")},
               category="billing", request=request)
    return {"deleted": method_id, "default_moved_to": remaining[0]["id"] if
            (row.get("is_default") and remaining) else None}


@router.post("/api/payment-methods/{method_id}/default")
def make_default_payment_method(method_id: str, request: Request,
                                user: dict = Depends(require_user)):
    row = db.find_one("payment_methods", {"id": method_id})
    if not row or row.get("user_id") != user["id"]:
        raise HTTPException(404, "payment method not found")
    db.update("payment_methods", {"user_id": user["id"]}, {"is_default": False})
    db.update("payment_methods", {"id": method_id}, {"is_default": True})
    core.audit("payment_method.default_changed", user=user, resource_type="payment_method",
               resource_id=method_id, changes={"last4": row.get("last4", "")},
               category="billing", request=request)
    return _public_method(db.find_one("payment_methods", {"id": method_id}) or row)


# ================================================================ invoices

@router.get("/api/invoices")
def list_invoices(page: int = 1, page_size: int = 25, user: dict = Depends(require_user)):
    rows = db.find("invoices", {"user_id": user["id"]}, sort=("issued_at", -1), limit=500)
    payload = core.paginate(rows, page, page_size)
    payload["total_paid_usd"] = round(sum(float(r.get("amount_usd", 0)) for r in rows
                                          if r.get("status") == "paid"), 2)
    return payload


@router.get("/api/invoices/{invoice_id}")
def get_invoice(invoice_id: str, user: dict = Depends(require_user)):
    row = db.find_one("invoices", {"id": invoice_id})
    if not row or (row.get("user_id") != user["id"] and not core.is_platform_admin(user)):
        raise HTTPException(404, "invoice not found")
    return {**row, "issued_at_iso": core.iso(int(row.get("issued_at") or core.now())),
            "receipt_url": f"https://billing.cloudlaunch.dev/invoices/{row['id']}"}


# ================================================================ billing notifications

@router.post("/api/subscriptions/notifications/check")
def check_billing_notifications(user: dict = Depends(require_user)):
    """Emit renewal and usage alerts at most once per period (safe to call repeatedly)."""
    sub = _ensure_subscription(user)
    plan = _plan_for(sub)
    period = _period_key()
    now = core.now()
    emitted: list[dict] = []

    def once(kind: str, *, severity: str, title: str, message: str, meta: dict) -> None:
        marker = {"user_id": user["id"], "kind": kind, "period": period}
        if db.find_one("billing_notification_marks", marker):
            return
        db.insert("billing_notification_marks", {**marker, "created_at": now})
        core.notify(user["id"], type="billing", severity=severity, title=title,
                    message=message, meta=meta)
        emitted.append({"kind": kind, "severity": severity, "title": title,
                        "message": message})

    ends = int(sub.get("current_period_end") or 0)
    days_left = (ends - now) / DAY
    if 0 <= days_left <= 7 and sub.get("status") in ("active", "trialing"):
        amount = _plan_price(plan, sub.get("billing_cycle", "monthly"))
        kind = "trial_ending" if sub.get("status") == "trialing" else "renewal"
        once(kind, severity="info",
             title=(f"{plan.get('name')} renews in {int(days_left)} day(s)"
                    if kind == "renewal"
                    else f"Your trial ends in {int(days_left)} day(s)"),
             message=f"${amount:.2f} will be billed on {core.iso(ends)[:10]}.",
             meta={"subscription_id": sub["id"], "amount_usd": amount, "renews_at": ends})

    for row in _usage_report(user, sub):
        if row["over"]:
            once(f"usage_over:{row['metric']}", severity="error",
                 title=f"{row['label']} limit reached",
                 message=f"You have used {row['used']:g} of {row['limit']:g} on "
                         f"{plan.get('name')}. Upgrade to keep shipping.",
                 meta={"metric": row["metric"], "percent": row["percent"]})
        elif row["warning"]:
            once(f"usage_80:{row['metric']}", severity="warning",
                 title=f"{row['label']} at {row['percent']}%",
                 message=f"You have used {row['used']:g} of your {row['limit']:g} "
                         f"{plan.get('name')} allowance this period.",
                 meta={"metric": row["metric"], "percent": row["percent"]})

    return {"period": period, "emitted": emitted, "count": len(emitted),
            "checked_at": core.iso()}


# ================================================================ seed data

PLANS = [
    {
        "id": "plan-free", "key": "free", "name": "Free", "price_monthly": 0,
        "price_annual": 0, "tier_level": 0, "support_level": "Community",
        "highlighted": False, "trial_days": 0,
        "description": "Everything you need to ship a side project this weekend.",
        "usage_limits": {"deployments_per_month": 30, "projects": 1, "seats": 1,
                         "build_minutes": 200, "storage_gb": 1, "bandwidth_gb": 10},
        "features": ["1 developer seat", "30 deploys / month", "Email + password and OAuth",
                     "Preview environments", "Community Discord support"],
    },
    {
        "id": "plan-indie", "key": "indie", "name": "Indie", "price_monthly": 5,
        "price_annual": 50, "tier_level": 1, "support_level": "Email (48h)",
        "highlighted": True, "trial_days": 14,
        "description": "The plan a solo developer with paying users actually needs.",
        "usage_limits": {"deployments_per_month": 300, "projects": 5, "seats": 3,
                         "build_minutes": 1000, "storage_gb": 10, "bandwidth_gb": 100},
        "features": ["3 seats", "300 deploys / month", "Custom domains + free TLS",
                     "Magic link sign-in", "Deployment rollbacks", "Email support in 48h"],
    },
    {
        "id": "plan-studio", "key": "studio", "name": "Studio", "price_monthly": 19,
        "price_annual": 190, "tier_level": 2, "support_level": "Priority email (12h)",
        "highlighted": False, "trial_days": 14,
        "description": "For small studios running client work across several projects.",
        "usage_limits": {"deployments_per_month": 1500, "projects": 20, "seats": 10,
                         "build_minutes": 5000, "storage_gb": 50, "bandwidth_gb": 500},
        "features": ["10 seats", "1,500 deploys / month", "Role-based access control",
                     "Audit log export", "API keys + IDE plugins",
                     "Priority email in 12h"],
    },
    {
        "id": "plan-scale", "key": "scale", "name": "Scale", "price_monthly": 49,
        "price_annual": 490, "tier_level": 3, "support_level": "Slack channel (2h)",
        "highlighted": False, "trial_days": 0,
        "description": "Unlimited seats and deploys with SSO and an uptime SLA.",
        "usage_limits": {"deployments_per_month": 0, "projects": 0, "seats": 0,
                         "build_minutes": 20000, "storage_gb": 250, "bandwidth_gb": 2000},
        "features": ["Unlimited seats and deploys", "Okta + Azure AD SSO",
                     "SCIM provisioning", "99.95% uptime SLA with credits",
                     "Shared Slack channel in 2h"],
    },
]

# Mid-period snapshot for the demo workspace — build_minutes is deliberately past 80%.
SEED_USAGE = {
    "deployments_per_month": 168,
    "projects": 3,
    "seats": 4,
    "build_minutes": 870,
    "storage_gb": 4.2,
    "bandwidth_gb": 46.0,
}


def _seed_plans() -> None:
    for spec in PLANS:
        if db.find_one("subscription_plans", {"id": spec["id"]}):
            continue
        db.insert("subscription_plans", {**spec, "currency": "USD",
                                         "created_at": core.now()})


def _seed_demo_billing() -> None:
    demo = core.demo_user()
    if not demo or db.find_one("user_subscriptions", {"user_id": demo["id"]}):
        return
    indie = db.find_one("subscription_plans", {"key": "indie"})
    if not indie:
        return
    now = core.now()
    period_start = now - 12 * DAY   # mid-period: 12 days in, 18 to go
    period_end = period_start + MONTH_DAYS * DAY

    db.insert("user_subscriptions", {
        "id": "sub-demo",
        "user_id": demo["id"],
        "plan_id": indie["id"],
        "plan_key": "indie",
        "status": "active",
        "billing_cycle": "monthly",
        "started_at": now - 97 * DAY,
        "current_period_start": period_start,
        "current_period_end": period_end,
        "cancel_at_period_end": False,
        "cancelled_at": None,
        "trial_ends_at": None,
        "trial_used": True,
        "seats": 4,
        "amount_usd": 5.0,
        "created_at": now - 97 * DAY,
    })

    limits = indie.get("usage_limits") or {}
    period = _period_key()
    for metric, used in SEED_USAGE.items():
        if db.find_one("usage_records", {"user_id": demo["id"], "period": period,
                                         "metric": metric}):
            continue
        db.insert("usage_records", {
            "user_id": demo["id"], "period": period, "metric": metric, "used": used,
            "limit": float(limits.get(metric, 0) or 0), "updated_at": now,
        })

    if not db.find_one("payment_methods", {"user_id": demo["id"]}):
        db.insert("payment_methods", {
            "id": "pm-demo-visa", "user_id": demo["id"], "brand": "visa", "last4": "4242",
            "exp_month": 11, "exp_year": 2029, "is_default": True,
            "token": create_token("visa", "4242", 11, 2029),
            "created_at": now - 97 * DAY,
        })

    for index in range(3, 0, -1):
        start = period_start - index * MONTH_DAYS * DAY
        end = start + MONTH_DAYS * DAY
        db.insert("invoices", {
            "id": f"inv-demo-{4 - index:02d}",
            "user_id": demo["id"],
            "number": f"CL-2026-{4 - index:04d}",
            "amount_usd": 5.0,
            "status": "paid",
            "period_start": start,
            "period_end": end,
            "issued_at": start,
            "paid_at": start + 120,
            "lines": [{"description": "Indie plan — monthly", "amount_usd": 5.0}],
            "created_at": start,
        })


def seed() -> None:
    """Idempotent boot seeding — the plan catalogue plus the demo user's billing state."""
    _seed_plans()
    _seed_demo_billing()
