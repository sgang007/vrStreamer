"""Developer onboarding hub — wizard, tutorials, docs, coaching, community, notifications.

This module owns everything a new indie developer touches before (and around) their first
deploy: the guided setup wizard, the tutorial library, the searchable/context-sensitive
documentation, paid coaching sessions, the community (chat + forum + moderation) and the
notification centre every other feature writes into via `core.notify`.

Collections owned here
    onboarding_sessions      {id, user_id, skill_level, project_type, goals, progress_step,
                              total_steps, completed_steps, answers, recommended_track,
                              started_at, completed_at, status}
    onboarding_step_data     {id, session_id, user_id, step_key, data, created_at, updated_at}
    tutorials                {id, title, slug, summary, level, duration_minutes, track,
                              steps, tags, order}
    tutorial_progress        {id, user_id, tutorial_id, completed_steps, completed, updated_at}
    docs                     {id, slug, title, category, tags, topic, summary, content,
                              related, updated_at}
    coaches                  {id, name, title, bio, avatar, specialties, hourly_rate_usd,
                              rating, timezone, languages}
    coaching_sessions        {id, user_id, coach_id, coach_name, topic, scheduled_time,
                              duration_minutes, status, payment_status, amount_usd, notes,
                              meeting_url, reminder_sent, created_at}
    reminders                {id, user_id, session_id, type, send_at, sent}
    chat_channels            {id, key, name, topic, description, member_count}
    chat_messages            {id, channel_id, user_id, author_name, content, timestamp,
                              edited, flagged, pinned}
    forum_threads            {id, channel_id, title, body, author_id, author_name, tags,
                              replies_count, views, solved, pinned, created_at, updated_at}
    forum_replies            {id, thread_id, author_id, author_name, body, is_answer,
                              created_at}
    moderation_flags         {id, target_type, target_id, reporter_id, reason, status,
                              moderator_id, resolved_at, created_at}
    notification_preferences {id, user_id, email, in_app, digest, types, updated_at}

`notifications` itself is declared in app.core (every feature writes to it) — this module is
its read/manage surface.

Payments are a MOCK adapter (`charge` / `refund` below): no Stripe, no network, ever.
"""

from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import (APIRouter, Depends, HTTPException, Query, Request, WebSocket,
                     WebSocketDisconnect)
from pydantic import BaseModel, Field

from app import core, db
from app.auth import SECRET_KEY, require_user

router = APIRouter(tags=["onboarding"])


# ================================================================ wizard catalogue

# The frontend renders every wizard form straight from this catalogue — adding a step here
# is the only change needed to grow the wizard.
STEP_CATALOGUE = [
    {
        "key": "connect_git",
        "title": "Connect your Git repository",
        "description": "Point CloudLaunch at the repo and branch we should build from.",
        "order": 1,
        "fields": [
            {"name": "provider", "label": "Provider", "type": "select",
             "options": ["github", "gitlab", "bitbucket"], "required": True},
            {"name": "repo_url", "label": "Repository URL", "type": "text", "required": True,
             "placeholder": "https://github.com/you/your-app"},
            {"name": "branch", "label": "Branch to deploy", "type": "text", "required": True,
             "placeholder": "main"},
            {"name": "auto_deploy", "label": "Deploy on every push", "type": "boolean",
             "required": False},
        ],
    },
    {
        "key": "deployment_target",
        "title": "Choose a deployment target",
        "description": "Pick the cloud region and service shape that fits your app.",
        "order": 2,
        "fields": [
            {"name": "region", "label": "Region", "type": "select",
             "options": ["us-east-1", "us-west-2", "eu-west-1", "eu-central-1",
                         "ap-south-1", "ap-southeast-2"], "required": True},
            {"name": "service", "label": "Service type", "type": "select",
             "options": ["container", "static", "worker", "serverless"], "required": True},
            {"name": "instance_size", "label": "Instance size", "type": "select",
             "options": ["nano", "small", "medium", "large"], "required": False},
        ],
    },
    {
        "key": "environment_config",
        "title": "Configure your environment",
        "description": "Set the runtime, build and start commands plus your first variables.",
        "order": 3,
        "fields": [
            {"name": "runtime", "label": "Runtime", "type": "select",
             "options": ["node-20", "node-22", "python-3.11", "python-3.12", "go-1.22",
                         "ruby-3.3", "custom"], "required": True},
            {"name": "build_command", "label": "Build command", "type": "text",
             "required": False, "placeholder": "npm run build"},
            {"name": "start_command", "label": "Start command", "type": "text",
             "required": True, "placeholder": "npm start"},
            {"name": "env_vars", "label": "Environment variables", "type": "keyvalue",
             "required": False},
        ],
    },
    {
        "key": "choose_plan",
        "title": "Pick a plan",
        "description": "Start free and upgrade when you outgrow the included build minutes.",
        "order": 4,
        "fields": [
            {"name": "plan", "label": "Plan", "type": "select",
             "options": ["free", "indie", "studio", "scale"], "required": True},
            {"name": "billing_cycle", "label": "Billing cycle", "type": "select",
             "options": ["monthly", "annual"], "required": False},
        ],
    },
    {
        "key": "invite_team",
        "title": "Invite your team",
        "description": "Optional — add collaborators now or skip and do it later.",
        "order": 5,
        "fields": [
            {"name": "emails", "label": "Teammate emails", "type": "list", "required": False,
             "placeholder": "maya@example.com"},
            {"name": "role", "label": "Default role", "type": "select",
             "options": ["viewer", "deployer", "admin"], "required": False},
            {"name": "skipped", "label": "Skip for now", "type": "boolean", "required": False},
        ],
    },
]

STEP_KEYS = [s["key"] for s in STEP_CATALOGUE]
TOTAL_STEPS = len(STEP_CATALOGUE)

SKILL_LEVELS = ("beginner", "intermediate", "advanced")
TRACKS = {
    "foundations": "Ship your very first deployment with the guardrails on.",
    "shipping": "Get comfortable with environments, rollbacks and CI-style workflows.",
    "scale": "Cost, security and reliability for apps that already have users.",
}


# ================================================================ pydantic bodies

class QuestionnaireIn(BaseModel):
    skill_level: str = "beginner"
    project_type: str = "web_app"
    goals: list[str] = Field(default_factory=list)
    experience_years: float | None = None
    primary_language: str = ""


class StepIn(BaseModel):
    step_key: str
    data: dict = Field(default_factory=dict)


class TutorialProgressIn(BaseModel):
    step_index: int = 0
    completed: bool | None = None


class BookIn(BaseModel):
    coach_id: str
    scheduled_time: str
    duration_minutes: int = 60
    topic: str = ""
    payment_method: str = "card"
    notes: str = ""


class ChatMessageIn(BaseModel):
    content: str


class FlagIn(BaseModel):
    reason: str = ""


class ModerateIn(BaseModel):
    target_type: str
    target_id: str
    action: str
    reason: str = ""


class ThreadIn(BaseModel):
    channel_id: str
    title: str
    body: str = ""
    tags: list[str] = Field(default_factory=list)


class ReplyIn(BaseModel):
    body: str


class NotificationIn(BaseModel):
    user_id: str = ""
    type: str = "system"
    title: str
    message: str = ""
    severity: str = "info"
    meta: dict = Field(default_factory=dict)


class NotificationPatchIn(BaseModel):
    read: bool = True


class NotificationPrefsIn(BaseModel):
    email: bool | None = None
    in_app: bool | None = None
    digest: str | None = None
    types: dict | None = None


# ================================================================ shared helpers

def _parse_ts(value) -> int | None:
    """Accept epoch seconds or an ISO-8601 string (with or without a trailing Z)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _seed_collection(collection: str, rows: list[dict], **defaults) -> None:
    """Insert `rows` only when the collection is still empty (idempotent boot seeding)."""
    if db.count(collection) > 0:
        return
    for row in rows:
        db.insert(collection, {**defaults, **row})


def _safe_find(collection: str, flt: dict | None = None, limit: int = 500) -> list[dict]:
    """Read another module's collection defensively — it may not exist yet."""
    try:
        return db.find(collection, flt, limit=limit)
    except Exception:  # pragma: no cover - defensive
        return []


def _display_name(user: dict) -> str:
    return user.get("name") or (user.get("email", "someone").split("@")[0])


# ================================================================ onboarding wizard

def _new_session(user: dict) -> dict:
    return db.insert("onboarding_sessions", {
        "user_id": user["id"],
        "skill_level": "",
        "project_type": "",
        "goals": [],
        "progress_step": 0,
        "total_steps": TOTAL_STEPS,
        "completed_steps": [],
        "answers": {},
        "recommended_track": "",
        "started_at": core.now(),
        "completed_at": None,
        "status": "in_progress",
    })


def _session_for(user: dict) -> dict:
    return db.find_one("onboarding_sessions", {"user_id": user["id"]}) or _new_session(user)


def _session_view(session: dict) -> dict:
    """Session enriched with the step catalogue (done flags) and completion percentage."""
    done = set(session.get("completed_steps") or [])
    payloads = {r["step_key"]: r.get("data", {})
                for r in db.find("onboarding_step_data", {"session_id": session["id"]},
                                 limit=200)}
    steps = [{**step, "done": step["key"] in done, "data": payloads.get(step["key"], {})}
             for step in STEP_CATALOGUE]
    percent = int(round(len(done & set(STEP_KEYS)) / TOTAL_STEPS * 100))
    return {
        **session,
        "steps": steps,
        "percent_complete": percent,
        "next_step": next((s["key"] for s in steps if not s["done"]), None),
        "track_description": TRACKS.get(session.get("recommended_track") or "", ""),
    }


def assess_skill(answers: dict) -> dict:
    """Score the questionnaire into a 0-100 reading, a level and a module plan.

    Deliberately a real function of every answer: the self-reported level dominates, years
    of hands-on work and a known primary language add confidence, and the goals/project type
    nudge the score because they imply prior exposure to the concepts they name.
    """
    base = {"beginner": 18, "intermediate": 46, "advanced": 70}
    level_key = (answers.get("skill_level") or "beginner").lower()
    score = base.get(level_key, 18)
    rationale = [f"self-reported level '{level_key}' (+{base.get(level_key, 18)})"]

    try:
        years = float(answers.get("experience_years") or 0)
    except (TypeError, ValueError):
        years = 0.0
    years_points = int(min(max(years, 0.0), 10.0) * 1.6)
    if years_points:
        score += years_points
        rationale.append(f"{years:g} years hands-on (+{years_points})")

    language = (answers.get("primary_language") or "").strip().lower()
    if language:
        known = {"python", "javascript", "typescript", "node", "go", "rust", "java",
                 "ruby", "php", "c#", "kotlin", "elixir"}
        bonus = 6 if language in known else 3
        score += bonus
        rationale.append(f"primary language '{language}' (+{bonus})")

    goal_weights = {
        "first_deploy": -4, "learn_basics": -4, "portfolio": -2, "ci_cd": 5,
        "rollbacks": 5, "team_collaboration": 4, "cost_control": 6, "scaling": 8,
        "security": 7, "monitoring": 5,
    }
    for goal in [str(g).lower() for g in (answers.get("goals") or [])]:
        weight = goal_weights.get(goal, 1)
        score += weight
        rationale.append(f"goal '{goal}' ({weight:+d})")

    type_weights = {"static_site": -5, "web_app": 0, "api": 3, "worker": 5,
                    "mobile_backend": 4, "other": 0}
    project_type = (answers.get("project_type") or "").lower()
    if project_type:
        weight = type_weights.get(project_type, 0)
        score += weight
        rationale.append(f"project type '{project_type}' ({weight:+d})")

    score = max(0, min(100, int(round(score))))
    if score < 35:
        level, track = "beginner", "foundations"
    elif score < 68:
        level, track = "intermediate", "shipping"
    else:
        level, track = "advanced", "scale"

    modules = [t["slug"] for t in sorted(db.find("tutorials", {"track": track}, limit=100),
                                         key=lambda t: t.get("order", 0))][:4]
    return {
        "score": score,
        "level": level,
        "track": track,
        "rationale": f"Scored {score}/100 from: " + "; ".join(rationale) + ".",
        "recommended_modules": modules or ["connect-your-first-repo", "one-click-deploy"],
    }


@router.get("/api/onboarding/progress")
def onboarding_progress(user: dict = Depends(require_user)):
    """The caller's wizard state — a session is created lazily on the first call."""
    return _session_view(_session_for(user))


@router.get("/api/onboarding/steps")
def onboarding_step_catalogue():
    """Form definitions the wizard UI renders — one entry per step, in order."""
    return sorted(STEP_CATALOGUE, key=lambda s: s["order"])


@router.post("/api/onboarding/questionnaire")
def onboarding_questionnaire(body: QuestionnaireIn, request: Request,
                             user: dict = Depends(require_user)):
    skill_level = (body.skill_level or "beginner").strip().lower()
    if skill_level not in SKILL_LEVELS:
        raise HTTPException(422, f"skill_level must be one of {', '.join(SKILL_LEVELS)}")

    session = _session_for(user)
    answers = {
        "skill_level": skill_level,
        "project_type": (body.project_type or "web_app").strip().lower(),
        "goals": [str(g).strip() for g in body.goals if str(g).strip()],
        "experience_years": body.experience_years,
        "primary_language": body.primary_language.strip(),
    }
    assessment = assess_skill(answers)
    db.update("onboarding_sessions", {"id": session["id"]}, {
        "skill_level": skill_level,
        "project_type": answers["project_type"],
        "goals": answers["goals"],
        "answers": answers,
        "recommended_track": assessment["track"],
        "assessment_score": assessment["score"],
        "updated_at": core.now(),
    })
    core.audit("onboarding.questionnaire_submitted", user=user,
               resource_type="onboarding_session", resource_id=session["id"],
               changes={"score": assessment["score"], "track": assessment["track"]},
               category="system", request=request)
    fresh = db.find_one("onboarding_sessions", {"id": session["id"]}) or session
    return {
        "session": _session_view(fresh),
        "assessment": {
            "score": assessment["score"],
            "level": assessment["level"],
            "rationale": assessment["rationale"],
            "recommended_modules": assessment["recommended_modules"],
        },
        "recommended_track": assessment["track"],
    }


@router.post("/api/onboarding/steps")
def onboarding_record_step(body: StepIn, request: Request, user: dict = Depends(require_user)):
    """Record one wizard step. Idempotent: re-posting the same key updates its payload."""
    step_key = (body.step_key or "").strip()
    if step_key not in STEP_KEYS:
        raise HTTPException(422, f"unknown step '{step_key}' — expected one of "
                                 f"{', '.join(STEP_KEYS)}")

    session = _session_for(user)
    existing = db.find_one("onboarding_step_data",
                           {"session_id": session["id"], "step_key": step_key})
    if existing:
        db.update("onboarding_step_data", {"id": existing["id"]},
                  {"data": body.data, "updated_at": core.now()})
    else:
        db.insert("onboarding_step_data", {
            "session_id": session["id"], "user_id": user["id"], "step_key": step_key,
            "data": body.data, "created_at": core.now(), "updated_at": core.now(),
        })

    completed = list(session.get("completed_steps") or [])
    if step_key not in completed:
        completed.append(step_key)
    ordered = [k for k in STEP_KEYS if k in completed]
    changes = {
        "completed_steps": ordered,
        "progress_step": len(ordered),
        "total_steps": TOTAL_STEPS,
        "updated_at": core.now(),
    }
    finished = len(ordered) >= TOTAL_STEPS
    if finished and session.get("status") != "completed":
        changes["status"] = "completed"
        changes["completed_at"] = core.now()
        core.notify(user["id"], type="onboarding", severity="success",
                    title="Onboarding complete",
                    message="Your workspace is configured — time to ship your first deploy.",
                    meta={"session_id": session["id"],
                          "track": session.get("recommended_track", "")})
    db.update("onboarding_sessions", {"id": session["id"]}, changes)

    core.audit("onboarding.step_completed", user=user, resource_type="onboarding_session",
               resource_id=session["id"],
               changes={"step": step_key, "progress": len(ordered), "total": TOTAL_STEPS},
               category="system", request=request)
    fresh = db.find_one("onboarding_sessions", {"id": session["id"]}) or session
    return {"session": _session_view(fresh), "step": step_key, "completed": finished}


@router.post("/api/onboarding/reset")
def onboarding_reset(request: Request, user: dict = Depends(require_user)):
    """Throw the wizard state away and start again from step one."""
    session = db.find_one("onboarding_sessions", {"user_id": user["id"]})
    if session:
        db.delete("onboarding_step_data", {"session_id": session["id"]})
        db.delete("onboarding_sessions", {"id": session["id"]})
    core.audit("onboarding.reset", user=user, resource_type="onboarding_session",
               resource_id=(session or {}).get("id", ""), category="system", request=request)
    return _session_view(_new_session(user))


@router.get("/api/onboarding/checklist")
def onboarding_checklist(user: dict = Depends(require_user)):
    """Derived from real workspace state, never from the wizard's own bookkeeping."""
    project_ids = [p["id"] for p in core.visible_projects(user)]
    environments = [e for e in _safe_find("environments", limit=2000)
                    if e.get("project_id") in project_ids]
    deployments = [d for d in _safe_find("deployments", limit=2000)
                   if d.get("project_id") in project_ids]
    subscription = (db.find_one("subscriptions", {"user_id": user["id"]})
                    or db.find_one("user_subscriptions", {"user_id": user["id"]}))
    invited = db.find("project_members", {"invited_by": user["id"]}, limit=500)

    return [
        {"key": "create_project", "title": "Create your first project",
         "done": bool(project_ids), "cta_label": "New project", "cta_route": "/projects",
         "detail": f"{len(project_ids)} project(s)"},
        {"key": "configure_environment", "title": "Configure an environment",
         "done": bool(environments), "cta_label": "Open environments",
         "cta_route": "/environments", "detail": f"{len(environments)} environment(s)"},
        {"key": "first_deployment", "title": "Ship your first deployment",
         "done": bool(deployments), "cta_label": "Deploy now", "cta_route": "/deployments",
         "detail": f"{len(deployments)} deployment(s)"},
        {"key": "choose_plan", "title": "Choose a plan", "done": bool(subscription),
         "cta_label": "View plans", "cta_route": "/billing",
         "detail": (subscription or {}).get("plan_name")
                   or (subscription or {}).get("plan", "no plan selected")},
        {"key": "invite_team", "title": "Invite a teammate", "done": bool(invited),
         "cta_label": "Invite team", "cta_route": "/team",
         "detail": f"{len(invited)} invite(s) sent"},
    ]


# ================================================================ tutorials

def _tutorial_summary(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "steps"} | {
        "step_count": len(row.get("steps") or [])}


@router.get("/api/tutorials")
def list_tutorials(track: str = Query(default=""), level: str = Query(default="")):
    rows = sorted(db.find("tutorials", limit=500), key=lambda t: t.get("order", 0))
    if track:
        rows = [r for r in rows if r.get("track") == track.strip().lower()]
    if level:
        rows = [r for r in rows if r.get("level") == level.strip().lower()]
    return [_tutorial_summary(r) for r in rows]


@router.get("/api/tutorials/progress")
def tutorial_progress_map(user: dict = Depends(require_user)):
    """Caller's progress keyed by tutorial id (the library screen renders bars from this)."""
    rows = db.find("tutorial_progress", {"user_id": user["id"]}, limit=500)
    titles = {t["id"]: t for t in db.find("tutorials", limit=500)}
    out = {}
    for row in rows:
        tutorial = titles.get(row.get("tutorial_id"), {})
        total = len(tutorial.get("steps") or []) or 1
        done = len(row.get("completed_steps") or [])
        out[row["tutorial_id"]] = {
            **row,
            "slug": tutorial.get("slug", ""),
            "title": tutorial.get("title", ""),
            "total_steps": total,
            "percent_complete": int(round(min(done, total) / total * 100)),
        }
    return {"progress": out, "completed": sum(1 for r in rows if r.get("completed")),
            "started": len(rows)}


@router.get("/api/tutorials/{slug}")
def get_tutorial(slug: str):
    row = db.find_one("tutorials", {"slug": slug}) or db.find_one("tutorials", {"id": slug})
    if not row:
        raise HTTPException(404, f"tutorial '{slug}' not found")
    return row


@router.post("/api/tutorials/{tutorial_id}/progress")
def record_tutorial_progress(tutorial_id: str, body: TutorialProgressIn,
                             user: dict = Depends(require_user)):
    tutorial = (db.find_one("tutorials", {"id": tutorial_id})
                or db.find_one("tutorials", {"slug": tutorial_id}))
    if not tutorial:
        raise HTTPException(404, f"tutorial '{tutorial_id}' not found")
    total = len(tutorial.get("steps") or [])
    if total and not 0 <= body.step_index < total:
        raise HTTPException(422, f"step_index must be between 0 and {total - 1}")

    row = db.find_one("tutorial_progress", {"user_id": user["id"],
                                            "tutorial_id": tutorial["id"]})
    steps = sorted(set((row or {}).get("completed_steps") or []) | {body.step_index})
    completed = body.completed if body.completed is not None else (len(steps) >= total > 0)
    changes = {"completed_steps": steps, "completed": bool(completed),
               "updated_at": core.now()}
    if row:
        db.update("tutorial_progress", {"id": row["id"]}, changes)
        row = db.find_one("tutorial_progress", {"id": row["id"]}) or {**row, **changes}
    else:
        row = db.insert("tutorial_progress", {
            "user_id": user["id"], "tutorial_id": tutorial["id"], **changes})
    return {**row, "total_steps": total,
            "percent_complete": int(round(len(steps) / total * 100)) if total else 0}


# ================================================================ documentation

def _doc_card(row: dict) -> dict:
    return {"slug": row.get("slug", ""), "title": row.get("title", ""),
            "summary": row.get("summary", ""), "category": row.get("category", ""),
            "topic": row.get("topic", ""), "tags": row.get("tags", []),
            "updated_at": row.get("updated_at", "")}


def _tokens(text: str) -> list[str]:
    return [t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if t]


def _excerpt(content: str, terms: list[str], width: int = 160) -> str:
    lower = content.lower()
    for term in terms:
        idx = lower.find(term)
        if idx >= 0:
            start = max(0, idx - width // 3)
            snippet = content[start:start + width].replace("\n", " ").strip()
            return ("… " if start else "") + snippet + ("…" if start + width < len(content) else "")
    return content.replace("\n", " ")[:width].strip()


@router.get("/api/docs")
def list_docs(category: str = Query(default=""), tag: str = Query(default="")):
    rows = sorted(db.find("docs", limit=500), key=lambda d: (d.get("category", ""),
                                                             d.get("title", "")))
    if category:
        rows = [r for r in rows if r.get("category", "").lower() == category.strip().lower()]
    if tag:
        needle = tag.strip().lower()
        rows = [r for r in rows if needle in [str(t).lower() for t in r.get("tags", [])]]
    everything = db.find("docs", limit=500)
    return {
        "items": [_doc_card(r) for r in rows],
        "total": len(rows),
        "categories": sorted({r.get("category", "") for r in everything}),
        "tags": sorted({str(t) for r in everything for t in r.get("tags", [])}),
    }


@router.get("/api/docs/search")
def search_docs(q: str = Query(default=""), limit: int = Query(default=10)):
    """Ranked search: title hits beat tag/topic hits, which beat summary and body hits."""
    query = (q or "").strip()
    if not query:
        raise HTTPException(422, "provide a search term with ?q= — for example ?q=rollback")
    terms = _tokens(query)
    if not terms:
        raise HTTPException(422, "the search term must contain at least one letter or digit")

    results = []
    for row in db.find("docs", limit=500):
        title = row.get("title", "").lower()
        tags = " ".join(str(t) for t in row.get("tags", [])).lower()
        topic = str(row.get("topic", "")).lower()
        summary = row.get("summary", "").lower()
        body = row.get("content", "").lower()
        score = 0
        for term in terms:
            if term in title:
                score += 12
            if term in row.get("slug", "").lower():
                score += 8
            if term in tags:
                score += 6
            if term in topic:
                score += 5
            if term in summary:
                score += 3
            score += min(body.count(term), 5)
        if len(terms) > 1 and query.lower() in f"{title} {summary} {body}":
            score += 6  # exact phrase bonus
        if score:
            results.append({**_doc_card(row), "score": score,
                            "excerpt": _excerpt(row.get("content", ""), terms)})

    results.sort(key=lambda r: (-r["score"], r["title"]))
    capped = max(1, min(50, int(limit or 10)))
    return {"results": results[:capped], "query": query, "total": len(results)}


# Inline help, keyed by the studio surface the user is looking at. Each entry points at a
# seeded doc so the "read more" links stay in sync with the documentation library.
CONTEXT_HELP = {
    "deployment_config": {
        "slug": "deployment-configuration",
        "title": "Deployment configuration",
        "body": "Your build command produces the artefact and your start command runs it. "
                "Bind 0.0.0.0 and read $PORT, then point the health check at a route that "
                "returns a bare 200 — those two settings decide whether a green build "
                "actually goes live.",
        "tooltip": "Build, start, health check and resource limits for this release.",
    },
    "environment": {
        "slug": "environment-variables",
        "title": "Environment variables",
        "body": "Variables live on the environment, not the deployment, so every future "
                "release inherits them. Values marked secret are write-only and redacted "
                "from logs, diffs and exports.",
        "tooltip": "Set once on the environment; every release inherits them.",
    },
    "environment_versions": {
        "slug": "environment-versioning",
        "title": "Environment versions",
        "body": "Every config change snapshots a new version you can diff, promote between "
                "stages, or roll back on its own without touching your code.",
        "tooltip": "Config history you can diff, promote and roll back.",
    },
    "deployments": {
        "slug": "quickstart-first-deploy",
        "title": "Deployments",
        "body": "A deployment clones the branch, installs, builds and boots behind a managed "
                "TLS endpoint. The status bar follows the same four phases as the log "
                "stream, so a stall tells you which phase to read first.",
        "tooltip": "Clone → install → build → boot, then the health check.",
    },
    "logs": {
        "slug": "deployment-logs",
        "title": "Deployment logs",
        "body": "Filter to `error` and read the last non-zero exit, then widen to `warn` for "
                "the ten lines before it — that window almost always contains the cause.",
        "tooltip": "Filter by level and phase; search covers the retained window.",
    },
    "rollbacks": {
        "slug": "rollbacks",
        "title": "Rollbacks",
        "body": "A rollback republishes the last successful release without rebuilding, so "
                "it completes in seconds. It restores the image, not the environment "
                "config — roll the environment version back too if a bad value caused it.",
        "tooltip": "Republish the last healthy release in seconds.",
    },
    "git": {
        "slug": "git-integration",
        "title": "Git integration",
        "body": "Connect the provider once, then a push to the tracked branch triggers a "
                "deployment through the webhook. If pushes succeed but nothing deploys, "
                "check the webhook deliveries before anything else.",
        "tooltip": "Push to the tracked branch to deploy.",
    },
    "code_share": {
        "slug": "secure-code-sharing",
        "title": "Secure code sharing",
        "body": "Shares carry their own expiry and per-recipient permissions, and every open "
                "and edit lands in the share's audit trail — a review link never becomes "
                "permanent access.",
        "tooltip": "Per-recipient permissions plus an expiry on every link.",
    },
    "roles": {
        "slug": "rbac-roles",
        "title": "Roles and permissions",
        "body": "viewer reads, deployer edits configuration and ships, admin controls "
                "members, billing and destructive actions. Grant the lowest role that lets "
                "someone do their job.",
        "tooltip": "viewer < deployer < admin.",
    },
    "billing": {
        "slug": "billing-and-plans",
        "title": "Plans and billing",
        "body": "Upgrades are prorated mid-cycle and downgrades apply at renewal. If the "
                "bill is the problem before the plan is, start with cost optimisation.",
        "tooltip": "Compare plans, invoices and payment methods.",
    },
    "runtime": {
        "slug": "runtime-versions",
        "title": "Runtime versions",
        "body": "Pin your runtime so it cannot upgrade under you mid-incident, then bump it "
                "deliberately and roll the environment version back if the build breaks.",
        "tooltip": "Pin it, then bump it on purpose.",
    },
    "audit": {
        "slug": "audit-log",
        "title": "Audit log",
        "body": "Every privileged action writes an immutable row: actor, action, resource, "
                "project, IP address and a structured changes payload. Nothing in the "
                "product can edit or delete an entry.",
        "tooltip": "Append-only record of who did what, when and from where.",
    },
}


@router.get("/api/docs/context/{context_key}")
def doc_context(context_key: str):
    """Inline help payload for a UI surface — title, body, related links and a tooltip."""
    key = (context_key or "").strip().lower()
    entry = CONTEXT_HELP.get(key)
    if not entry:
        raise HTTPException(404, f"no contextual help for '{context_key}' — known keys: "
                                 f"{', '.join(sorted(CONTEXT_HELP))}")
    doc = db.find_one("docs", {"slug": entry["slug"]}) or {}
    links = []
    for slug in [entry["slug"], *doc.get("related", [])]:
        related = db.find_one("docs", {"slug": slug})
        if related and not any(link["slug"] == slug for link in links):
            links.append({"title": related.get("title", slug), "slug": slug})
    return {
        "context_key": key,
        "title": entry["title"],
        "body": entry["body"],
        "tooltip": entry["tooltip"],
        "links": links,
    }


@router.get("/api/docs/{identifier}")
def get_doc(identifier: str):
    """Resolve by slug first, then by `topic` so contextual panels can key on a topic name."""
    key = (identifier or "").strip().lower()
    row = db.find_one("docs", {"slug": key}) or db.find_one("docs", {"id": key})
    if not row:
        by_topic = [d for d in db.find("docs", limit=500)
                    if str(d.get("topic", "")).lower() == key]
        # Best doc for a topic = the one whose slug/title mentions it most directly.
        by_topic.sort(key=lambda d: (0 if key in d.get("slug", "") else 1, d.get("title", "")))
        row = by_topic[0] if by_topic else None
    if not row:
        raise HTTPException(404, f"no documentation page matches '{identifier}'")
    related = [_doc_card(db.find_one("docs", {"slug": s}) or {"slug": s})
               for s in row.get("related", [])]
    return {**row, "related_docs": [r for r in related if r.get("title")]}


# ================================================================ mock payment adapter
# Deterministic, offline stand-in for a PSP. Every coaching charge/refund goes through
# these two functions — no Stripe SDK, no network call, no secret keys anywhere.

PAYMENT_METHODS = ("card", "paypal", "credits", "invoice")


def _transaction_id(prefix: str, *parts) -> str:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return f"{prefix}_{digest[:20]}"


def charge(amount: float, method: str = "card") -> dict:
    """MOCK payment capture — returns a receipt-shaped dict, never touches the network."""
    method = (method or "card").strip().lower()
    if method not in PAYMENT_METHODS:
        return {"status": "failed", "transaction_id": "", "receipt_url": "",
                "amount_usd": round(float(amount or 0), 2), "method": method,
                "error": f"unsupported payment method '{method}'"}
    if float(amount or 0) <= 0:
        return {"status": "failed", "transaction_id": "", "receipt_url": "",
                "amount_usd": 0.0, "method": method,
                "error": "charge amount must be greater than zero"}
    txn = _transaction_id("txn", method, round(float(amount), 2), core.now())
    return {
        "status": "paid",
        "transaction_id": txn,
        "receipt_url": f"https://receipts.cloudlaunch.dev/{txn}",
        "amount_usd": round(float(amount), 2),
        "method": method,
        "processed_at": core.iso(),
    }


def refund(transaction_id: str, amount: float) -> dict:
    """MOCK refund — mirrors `charge` so cancellations are demonstrable end to end."""
    txn = _transaction_id("rfnd", transaction_id or "unknown", round(float(amount or 0), 2))
    return {
        "status": "refunded",
        "transaction_id": txn,
        "original_transaction_id": transaction_id or "",
        "receipt_url": f"https://receipts.cloudlaunch.dev/{txn}",
        "amount_usd": round(float(amount or 0), 2),
        "processed_at": core.iso(),
    }


# ================================================================ coaching

BUSINESS_START_HOUR = 9      # 09:00 in the coach's declared timezone offset (UTC here)
BUSINESS_END_HOUR = 17
SLOT_GRANULARITY_MINUTES = 30
ALLOWED_DURATIONS = (30, 60, 90)
REMINDER_LEAD_SECONDS = 3600


def _coach_or_404(coach_id: str) -> dict:
    coach = db.find_one("coaches", {"id": coach_id})
    if not coach:
        raise HTTPException(404, f"coach '{coach_id}' not found")
    return coach


def _busy_intervals(coach_id: str) -> list[tuple[int, int]]:
    intervals = []
    for row in db.find("coaching_sessions", {"coach_id": coach_id}, limit=1000):
        if row.get("status") == "cancelled":
            continue
        start = _parse_ts(row.get("scheduled_time"))
        if start is None:
            continue
        intervals.append((start, start + int(row.get("duration_minutes", 60)) * 60))
    return intervals


def _overlaps(start: int, end: int, intervals: list[tuple[int, int]]) -> bool:
    return any(start < other_end and other_start < end for other_start, other_end in intervals)


@router.get("/api/coaching/coaches")
def list_coaches():
    return sorted(db.find("coaches", limit=100), key=lambda c: -float(c.get("rating", 0)))


@router.get("/api/coaching/available-slots")
def available_slots(coach_id: str = Query(...), date: str = Query(default=""),
                    duration_minutes: int = Query(default=60)):
    """Deterministic business-hour slots on `date`, minus everything already booked."""
    coach = _coach_or_404(coach_id)
    duration = int(duration_minutes or 60)
    if duration not in ALLOWED_DURATIONS:
        raise HTTPException(422, "duration_minutes must be one of "
                                 f"{', '.join(str(d) for d in ALLOWED_DURATIONS)}")
    day_text = (date or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        day = datetime.strptime(day_text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(422, "date must be formatted YYYY-MM-DD")

    busy = _busy_intervals(coach["id"])
    now_ts = core.now()
    slots = []
    cursor = day.replace(hour=BUSINESS_START_HOUR, minute=0, second=0, microsecond=0)
    closing = day.replace(hour=BUSINESS_END_HOUR, minute=0, second=0, microsecond=0)
    while cursor + timedelta(minutes=duration) <= closing:
        start_ts = int(cursor.timestamp())
        end_ts = start_ts + duration * 60
        slots.append({
            "start": cursor.isoformat().replace("+00:00", "Z"),
            "end": (cursor + timedelta(minutes=duration)).isoformat().replace("+00:00", "Z"),
            "available": start_ts > now_ts and not _overlaps(start_ts, end_ts, busy),
            "duration_minutes": duration,
        })
        cursor += timedelta(minutes=SLOT_GRANULARITY_MINUTES)
    return {"coach_id": coach["id"], "coach_name": coach.get("name", ""), "date": day_text,
            "timezone": coach.get("timezone", "UTC"), "duration_minutes": duration,
            "slots": slots}


@router.post("/api/coaching/book")
def book_coaching(body: BookIn, request: Request, user: dict = Depends(require_user)):
    coach = _coach_or_404(body.coach_id)
    duration = int(body.duration_minutes or 60)
    if duration not in ALLOWED_DURATIONS:
        raise HTTPException(422, "duration_minutes must be one of "
                                 f"{', '.join(str(d) for d in ALLOWED_DURATIONS)}")
    start_ts = _parse_ts(body.scheduled_time)
    if start_ts is None:
        raise HTTPException(422, "scheduled_time must be an ISO-8601 timestamp, "
                                 "e.g. 2026-09-01T14:00:00Z")
    if start_ts <= core.now():
        raise HTTPException(422, "scheduled_time is in the past — pick a future slot")
    end_ts = start_ts + duration * 60
    if _overlaps(start_ts, end_ts, _busy_intervals(coach["id"])):
        raise HTTPException(409, f"{coach.get('name', 'this coach')} is already booked at "
                                 "that time — pick another slot")

    amount = round(float(coach.get("hourly_rate_usd", 0)) * duration / 60, 2)
    receipt = charge(amount, body.payment_method)
    if receipt["status"] != "paid":
        raise HTTPException(402, receipt.get("error") or "payment was declined")

    scheduled_iso = core.iso(start_ts)
    session = db.insert("coaching_sessions", {
        "user_id": user["id"],
        "coach_id": coach["id"],
        "coach_name": coach.get("name", ""),
        "topic": body.topic.strip() or "General deployment coaching",
        "scheduled_time": scheduled_iso,
        "scheduled_ts": start_ts,
        "duration_minutes": duration,
        "status": "scheduled",
        "payment_status": "paid",
        "amount_usd": amount,
        "payment_method": (body.payment_method or "card").lower(),
        "transaction_id": receipt["transaction_id"],
        "receipt_url": receipt["receipt_url"],
        "notes": body.notes.strip(),
        "meeting_url": f"https://meet.cloudlaunch.dev/{coach['id']}-{start_ts}",
        "reminder_sent": False,
        "created_at": core.now(),
    })
    db.insert("reminders", {
        "user_id": user["id"],
        "session_id": session["id"],
        "type": "coaching_reminder",
        "send_at": max(core.now(), start_ts - REMINDER_LEAD_SECONDS),
        "sent": False,
        "created_at": core.now(),
    })
    core.notify(user["id"], type="coaching", severity="success", title="Coaching session booked",
                message=f"{coach.get('name', 'Your coach')} on {scheduled_iso} "
                        f"({duration} min, ${amount:.2f}).",
                meta={"session_id": session["id"], "coach_id": coach["id"],
                      "receipt_url": receipt["receipt_url"]})
    core.audit("coaching.session_booked", user=user, resource_type="coaching_session",
               resource_id=session["id"],
               changes={"coach": coach.get("name", ""), "amount_usd": amount,
                        "scheduled_time": scheduled_iso}, category="billing", request=request)
    return {"session": session, "payment": receipt}


@router.get("/api/coaching/sessions")
def list_coaching_sessions(user: dict = Depends(require_user)):
    """Caller's bookings — upcoming first (soonest at the top), then past ones newest-first."""
    rows = db.find("coaching_sessions", {"user_id": user["id"]}, limit=500)
    now_ts = core.now()
    upcoming = sorted([r for r in rows
                       if (_parse_ts(r.get("scheduled_time")) or 0) >= now_ts
                       and r.get("status") == "scheduled"],
                      key=lambda r: _parse_ts(r.get("scheduled_time")) or 0)
    past = sorted([r for r in rows if r not in upcoming],
                  key=lambda r: _parse_ts(r.get("scheduled_time")) or 0, reverse=True)
    return {"items": upcoming + past, "upcoming": len(upcoming), "total": len(rows)}


@router.post("/api/coaching/sessions/{session_id}/cancel")
def cancel_coaching_session(session_id: str, request: Request,
                            user: dict = Depends(require_user)):
    session = db.find_one("coaching_sessions", {"id": session_id})
    if not session or (session.get("user_id") != user["id"]
                       and not core.is_platform_admin(user)):
        raise HTTPException(404, "coaching session not found")
    if session.get("status") == "cancelled":
        raise HTTPException(409, "this session was already cancelled")

    receipt = refund(session.get("transaction_id", ""), session.get("amount_usd", 0))
    db.update("coaching_sessions", {"id": session_id}, {
        "status": "cancelled", "payment_status": "refunded",
        "refund_transaction_id": receipt["transaction_id"],
        "cancelled_at": core.now(),
    })
    db.update("reminders", {"session_id": session_id}, {"sent": True, "cancelled": True})
    core.notify(session["user_id"], type="coaching", severity="info",
                title="Coaching session cancelled",
                message=f"${float(session.get('amount_usd', 0)):.2f} refunded to your "
                        f"{session.get('payment_method', 'card')}.",
                meta={"session_id": session_id, "receipt_url": receipt["receipt_url"]})
    core.audit("coaching.session_cancelled", user=user, resource_type="coaching_session",
               resource_id=session_id, changes={"refund": receipt["amount_usd"]},
               category="billing", request=request)
    return {**db.find_one("coaching_sessions", {"id": session_id}), "refund": receipt}


def _dispatch_reminders(user_id: str = "") -> list[dict]:
    """Mark due reminders sent and emit their notifications. Manual tick — no scheduler."""
    flt = {"sent": False}
    if user_id:
        flt["user_id"] = user_id
    emitted = []
    for reminder in db.find("reminders", flt, limit=1000):
        if int(reminder.get("send_at", 0)) > core.now():
            continue
        session = db.find_one("coaching_sessions", {"id": reminder.get("session_id", "")}) or {}
        if session.get("status") == "cancelled":
            db.update("reminders", {"id": reminder["id"]}, {"sent": True})
            continue
        note = core.notify(
            reminder["user_id"], type="coaching", severity="info",
            title="Coaching session reminder",
            message=f"{session.get('coach_name', 'Your coach')} at "
                    f"{session.get('scheduled_time', 'the scheduled time')} — "
                    f"{session.get('meeting_url', 'join from the coaching page')}",
            meta={"session_id": reminder.get("session_id", ""), "reminder_id": reminder["id"]})
        db.update("reminders", {"id": reminder["id"]}, {"sent": True, "sent_at": core.now()})
        if session:
            db.update("coaching_sessions", {"id": session["id"]}, {"reminder_sent": True})
        emitted.append(note)
    return emitted


@router.post("/api/coaching/reminders/dispatch")
def dispatch_coaching_reminders(user: dict = Depends(require_user)):
    scope = "" if core.is_platform_admin(user) else user["id"]
    emitted = _dispatch_reminders(scope)
    return {"dispatched": len(emitted), "notifications": emitted}


# ================================================================ community — chat

MAX_MESSAGE_LENGTH = 2000
MODERATION_ACTIONS = ("delete", "hide", "dismiss", "pin")


def _channel_or_404(channel_id: str) -> dict:
    channel = (db.find_one("chat_channels", {"id": channel_id})
               or db.find_one("chat_channels", {"key": channel_id}))
    if not channel:
        raise HTTPException(404, f"channel '{channel_id}' not found")
    return channel


def _require_moderator(user: dict) -> None:
    if not core.is_platform_admin(user):
        raise HTTPException(403, "moderation is restricted to platform admins")


@router.get("/api/chat/channels")
def list_channels():
    rows = sorted(db.find("chat_channels", limit=100), key=lambda c: c.get("order", 0))
    for row in rows:
        row["message_count"] = db.count("chat_messages", {"channel_id": row["id"]})
        row["thread_count"] = db.count("forum_threads", {"channel_id": row["id"]})
    return rows


@router.get("/api/chat/moderation/flags")
def moderation_queue(status: str = Query(default=""), user: dict = Depends(require_user)):
    """Admin-only moderation queue, newest first."""
    _require_moderator(user)
    rows = db.find("moderation_flags", sort=("created_at", -1), limit=1000)
    if status:
        rows = [r for r in rows if r.get("status") == status.strip().lower()]
    enriched = []
    for row in rows:
        target = (db.find_one("chat_messages", {"id": row.get("target_id", "")})
                  or db.find_one("forum_threads", {"id": row.get("target_id", "")})
                  or db.find_one("forum_replies", {"id": row.get("target_id", "")}) or {})
        enriched.append({**row, "target_preview": (target.get("content")
                                                   or target.get("title")
                                                   or target.get("body", ""))[:180],
                         "target_author": target.get("author_name", "")})
    return {"items": enriched, "total": len(enriched),
            "open": sum(1 for r in rows if r.get("status") == "open")}


@router.get("/api/chat/{channel_id}/messages")
def list_messages(channel_id: str, after: float = Query(default=0),
                  limit: int = Query(default=50)):
    """Polling-friendly tail: pass the newest `timestamp` you hold as `after`."""
    channel = _channel_or_404(channel_id)
    rows = [m for m in db.find("chat_messages", {"channel_id": channel["id"]}, limit=5000)
            if not m.get("hidden") and float(m.get("timestamp", 0)) > float(after or 0)]
    rows.sort(key=lambda m: m.get("timestamp", 0))
    capped = max(1, min(200, int(limit or 50)))
    tail = rows[-capped:]
    return {
        "channel_id": channel["id"],
        "channel": channel.get("name", ""),
        "messages": tail,
        "latest_timestamp": tail[-1]["timestamp"] if tail else float(after or 0),
        "has_more": len(rows) > len(tail),
    }


def create_chat_message(channel: dict, user: dict, content: str) -> dict:
    """THE single write path for a chat message — used by the REST route and the socket.

    Raises HTTPException on invalid input so the REST route keeps its 422s; the websocket
    catches it and turns it into an error frame instead of dropping the connection.
    """
    text = (content or "").strip()
    if not text:
        raise HTTPException(422, "message must not be empty")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise HTTPException(422, f"message is {len(text)} characters — the limit is "
                                 f"{MAX_MESSAGE_LENGTH}")
    return db.insert("chat_messages", {
        "channel_id": channel["id"],
        "user_id": user["id"],
        "author_name": _display_name(user),
        "content": text,
        "timestamp": core.now(),
        "created_at": core.iso(),
        "edited": False,
        "flagged": False,
        "pinned": False,
        "hidden": False,
    })


@router.post("/api/chat/{channel_id}/messages")
def post_message(channel_id: str, body: ChatMessageIn, user: dict = Depends(require_user)):
    return create_chat_message(_channel_or_404(channel_id), user, body.content)


# ================================================================ community — live socket
# Real-time chat over a websocket. NOT under /api — the frontend opens ws://…/ws/chat/<id>
# directly. The registry is per-process: one set of live sockets per channel, cleaned up in
# a finally block so a crashed peer can never leak a connection or block a broadcast.

WS_HISTORY_LIMIT = 50

_ws_connections: dict[str, set[WebSocket]] = {}


def _ws_register(channel_id: str, socket: WebSocket) -> None:
    _ws_connections.setdefault(channel_id, set()).add(socket)


def _ws_unregister(channel_id: str, socket: WebSocket) -> None:
    peers = _ws_connections.get(channel_id)
    if peers is None:
        return
    peers.discard(socket)
    if not peers:
        _ws_connections.pop(channel_id, None)


def ws_peer_count(channel_id: str) -> int:
    return len(_ws_connections.get(channel_id, ()))


async def _ws_broadcast(channel_id: str, frame: dict, *, exclude: WebSocket | None = None):
    """Fan a frame out to every live peer. One dead socket must not break the others."""
    dead: list[WebSocket] = []
    for peer in list(_ws_connections.get(channel_id, ())):
        if peer is exclude:
            continue
        try:
            await peer.send_json(frame)
        except Exception:  # pragma: no cover - peer vanished mid-broadcast
            dead.append(peer)
    for peer in dead:
        _ws_unregister(channel_id, peer)


def _user_from_token(token: str) -> dict | None:
    """Same HS256 decode `app.auth.require_user` performs — but never raises."""
    if not token:
        return None
    if token.lower().startswith("bearer "):
        token = token[7:]
    try:
        claims = jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    user = db.find_one("users", {"id": claims.get("sub")})
    if not user:
        return None
    return {k: v for k, v in user.items() if k != "password_hash"}


def _ws_history(channel_id: str) -> list[dict]:
    rows = [m for m in db.find("chat_messages", {"channel_id": channel_id}, limit=5000)
            if not m.get("hidden")]
    rows.sort(key=lambda m: m.get("timestamp", 0))
    return rows[-WS_HISTORY_LIMIT:]


# Mounted twice on purpose: `/ws/...` is the canonical path, and `/api/ws/...` is the one the
# browser can actually reach — the Vite dev server only forwards the `<base>api` prefix to the
# backend, so a socket outside it would be swallowed by the frontend server.
@router.websocket("/api/ws/chat/{channel_id}")
@router.websocket("/ws/chat/{channel_id}")
async def chat_socket(websocket: WebSocket, channel_id: str, token: str = Query(default="")):
    """Live chat. Authentication is optional: without a valid token you join read-only."""
    await websocket.accept()

    channel = (db.find_one("chat_channels", {"id": channel_id})
               or db.find_one("chat_channels", {"key": channel_id}))
    if not channel:
        await websocket.send_json({"type": "error", "code": "unknown_channel",
                                   "message": f"channel '{channel_id}' not found"})
        await websocket.close(code=1008)
        return

    key = channel["id"]
    user = _user_from_token(token)
    _ws_register(key, websocket)
    try:
        await websocket.send_json({
            "type": "history",
            "channel_id": key,
            "channel": channel.get("name", ""),
            "messages": _ws_history(key),
            "authenticated": user is not None,
            "user_id": (user or {}).get("id", ""),
            "read_only": user is None,
            "peers": ws_peer_count(key),
        })

        while True:
            try:
                frame = await websocket.receive_json()
            except WebSocketDisconnect:
                break
            except Exception:
                # Malformed/non-JSON payload — tell the client, keep the socket alive.
                await websocket.send_json({"type": "error", "code": "bad_frame",
                                           "message": "frames must be JSON objects"})
                continue
            if not isinstance(frame, dict):
                await websocket.send_json({"type": "error", "code": "bad_frame",
                                           "message": "frames must be JSON objects"})
                continue

            # A token may arrive on any frame (the browser cannot set headers on a socket).
            if frame.get("token") and user is None:
                user = _user_from_token(str(frame["token"]))
                if user is not None:
                    await websocket.send_json({"type": "authenticated", "user_id": user["id"],
                                               "name": _display_name(user)})

            kind = str(frame.get("type") or "").strip().lower()
            if kind == "ping":
                await websocket.send_json({"type": "pong", "timestamp": core.now()})
            elif kind == "auth":
                if user is None:
                    await websocket.send_json({"type": "error", "code": "invalid_token",
                                               "message": "that token is not valid"})
            elif kind == "typing":
                if user is not None:
                    await _ws_broadcast(key, {"type": "typing", "channel_id": key,
                                              "user_id": user["id"],
                                              "author_name": _display_name(user)},
                                        exclude=websocket)
            elif kind == "message":
                if user is None:
                    await websocket.send_json({
                        "type": "error", "code": "read_only",
                        "message": "sign in and send your token to post messages"})
                    continue
                try:
                    message = create_chat_message(channel, user, frame.get("content", ""))
                except HTTPException as exc:
                    await websocket.send_json({"type": "error", "code": "invalid_message",
                                               "message": exc.detail})
                    continue
                await _ws_broadcast(key, {"type": "message", "channel_id": key,
                                          "message": message})
            else:
                await websocket.send_json({
                    "type": "error", "code": "unknown_type",
                    "message": f"unsupported frame type '{kind}' — use message, typing or ping"})
    except WebSocketDisconnect:
        pass
    except Exception:  # pragma: no cover - never let a socket bring the worker down
        pass
    finally:
        _ws_unregister(key, websocket)


@router.post("/api/chat/messages/{message_id}/flag")
def flag_message(message_id: str, body: FlagIn, request: Request,
                 user: dict = Depends(require_user)):
    message = core.get_or_404("chat_messages", message_id, "message")
    flag = db.insert("moderation_flags", {
        "target_type": "chat_message",
        "target_id": message["id"],
        "reporter_id": user["id"],
        "reason": body.reason.strip() or "unspecified",
        "status": "open",
        "moderator_id": "",
        "resolved_at": None,
        "created_at": core.now(),
    })
    db.update("chat_messages", {"id": message["id"]}, {"flagged": True})
    core.audit("community.message_flagged", user=user, resource_type="chat_message",
               resource_id=message["id"], changes={"reason": flag["reason"]},
               category="admin", request=request)
    return flag


@router.post("/api/chat/moderate")
def moderate(body: ModerateIn, request: Request, user: dict = Depends(require_user)):
    """Apply a moderation action and resolve every open flag on the target. Admin only."""
    _require_moderator(user)
    action = (body.action or "").strip().lower()
    if action not in MODERATION_ACTIONS:
        raise HTTPException(422, f"action must be one of {', '.join(MODERATION_ACTIONS)}")
    collections = {"chat_message": "chat_messages", "forum_thread": "forum_threads",
                   "forum_reply": "forum_replies"}
    collection = collections.get((body.target_type or "").strip().lower())
    if not collection:
        raise HTTPException(422, f"target_type must be one of {', '.join(collections)}")
    target = db.find_one(collection, {"id": body.target_id})
    if not target:
        raise HTTPException(404, f"{body.target_type} '{body.target_id}' not found")

    if action == "delete":
        db.delete(collection, {"id": target["id"]})
        if collection == "forum_replies":
            thread = db.find_one("forum_threads", {"id": target.get("thread_id", "")})
            if thread:
                db.update("forum_threads", {"id": thread["id"]},
                          {"replies_count": max(0, int(thread.get("replies_count", 1)) - 1)})
    elif action == "hide":
        db.update(collection, {"id": target["id"]}, {"hidden": True, "flagged": True})
    elif action == "pin":
        db.update(collection, {"id": target["id"]}, {"pinned": True})

    resolved = 0
    for flag in db.find("moderation_flags", {"target_id": target["id"], "status": "open"},
                        limit=200):
        db.update("moderation_flags", {"id": flag["id"]}, {
            "status": "dismissed" if action == "dismiss" else "actioned",
            "moderator_id": user["id"], "action": action,
            "resolution_reason": body.reason.strip(), "resolved_at": core.now()})
        resolved += 1
    if action == "dismiss":
        db.update(collection, {"id": target["id"]}, {"flagged": False})

    core.audit(f"community.moderated_{action}", user=user, resource_type=body.target_type,
               resource_id=target["id"],
               changes={"action": action, "reason": body.reason, "flags_resolved": resolved},
               category="admin", request=request)
    return {"target_type": body.target_type, "target_id": target["id"], "action": action,
            "flags_resolved": resolved, "moderator": user.get("email", "")}


# ================================================================ community — forum

@router.get("/api/forum/threads")
def list_threads(channel_id: str = Query(default=""), tag: str = Query(default=""),
                 q: str = Query(default=""), page: int = 1, page_size: int = 20):
    rows = [t for t in db.find("forum_threads", limit=2000) if not t.get("hidden")]
    if channel_id:
        channel = _channel_or_404(channel_id)
        rows = [t for t in rows if t.get("channel_id") == channel["id"]]
    if tag:
        needle = tag.strip().lower()
        rows = [t for t in rows if needle in [str(x).lower() for x in t.get("tags", [])]]
    if q:
        needle = q.strip().lower()
        rows = [t for t in rows
                if needle in t.get("title", "").lower() or needle in t.get("body", "").lower()]
    rows.sort(key=lambda t: (not t.get("pinned"), -int(t.get("updated_at") or
                                                        t.get("created_at") or 0)))
    payload = core.paginate(rows, page, page_size)
    payload["tags"] = sorted({str(x) for t in db.find("forum_threads", limit=2000)
                              for x in t.get("tags", [])})
    return payload


@router.post("/api/forum/threads")
def create_thread(body: ThreadIn, request: Request, user: dict = Depends(require_user)):
    channel = _channel_or_404(body.channel_id)
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(422, "thread title must not be empty")
    if len(title) > 200:
        raise HTTPException(422, "thread title must be 200 characters or fewer")
    thread = db.insert("forum_threads", {
        "channel_id": channel["id"],
        "title": title,
        "body": (body.body or "").strip(),
        "author_id": user["id"],
        "author_name": _display_name(user),
        "tags": [str(t).strip().lower() for t in body.tags if str(t).strip()],
        "replies_count": 0,
        "views": 0,
        "solved": False,
        "pinned": False,
        "hidden": False,
        "created_at": core.now(),
        "updated_at": core.now(),
    })
    core.audit("community.thread_created", user=user, resource_type="forum_thread",
               resource_id=thread["id"], changes={"title": title, "channel": channel["id"]},
               category="system", request=request)
    return thread


@router.get("/api/forum/threads/{thread_id}")
def get_thread(thread_id: str):
    thread = core.get_or_404("forum_threads", thread_id, "thread")
    views = int(thread.get("views", 0)) + 1
    db.update("forum_threads", {"id": thread_id}, {"views": views})
    replies = sorted([r for r in db.find("forum_replies", {"thread_id": thread_id}, limit=500)
                      if not r.get("hidden")],
                     key=lambda r: (not r.get("is_answer"), r.get("created_at", 0)))
    channel = db.find_one("chat_channels", {"id": thread.get("channel_id", "")}) or {}
    return {**thread, "views": views, "replies": replies,
            "channel_name": channel.get("name", "")}


@router.post("/api/forum/threads/{thread_id}/replies")
def create_reply(thread_id: str, body: ReplyIn, user: dict = Depends(require_user)):
    thread = core.get_or_404("forum_threads", thread_id, "thread")
    text = (body.body or "").strip()
    if not text:
        raise HTTPException(422, "reply body must not be empty")
    reply = db.insert("forum_replies", {
        "thread_id": thread_id,
        "author_id": user["id"],
        "author_name": _display_name(user),
        "body": text,
        "is_answer": False,
        "hidden": False,
        "created_at": core.now(),
    })
    db.update("forum_threads", {"id": thread_id},
              {"replies_count": int(thread.get("replies_count", 0)) + 1,
               "updated_at": core.now()})
    if thread.get("author_id") and thread["author_id"] != user["id"]:
        core.notify(thread["author_id"], type="community", severity="info",
                    title="New reply on your thread",
                    message=f"{_display_name(user)} replied to “{thread.get('title', '')}”.",
                    meta={"thread_id": thread_id, "reply_id": reply["id"]})
    return reply


@router.post("/api/forum/replies/{reply_id}/accept")
def accept_reply(reply_id: str, request: Request, user: dict = Depends(require_user)):
    """Only the thread author (or a platform admin) can mark a reply as the answer."""
    reply = core.get_or_404("forum_replies", reply_id, "reply")
    thread = core.get_or_404("forum_threads", reply.get("thread_id", ""), "thread")
    if thread.get("author_id") != user["id"] and not core.is_platform_admin(user):
        raise HTTPException(403, "only the thread author can accept an answer")

    for other in db.find("forum_replies", {"thread_id": thread["id"]}, limit=500):
        if other["id"] != reply_id and other.get("is_answer"):
            db.update("forum_replies", {"id": other["id"]}, {"is_answer": False})
    db.update("forum_replies", {"id": reply_id}, {"is_answer": True,
                                                  "accepted_at": core.now()})
    db.update("forum_threads", {"id": thread["id"]}, {"solved": True,
                                                      "updated_at": core.now()})
    if reply.get("author_id") and reply["author_id"] != user["id"]:
        core.notify(reply["author_id"], type="community", severity="success",
                    title="Your answer was accepted",
                    message=f"“{thread.get('title', '')}” is now marked solved.",
                    meta={"thread_id": thread["id"], "reply_id": reply_id})
    core.audit("community.answer_accepted", user=user, resource_type="forum_reply",
               resource_id=reply_id, changes={"thread_id": thread["id"]},
               category="system", request=request)
    return {**db.find_one("forum_replies", {"id": reply_id}), "thread_solved": True}


# ================================================================ notification centre

NOTIFICATION_TYPES = ("deployment", "community", "coaching", "billing", "sla", "security",
                      "permission", "onboarding", "system")
DIGEST_CHOICES = ("off", "daily", "weekly")

DEFAULT_PREFERENCES = {
    "email": True,
    "in_app": True,
    "digest": "weekly",
    "types": {t: True for t in NOTIFICATION_TYPES},
}


def _preferences_for(user_id: str) -> dict:
    row = db.find_one("notification_preferences", {"user_id": user_id})
    if row:
        types = {**DEFAULT_PREFERENCES["types"], **(row.get("types") or {})}
        return {**DEFAULT_PREFERENCES, **row, "types": types}
    return db.insert("notification_preferences", {
        "user_id": user_id, **DEFAULT_PREFERENCES, "updated_at": core.now()})


@router.get("/api/notifications")
def list_notifications(unread_only: bool = Query(default=False), type: str = Query(default=""),
                       limit: int = Query(default=50), user: dict = Depends(require_user)):
    rows = db.find("notifications", {"user_id": user["id"]}, sort=("created_at", -1),
                   limit=5000)
    rows.sort(key=lambda n: n.get("created_at", 0), reverse=True)
    unread_count = sum(1 for n in rows if not n.get("read"))
    if type:
        rows = [n for n in rows if n.get("type") == type.strip().lower()]
    if unread_only:
        rows = [n for n in rows if not n.get("read")]
    capped = max(1, min(200, int(limit or 50)))
    return {
        "items": rows[:capped],
        "total": len(rows),
        "unread_count": unread_count,
        "types": sorted({n.get("type", "") for n in
                         db.find("notifications", {"user_id": user["id"]}, limit=5000)}),
    }


@router.post("/api/notifications")
def create_notification(body: NotificationIn, user: dict = Depends(require_user)):
    """Other features call this to raise a notification; it defaults to the caller."""
    target = (body.user_id or "").strip() or user["id"]
    if target != user["id"] and not core.is_platform_admin(user):
        raise HTTPException(403, "only platform admins can notify another user")
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(422, "notification title must not be empty")
    return core.notify(target, type=(body.type or "system").strip().lower(), title=title,
                       message=body.message.strip(), severity=body.severity,
                       meta=body.meta or {})


@router.get("/api/notifications/preferences")
def get_notification_preferences(user: dict = Depends(require_user)):
    return _preferences_for(user["id"])


@router.put("/api/notifications/preferences")
def update_notification_preferences(body: NotificationPrefsIn,
                                    user: dict = Depends(require_user)):
    current = _preferences_for(user["id"])
    changes: dict = {"updated_at": core.now()}
    if body.email is not None:
        changes["email"] = bool(body.email)
    if body.in_app is not None:
        changes["in_app"] = bool(body.in_app)
    if body.digest is not None:
        digest = str(body.digest).strip().lower()
        if digest not in DIGEST_CHOICES:
            raise HTTPException(422, f"digest must be one of {', '.join(DIGEST_CHOICES)}")
        changes["digest"] = digest
    if body.types is not None:
        unknown = [k for k in body.types if k not in NOTIFICATION_TYPES]
        if unknown:
            raise HTTPException(422, f"unknown notification type(s): {', '.join(unknown)} — "
                                     f"known types: {', '.join(NOTIFICATION_TYPES)}")
        changes["types"] = {**current["types"], **{k: bool(v) for k, v in body.types.items()}}
    db.update("notification_preferences", {"user_id": user["id"]}, changes)
    return _preferences_for(user["id"])


@router.post("/api/notifications/read-all")
def mark_all_read(user: dict = Depends(require_user)):
    unread = [n for n in db.find("notifications", {"user_id": user["id"]}, limit=5000)
              if not n.get("read")]
    for note in unread:
        db.update("notifications", {"id": note["id"]}, {"read": True, "read_at": core.now()})
    return {"marked_read": len(unread), "unread_count": 0}


@router.post("/api/notifications/dispatch")
def dispatch_notifications(user: dict = Depends(require_user)):
    """Manual tick: due reminders + renewal and usage warnings. No background scheduler."""
    emitted = list(_dispatch_reminders(user["id"]))
    existing_keys = {(n.get("meta") or {}).get("dedupe_key")
                     for n in db.find("notifications", {"user_id": user["id"]}, limit=5000)}

    subscription = (db.find_one("subscriptions", {"user_id": user["id"]})
                    or db.find_one("user_subscriptions", {"user_id": user["id"]}) or {})
    renews_at = _parse_ts(subscription.get("current_period_end")
                          or subscription.get("renews_at")
                          or subscription.get("next_billing_at"))
    if renews_at and 0 <= renews_at - core.now() <= 7 * 86400:
        key = f"renewal:{subscription.get('id', '')}:{renews_at}"
        if key not in existing_keys:
            days = max(0, (renews_at - core.now()) // 86400)
            emitted.append(core.notify(
                user["id"], type="billing", severity="warning", title="Plan renews soon",
                message=f"Your {subscription.get('plan_name') or subscription.get('plan', 'plan')}"
                        f" renews in {days} day(s).",
                meta={"dedupe_key": key, "subscription_id": subscription.get("id", "")}))

    usage = subscription.get("usage_percent")
    if usage is None and subscription.get("build_minutes_limit"):
        try:
            usage = (float(subscription.get("build_minutes_used", 0))
                     / float(subscription["build_minutes_limit"]) * 100)
        except (TypeError, ValueError, ZeroDivisionError):
            usage = None
    if usage is not None and float(usage) >= 80:
        key = f"usage:{subscription.get('id', '')}:{int(float(usage) // 10)}"
        if key not in existing_keys:
            emitted.append(core.notify(
                user["id"], type="billing", severity="warning", title="Usage nearing your limit",
                message=f"You have used {float(usage):.0f}% of this period's included build "
                        "minutes.",
                meta={"dedupe_key": key, "usage_percent": round(float(usage), 1)}))

    return {"dispatched": len(emitted), "notifications": emitted}


@router.patch("/api/notifications/{notification_id}")
def patch_notification(notification_id: str, body: NotificationPatchIn,
                       user: dict = Depends(require_user)):
    note = db.find_one("notifications", {"id": notification_id})
    if not note or note.get("user_id") != user["id"]:
        raise HTTPException(404, "notification not found")
    db.update("notifications", {"id": notification_id},
              {"read": bool(body.read), "read_at": core.now() if body.read else None})
    return db.find_one("notifications", {"id": notification_id})


@router.delete("/api/notifications/{notification_id}")
def delete_notification(notification_id: str, user: dict = Depends(require_user)):
    note = db.find_one("notifications", {"id": notification_id})
    if not note or note.get("user_id") != user["id"]:
        raise HTTPException(404, "notification not found")
    db.delete("notifications", {"id": notification_id})
    return {"deleted": notification_id}


# ================================================================ seed data — tutorials

TUTORIALS = [
    {
        "id": "tut-first-repo", "slug": "connect-your-first-repo", "order": 1,
        "title": "Connect your first repository",
        "summary": "Link GitHub or GitLab, pick a branch and let CloudLaunch detect your stack.",
        "level": "beginner", "track": "foundations", "duration_minutes": 8,
        "tags": ["git", "setup", "github"],
        "steps": [
            {"title": "Authorise the provider",
             "body": "Open Settings → Authentication and enable GitHub OAuth. CloudLaunch only "
                     "requests read access to repository metadata and contents; it never asks "
                     "for org-wide admin scopes."},
            {"title": "Pick the repository and branch",
             "body": "Choose the repo, then the branch you want deployed. Most indie projects "
                     "deploy `main` to production and `develop` to a preview environment."},
            {"title": "Confirm the detected stack",
             "body": "Detection reads your lockfile: package-lock.json → node, requirements.txt "
                     "or pyproject.toml → python, go.mod → go. Override it if you vendor deps.",
             "language": "yaml",
             "code": "runtime: node-20\nbuild: npm ci && npm run build\nstart: npm start"},
            {"title": "Enable deploy-on-push",
             "body": "A webhook is registered on your behalf. Every push to the selected branch "
                     "queues a build; you can pause this any time from the project settings."},
        ],
    },
    {
        "id": "tut-one-click", "slug": "one-click-deploy", "order": 2,
        "title": "Your first one-click deploy",
        "summary": "From connected repo to a live URL in under five minutes.",
        "level": "beginner", "track": "foundations", "duration_minutes": 6,
        "tags": ["deployment", "quickstart"],
        "steps": [
            {"title": "Press Deploy",
             "body": "CloudLaunch clones the branch, installs dependencies, runs your build "
                     "command and starts the service behind a managed TLS endpoint."},
            {"title": "Watch the build stream",
             "body": "The log panel streams stdout and stderr. Anything the tutor can explain is "
                     "annotated inline — click an annotation to jump to the matching doc."},
            {"title": "Verify the health check",
             "body": "The first request to /healthz must return 200 within 30 seconds or the "
                     "release is rolled back automatically.",
             "language": "yaml", "code": "health_check:\n  path: /healthz\n  timeout: 30"},
            {"title": "Share the preview URL",
             "body": "Every deployment gets an immutable URL like https://aurora-api-3f2a."
                     "cloudlaunch.app, so you can link a specific build in a bug report."},
        ],
    },
    {
        "id": "tut-env-versioning", "slug": "environment-versioning-walkthrough", "order": 3,
        "title": "Environment versioning walkthrough",
        "summary": "Every variable change is a version you can diff, promote and revert.",
        "level": "intermediate", "track": "shipping", "duration_minutes": 12,
        "tags": ["environments", "config", "secrets"],
        "steps": [
            {"title": "Create a version",
             "body": "Editing any variable creates a new immutable environment version. The "
                     "running deployment keeps pointing at the version it launched with."},
            {"title": "Diff two versions",
             "body": "The diff view shows added, removed and changed keys. Secret values are "
                     "masked — only the fact that a value changed is shown."},
            {"title": "Promote staging to production",
             "body": "Promotion copies a version between environments, skipping keys marked "
                     "environment-specific such as DATABASE_URL."},
            {"title": "Revert a bad change",
             "body": "Reverting pins the environment back to an earlier version and requeues a "
                     "deploy so the running process picks it up."},
        ],
    },
    {
        "id": "tut-rollback", "slug": "rollback-safely", "order": 4,
        "title": "Rollback safely",
        "summary": "What a rollback does to code, config and data — and what it cannot undo.",
        "level": "intermediate", "track": "shipping", "duration_minutes": 10,
        "tags": ["rollback", "incidents", "deployment"],
        "steps": [
            {"title": "Pick the target release",
             "body": "Rollback targets a previous successful deployment. Failed builds are not "
                     "selectable because their artefact was never published."},
            {"title": "Understand the blast radius",
             "body": "Code and environment version revert together. Database migrations do NOT "
                     "revert — write backwards-compatible migrations so a rollback stays safe."},
            {"title": "Set an automatic rollback policy",
             "body": "Trigger a rollback when the health check fails or the error rate crosses a "
                     "threshold within the first N minutes.",
             "language": "yaml",
             "code": "rollback:\n  on_health_check_failure: true\n  error_rate_threshold: 5\n"
                     "  window_minutes: 10"},
            {"title": "Post-incident review",
             "body": "The audit log records who rolled back, from which release to which, and "
                     "why — export it for your incident write-up."},
        ],
    },
    {
        "id": "tut-code-sharing", "slug": "secure-code-sharing", "order": 5,
        "title": "Secure code sharing",
        "summary": "Share a snippet or a whole archive with expiring, permissioned links.",
        "level": "intermediate", "track": "shipping", "duration_minutes": 9,
        "tags": ["sharing", "security", "collaboration"],
        "steps": [
            {"title": "Create a share",
             "body": "Pick files or paste a snippet, then choose an expiry (1 hour to 30 days) "
                     "and whether the link needs a CloudLaunch account."},
            {"title": "Scope the permissions",
             "body": "Viewer links are read-only. Commenter links allow inline notes. Never "
                     "grant edit to a public link."},
            {"title": "Watch for secret leaks",
             "body": "Uploads are scanned for private keys, AWS access keys and bearer tokens; "
                     "matches are blocked before the share becomes reachable."},
            {"title": "Revoke early",
             "body": "Revoking invalidates the link immediately — already-open browser tabs lose "
                     "access on their next request."},
        ],
    },
    {
        "id": "tut-custom-runtimes", "slug": "custom-runtimes", "order": 6,
        "title": "Custom runtimes",
        "summary": "Bring your own Dockerfile when the managed runtimes are not enough.",
        "level": "advanced", "track": "scale", "duration_minutes": 15,
        "tags": ["runtime", "docker", "build"],
        "steps": [
            {"title": "When to go custom",
             "body": "Use a custom image when you need system packages (ffmpeg, poppler), a "
                     "pinned libc, or a language version the managed runtimes do not carry."},
            {"title": "Write the Dockerfile",
             "body": "Pin an explicit base tag, install dependencies in a cached layer, and run "
                     "as a non-root user.",
             "language": "dockerfile",
             "code": "FROM python:3.12.4-slim\nRUN useradd -m app\nWORKDIR /srv\n"
                     "COPY requirements.txt .\nRUN pip install --no-cache-dir -r requirements.txt\n"
                     "COPY . .\nUSER app\nCMD [\"uvicorn\", \"app.main:app\", \"--host\", "
                     "\"0.0.0.0\"]"},
            {"title": "Declare resources",
             "body": "Custom images must declare CPU and memory limits — without them the "
                     "scheduler cannot bin-pack and your container may be OOMKilled."},
            {"title": "Keep builds fast",
             "body": "Order layers from least to most volatile and use the build cache. A 6-min "
                     "build costs 6 build minutes on every push."},
        ],
    },
    {
        "id": "tut-reading-logs", "slug": "reading-deployment-logs", "order": 7,
        "title": "Reading deployment logs",
        "summary": "Decode the four build phases and the errors that show up in each.",
        "level": "beginner", "track": "foundations", "duration_minutes": 11,
        "tags": ["logs", "troubleshooting", "debugging"],
        "steps": [
            {"title": "The four phases",
             "body": "clone → install → build → boot. Knowing which phase failed halves your "
                     "search space: an ENOENT during build is a missing file, during boot it is "
                     "usually a wrong working directory."},
            {"title": "Read the first error, not the last",
             "body": "Build tools print a summary at the end; the actionable cause is almost "
                     "always the first ERROR line."},
            {"title": "Common signatures",
             "body": "ModuleNotFoundError → dependency missing from the manifest. OOMKilled → "
                     "raise the memory limit or lower concurrency. EADDRINUSE → your app hard "
                     "codes a port instead of reading $PORT."},
            {"title": "Let the tutor annotate",
             "body": "Open the tutor panel on a failed deploy to get line-by-line annotations "
                     "with the recommended fix and a link to the right doc."},
        ],
    },
    {
        "id": "tut-cost-basics", "slug": "cost-optimisation-basics", "order": 8,
        "title": "Cost optimisation basics",
        "summary": "Where an indie deployment bill actually goes, and the four cheapest wins.",
        "level": "advanced", "track": "scale", "duration_minutes": 13,
        "tags": ["cost", "billing", "performance"],
        "steps": [
            {"title": "Know your cost drivers",
             "body": "Build minutes, always-on instance hours, egress bandwidth and log "
                     "retention. For most solo projects build minutes dominate early."},
            {"title": "Cache your dependencies",
             "body": "A warm dependency cache typically cuts build time by 40-70%, which is a "
                     "direct reduction in build minutes."},
            {"title": "Right-size the instance",
             "body": "Check the p95 memory graph. If you sit under 40% of the limit for a week, "
                     "drop one size — the scheduler will still absorb spikes."},
            {"title": "Sleep your preview environments",
             "body": "Preview environments can scale to zero after 30 minutes of inactivity and "
                     "cold-start in about two seconds.",
             "language": "yaml",
             "code": "preview:\n  scale_to_zero: true\n  idle_timeout_minutes: 30"},
        ],
    },
]


# ================================================================ seed data — docs

DOCS = [
    {
        "slug": "quickstart-first-deploy", "title": "Quickstart: your first deployment",
        "category": "deployment", "topic": "deployment",
        "tags": ["quickstart", "deploy", "getting-started"],
        "summary": "Connect a repo, choose a region and ship in under five minutes.",
        "related": ["deployment-configuration", "git-integration", "deployment-logs"],
        "content": "# Quickstart\n\n1. Connect a Git provider under Settings → Authentication.\n"
                   "2. Create a project and select the repository plus branch.\n"
                   "3. Confirm the detected runtime, build command and start command.\n"
                   "4. Choose a region close to your users.\n5. Press **Deploy**.\n\n"
                   "The build runs four phases — clone, install, build, boot — and publishes a "
                   "TLS endpoint when the health check returns 200. A first deploy of a small "
                   "Node or Python service typically takes 90-180 seconds.\n\n"
                   "If the boot phase times out, the most common causes are binding to "
                   "127.0.0.1 instead of 0.0.0.0 and ignoring the $PORT variable.",
    },
    {
        "slug": "deployment-configuration", "title": "Deployment configuration reference",
        "category": "deployment", "topic": "deployment_config",
        "tags": ["config", "yaml", "build", "health-check"],
        "summary": "Every key cloudlaunch.yaml understands, with defaults and gotchas.",
        "related": ["runtime-versions", "rollbacks", "environment-variables"],
        "content": "# cloudlaunch.yaml\n\n```yaml\nname: aurora-api\nruntime: python-3.12\n"
                   "region: us-east-1\nbuild: pip install -r requirements.txt\n"
                   "start: uvicorn app.main:app --host 0.0.0.0 --port $PORT\n"
                   "health_check:\n  path: /healthz\n  timeout: 30\nresources:\n  cpu: 0.5\n"
                   "  memory: 512Mi\nrollback:\n  on_health_check_failure: true\n```\n\n"
                   "`name`, `runtime` and `start` are required. `build` may be omitted for "
                   "static sites. `health_check.path` defaults to `/` — set it explicitly, "
                   "because a root route that redirects will fail the check.\n\n"
                   "Always declare `resources`: without limits the scheduler assumes the "
                   "default 256Mi and your process may be OOMKilled under load.",
    },
    {
        "slug": "git-integration", "title": "Git integration",
        "category": "integrations", "topic": "git_connect",
        "tags": ["git", "github", "gitlab", "webhooks", "oauth"],
        "summary": "Connect GitHub, GitLab or Bitbucket and deploy on every push.",
        "related": ["webhooks", "quickstart-first-deploy", "troubleshooting-failed-builds"],
        "content": "# Git integration\n\nCloudLaunch requests the narrowest usable scopes: "
                   "`read:user`, `repo` (contents + metadata) and webhook creation on the single "
                   "repository you select.\n\n## Deploy on push\nWhen enabled we register a push "
                   "webhook on the chosen branch. Each push queues one build; superseded builds "
                   "in the queue are cancelled automatically so you never pay twice for the same "
                   "branch.\n\n## Private submodules\nAdd a deploy key under Project → Git and "
                   "reference it from `.gitmodules` over SSH.\n\n## Monorepos\nSet a root "
                   "directory so the build runs in the right package, and add a path filter so "
                   "unrelated pushes do not trigger a deploy.",
    },
    {
        "slug": "aws-regions", "title": "Regions and data residency",
        "category": "infrastructure", "topic": "regions",
        "tags": ["aws", "regions", "latency", "residency"],
        "summary": "Which region to pick, what it costs and how to move later.",
        "related": ["cost-optimisation", "custom-domains-tls", "sla-and-support"],
        "content": "# Regions\n\n| Region | Location | Typical EU latency | Relative cost |\n"
                   "|---|---|---|---|\n| us-east-1 | N. Virginia | 90ms | 1.00x |\n"
                   "| us-west-2 | Oregon | 140ms | 1.02x |\n| eu-west-1 | Ireland | 15ms | 1.05x "
                   "|\n| eu-central-1 | Frankfurt | 20ms | 1.08x |\n| ap-south-1 | Mumbai | 120ms "
                   "| 1.03x |\n| ap-southeast-2 | Sydney | 260ms | 1.12x |\n\nPick the region "
                   "closest to your **database**, not your users — an extra 80ms per query "
                   "compounds across a request far faster than one extra 80ms round trip.\n\n"
                   "EU regions keep data at rest inside the EEA, which is what you need for a "
                   "GDPR data-residency commitment. Changing region requires a redeploy; "
                   "persistent volumes do not move automatically.",
    },
    {
        "slug": "environment-variables", "title": "Environment variables and secrets",
        "category": "environments", "topic": "environment_vars",
        "tags": ["env", "secrets", "config", "12-factor"],
        "summary": "Declare, scope, version and rotate configuration safely.",
        "related": ["deployment-configuration", "environment-versioning", "secure-code-sharing"],
        "content": "# Environment variables\n\nVariables are scoped per environment "
                   "(development / staging / production) and versioned: each save creates an "
                   "immutable version the running deployment can be pinned to.\n\n## Secrets\n"
                   "Mark a variable secret to encrypt it at rest and mask it everywhere in the "
                   "UI, in logs and in API responses. Secrets can be read by the running process "
                   "only.\n\n## Reserved names\n`PORT`, `HOSTNAME` and `CLOUDLAUNCH_*` are "
                   "injected by the platform and cannot be overridden. Always bind to `$PORT`.\n\n"
                   "## Rotation\nRotate by adding the new value as a second variable, deploying, "
                   "then removing the old one — a single-step swap risks a window where in-flight "
                   "requests hold the stale credential.",
    },
    {
        "slug": "environment-versioning", "title": "Environment versioning and promotion",
        "category": "environments", "topic": "environment_version",
        "tags": ["env", "versioning", "promotion", "diff"],
        "summary": "Diff, promote and revert configuration versions across environments.",
        "related": ["environment-variables", "rollbacks", "deployment-configuration"],
        "content": "# Environment versioning\n\nEvery change to an environment produces version "
                   "N+1. A deployment records the exact version it booted with, so you can always "
                   "answer 'what config was running at 14:32?'.\n\n## Diffing\nThe diff shows "
                   "added / removed / changed keys. Secret values are never rendered — only the "
                   "fact that they changed.\n\n## Promotion\nPromoting staging → production copies "
                   "non-environment-specific keys. Keys flagged `environment_specific` (database "
                   "URLs, webhook secrets) are skipped so you cannot accidentally point production "
                   "at the staging database.\n\n## Reverting\nReverting pins the environment to an "
                   "earlier version and requeues a deploy so the process actually picks it up.",
    },
    {
        "slug": "runtime-versions", "title": "Runtime versions and upgrades",
        "category": "environments", "topic": "runtime_version",
        "tags": ["runtime", "node", "python", "go", "upgrade"],
        "summary": "Supported runtimes, support windows and how to upgrade without downtime.",
        "related": ["custom-runtimes", "deployment-configuration",
                    "troubleshooting-failed-builds"],
        "content": "# Runtime versions\n\nSupported: node-20 (LTS), node-22, python-3.11, "
                   "python-3.12, go-1.22, ruby-3.3, and `custom` for a Dockerfile.\n\n"
                   "Pin the **minor** version in production. `node-20` tracks the latest 20.x "
                   "patch, which is what you want for security fixes; `node` alone would float "
                   "across majors and eventually break you.\n\n## Support window\nA runtime stays "
                   "deployable for 6 months after its upstream end-of-life. You will get warning "
                   "notifications at 90, 30 and 7 days.\n\n## Upgrading\nUpgrade in a preview "
                   "environment first, run your test suite there, then promote. Rollback still "
                   "works across a runtime change because the previous release keeps its own "
                   "image.",
    },
    {
        "slug": "rollbacks", "title": "Rollbacks",
        "category": "deployment", "topic": "rollback",
        "tags": ["rollback", "incident", "release", "recovery"],
        "summary": "One-click revert to any previous successful release — and its limits.",
        "related": ["deployment-configuration", "environment-versioning", "deployment-logs"],
        "content": "# Rollbacks\n\nA rollback re-points traffic at a previous successful "
                   "release's artefact and its environment version. It typically completes in "
                   "10-20 seconds because the image is already cached on the node.\n\n"
                   "## What does NOT roll back\nDatabase migrations, object storage, and anything "
                   "your app wrote to a third-party service. Write forward-compatible migrations: "
                   "add columns before you use them, drop them a release later.\n\n"
                   "## Automatic rollback\n```yaml\nrollback:\n  on_health_check_failure: true\n"
                   "  error_rate_threshold: 5\n  window_minutes: 10\n```\n\n"
                   "Every rollback is written to the audit log with the actor, the source release "
                   "and the target release.",
    },
    {
        "slug": "rbac-roles", "title": "Roles and permissions (RBAC)",
        "category": "security", "topic": "rbac_roles",
        "tags": ["rbac", "roles", "permissions", "team"],
        "summary": "Viewer, deployer and admin — exactly what each role can do.",
        "related": ["api-keys", "audit-log", "billing-and-plans"],
        "content": "# Roles\n\n**viewer** — browse projects, read deployment history and build "
                   "logs, read environment variable *keys* (never secret values), comment on "
                   "shared snippets.\n\n**deployer** (alias: editor) — everything a viewer can do, "
                   "plus trigger and roll back deployments, edit environment variables and build "
                   "settings, connect integrations.\n\n**admin** — everything a deployer can do, "
                   "plus invite/remove/re-role teammates, manage billing and API keys, rename or "
                   "delete the project.\n\nThe project owner is permanently an admin and cannot be "
                   "removed; transfer ownership first. A project must always keep at least one "
                   "admin, so the last admin cannot be demoted.",
    },
    {
        "slug": "api-keys", "title": "API keys",
        "category": "security", "topic": "api_keys",
        "tags": ["api", "keys", "cli", "automation", "tokens"],
        "summary": "Create scoped keys for CI and the CLI, and rotate them safely.",
        "related": ["rbac-roles", "webhooks", "audit-log"],
        "content": "# API keys\n\nKeys look like `clk_...` and are shown exactly once at "
                   "creation — only a SHA-256 hash is stored, so a lost key must be revoked and "
                   "replaced.\n\n## Scopes\n`projects:read`, `deploy:read`, `deploy:write`, "
                   "`logs:read`, `env:write`. Grant the narrowest set that works; a CI key almost "
                   "never needs `env:write`.\n\n## Usage\n```bash\ncurl -H \"Authorization: Bearer "
                   "$CLOUDLAUNCH_KEY\" https://api.cloudlaunch.dev/api/projects\n```\n\n"
                   "## Rotation\nCreate the replacement, update your CI secret, verify a green "
                   "build, then revoke the old key. Every key records `last_used_at` so you can "
                   "spot ones that are safe to delete.",
    },
    {
        "slug": "webhooks", "title": "Webhooks",
        "category": "integrations", "topic": "webhooks",
        "tags": ["webhooks", "events", "signature", "retries"],
        "summary": "Receive deployment events, verify signatures and handle retries.",
        "related": ["git-integration", "api-keys", "deployment-logs"],
        "content": "# Webhooks\n\nSubscribe to `deployment.started`, `deployment.succeeded`, "
                   "`deployment.failed`, `deployment.rolled_back`, `environment.updated` and "
                   "`member.invited`.\n\n## Verifying\nEach POST carries `X-CloudLaunch-Signature: "
                   "sha256=<hex>`, an HMAC of the raw body using your endpoint secret. Compare "
                   "with a constant-time function and reject anything older than five minutes "
                   "(`X-CloudLaunch-Timestamp`).\n\n## Retries\nNon-2xx responses are retried with "
                   "exponential backoff for 24 hours (1m, 5m, 30m, 2h, 6h, 12h). Make your handler "
                   "idempotent — key on the `delivery_id` header.\n\nRespond within 5 seconds; do "
                   "the real work on a queue.",
    },
    {
        "slug": "billing-and-plans", "title": "Billing and plans",
        "category": "billing", "topic": "billing",
        "tags": ["billing", "plans", "invoices", "upgrade", "seats"],
        "summary": "What each plan includes, how proration works and where invoices live.",
        "related": ["cost-optimisation", "sla-and-support", "rbac-roles"],
        "content": "# Billing\n\n| Plan | Price | Seats | Deploys/mo | Build minutes |\n"
                   "|---|---|---|---|---|\n| Free | $0 | 1 | 30 | 200 |\n| Indie | $5 | 3 | 300 | "
                   "1,000 |\n| Studio | $19 | 10 | 1,500 | 5,000 |\n| Scale | $49 | unlimited | "
                   "unlimited | 20,000 |\n\nUpgrades take effect immediately and are prorated for "
                   "the remainder of the period. Downgrades apply at the next renewal so you keep "
                   "what you paid for.\n\nOverage is billed per build minute ($0.004-$0.01 "
                   "depending on plan); you are warned at 80% and 100% of the included allowance. "
                   "Annual billing is two months free. Invoices are downloadable as PDF from "
                   "Billing → History.",
    },
    {
        "slug": "sla-and-support", "title": "SLA and support",
        "category": "billing", "topic": "sla",
        "tags": ["sla", "uptime", "support", "credits"],
        "summary": "Uptime guarantees, response times and how service credits are claimed.",
        "related": ["billing-and-plans", "aws-regions", "troubleshooting-failed-builds"],
        "content": "# SLA\n\nPlatform availability: 99.95% monthly for the deploy, build and "
                   "dashboard APIs (Studio and Scale). Authentication: 99.99% for password and "
                   "magic-link sign-in on all paid plans; OAuth availability follows the upstream "
                   "provider.\n\n## Credits\n10% credit below 99.95%, 25% below 99.5%, 50% below "
                   "99.0%. Claim within 30 days of the incident from Billing → SLA credits.\n\n"
                   "## Support response\nFree: best effort · Indie: 48h · Studio: 12h · Scale: 2h "
                   "via a shared Slack channel. Sev-1 (production down) is acknowledged in 30 "
                   "minutes, 24/7, on Studio and above.",
    },
    {
        "slug": "chunked-uploads", "title": "Chunked uploads",
        "category": "code-sharing", "topic": "chunked_upload",
        "tags": ["upload", "chunked", "resume", "large-files"],
        "summary": "Resumable multi-part uploads for archives larger than 10 MB.",
        "related": ["secure-code-sharing", "api-keys", "troubleshooting-failed-builds"],
        "content": "# Chunked uploads\n\nFiles above 10 MB must be uploaded in chunks. The "
                   "default chunk size is 5 MB; the maximum single archive is 2 GB.\n\n"
                   "## Flow\n1. `POST /api/uploads/init` with `{filename, size, checksum}` → "
                   "returns an `upload_id` and the chunk size.\n2. `PUT` each chunk with its "
                   "`chunk_index`. Chunks may be sent in any order and in parallel (4 concurrent "
                   "is a good default).\n3. `POST /api/uploads/{upload_id}/complete` → the server "
                   "reassembles and verifies the SHA-256 checksum.\n\n## Resuming\nAn interrupted "
                   "upload keeps its already-received chunk list for 24 hours; query the upload to "
                   "learn which indices are missing and send only those.\n\nA checksum mismatch "
                   "fails the whole upload — re-send the offending chunk rather than the file.",
    },
    {
        "slug": "secure-code-sharing", "title": "Secure code sharing",
        "category": "code-sharing", "topic": "code_share",
        "tags": ["sharing", "links", "expiry", "permissions", "security"],
        "summary": "Expiring, permissioned links for snippets and archives.",
        "related": ["chunked-uploads", "rbac-roles", "api-keys"],
        "content": "# Secure code sharing\n\nShares carry three controls: an expiry (1 hour to 30 "
                   "days), an access mode (public link, signed-in users, or named collaborators) "
                   "and a permission level (view or comment).\n\nUploads are scanned for private "
                   "keys, AWS access key ids, and bearer tokens; a match blocks publication and "
                   "tells you the offending file and line.\n\nRevoking a share invalidates the "
                   "link immediately — open tabs lose access on their next request. Every view is "
                   "recorded (who, when, from where) and visible on the share's activity tab.",
    },
    {
        "slug": "troubleshooting-failed-builds", "title": "Troubleshooting failed builds",
        "category": "troubleshooting", "topic": "build_failures",
        "tags": ["errors", "build", "debugging", "exit-code", "npm", "python"],
        "summary": "The eight failures that cause most broken builds, and their fixes.",
        "related": ["deployment-logs", "runtime-versions", "deployment-configuration"],
        "content": "# Troubleshooting failed builds\n\n**ModuleNotFoundError / Cannot find "
                   "module** — the dependency is installed locally but missing from "
                   "requirements.txt or package.json. Commit the lockfile.\n\n"
                   "**npm ERR! code ELIFECYCLE** — your build script exited non-zero. Scroll up: "
                   "the real error is above the npm summary.\n\n**exit code 1 with no message** — "
                   "a linter or test step failed. Run the same command locally with the same "
                   "runtime version.\n\n**ENOENT: no such file or directory** — a path is relative "
                   "to your machine, or the file is gitignored.\n\n**OOMKilled** — the build or "
                   "process exceeded its memory limit. Raise `resources.memory` or lower build "
                   "concurrency.\n\n**permission denied** — the script is not executable "
                   "(`git update-index --chmod=+x`) or you write outside the writable "
                   "directories.\n\n**EADDRINUSE / port already in use** — bind `$PORT`, not a "
                   "hard-coded number.\n\n**connection refused** — a service dependency is not "
                   "reachable from the build sandbox; builds have no access to your private "
                   "database.",
    },
    {
        "slug": "deployment-logs", "title": "Deployment logs",
        "category": "troubleshooting", "topic": "logs",
        "tags": ["logs", "streaming", "retention", "search"],
        "summary": "Stream, filter, search and retain build and runtime logs.",
        "related": ["troubleshooting-failed-builds", "rollbacks", "webhooks"],
        "content": "# Deployment logs\n\nBuild logs stream live and are kept for 30 days (90 on "
                   "Scale). Runtime logs are kept for 7 days on Free and 30 days on paid plans.\n\n"
                   "Filter by level (`debug|info|warn|error`) or by phase (`clone|install|build|"
                   "boot`). Full-text search covers the retained window.\n\nWrite one JSON object "
                   "per line to stdout and the fields become searchable automatically. Never log "
                   "secrets — values that match a known secret pattern are redacted, but the "
                   "redaction is best-effort.\n\nThe tutor can annotate a failed build's logs "
                   "line-by-line with the likely cause and a recommended fix.",
    },
    {
        "slug": "custom-domains-tls", "title": "Custom domains and TLS",
        "category": "infrastructure", "topic": "domains",
        "tags": ["domains", "dns", "tls", "https", "certificates"],
        "summary": "Point your domain at a deployment and get automatic certificates.",
        "related": ["aws-regions", "quickstart-first-deploy", "billing-and-plans"],
        "content": "# Custom domains\n\nAdd the domain in Project → Domains, then create the DNS "
                   "record we show you: a CNAME to `<project>.cloudlaunch.app` for subdomains, or "
                   "the provided A/ALIAS records for an apex domain.\n\nCertificates are issued "
                   "automatically once DNS resolves (usually 1-5 minutes, occasionally up to an "
                   "hour with slow propagation) and renew 30 days before expiry.\n\nHTTPS is "
                   "enforced with a 301 redirect; HSTS is opt-in because it is hard to undo. "
                   "Custom domains require the Indie plan or above.",
    },
    {
        "slug": "cost-optimisation", "title": "Cost optimisation",
        "category": "billing", "topic": "cost",
        "tags": ["cost", "savings", "build-minutes", "scaling"],
        "summary": "Where the money goes and the four changes with the biggest payback.",
        "related": ["billing-and-plans", "aws-regions", "deployment-configuration"],
        "content": "# Cost optimisation\n\nCost drivers, in the order they usually bite an indie "
                   "project: build minutes, always-on instance hours, egress bandwidth, log "
                   "retention.\n\n1. **Cache dependencies** — a warm cache cuts build time 40-70%, "
                   "straight off your build minutes.\n2. **Right-size** — if p95 memory sits under "
                   "40% of the limit for a week, drop one instance size.\n3. **Scale previews to "
                   "zero** — preview environments idle for 30 minutes cost nothing and cold-start "
                   "in ~2s.\n4. **Filter push triggers** — path filters stop docs-only commits "
                   "from burning a full build.\n\nThe analytics page breaks the current period "
                   "down per project so you can see which one is actually expensive.",
    },
    {
        "slug": "audit-log", "title": "Audit log",
        "category": "security", "topic": "audit",
        "tags": ["audit", "compliance", "history", "export"],
        "summary": "Who did what, when, and from where — with CSV/JSON export.",
        "related": ["rbac-roles", "api-keys", "sla-and-support"],
        "content": "# Audit log\n\nEvery privileged action writes an immutable row: actor, action, "
                   "resource, project, IP address, a structured `changes` payload and a UTC "
                   "timestamp.\n\nCategories: authentication, deployment, permission, environment, "
                   "code_share, integration, billing, admin, system.\n\nFilter by actor, category "
                   "or date range and export the result as CSV or JSON (Studio and above). "
                   "Retention is 90 days on Studio and 1 year on Scale. Rows are append-only — "
                   "nothing in the product can edit or delete an audit entry.",
    },
]


# ================================================================ seed data — coaching

COACHES = [
    {
        "id": "coach-lena", "name": "Lena Ortiz", "title": "Deployment coach · ex-SRE",
        "avatar": "LO", "hourly_rate_usd": 90.0, "rating": 4.9, "timezone": "UTC",
        "languages": ["English", "Spanish"],
        "specialties": ["first deploy", "docker", "health checks", "ci/cd"],
        "bio": "Ten years keeping other people's services up. Lena is the person to book "
               "when a build is green but the health check keeps timing out.",
    },
    {
        "id": "coach-toma", "name": "Toma Ilie", "title": "Platform coach · cost & scaling",
        "avatar": "TI", "hourly_rate_usd": 120.0, "rating": 4.7, "timezone": "UTC",
        "languages": ["English", "Romanian"],
        "specialties": ["cost optimisation", "autoscaling", "regions", "observability"],
        "bio": "Helps indie teams cut their bill without cutting reliability — usually by "
               "right-sizing instances and scaling preview environments to zero.",
    },
    {
        "id": "coach-amara", "name": "Amara Nwosu", "title": "Security coach · appsec",
        "avatar": "AN", "hourly_rate_usd": 110.0, "rating": 4.8, "timezone": "UTC",
        "languages": ["English"],
        "specialties": ["secrets", "rbac", "supply chain", "audit"],
        "bio": "Reviews environments and code shares for leaked credentials and over-broad "
               "roles, then leaves you with a checklist you can run yourself.",
    },
]


# ================================================================ seed data — community

CHAT_CHANNELS = [
    {"id": "chan-general", "key": "general", "name": "General", "order": 1,
     "topic": "Introductions, wins and everything that has no better home.",
     "description": "The default room. Say hello, share what you shipped.",
     "member_count": 412},
    {"id": "chan-deploys", "key": "deploys", "name": "Deploys & builds", "order": 2,
     "topic": "Broken builds, health checks, rollbacks.",
     "description": "Paste the failing log line and someone will recognise it.",
     "member_count": 289},
    {"id": "chan-showcase", "key": "showcase", "name": "Showcase", "order": 3,
     "topic": "Ship it and show it.",
     "description": "Live URLs only — feedback welcome, self-promotion encouraged.",
     "member_count": 176},
]

CHAT_SCRIPT = [
    ("chan-general", 0, "Morning all — CloudLaunch just deployed my first side project in "
                        "under three minutes. Still slightly suspicious."),
    ("chan-general", 1, "Welcome! The suspicious feeling wears off around deploy number ten."),
    ("chan-general", 2, "Tip for anyone starting: bind 0.0.0.0 and read $PORT. That one line "
                        "is 90% of the failed first deploys I have seen."),
    ("chan-deploys", 1, "Build is green but the deploy times out at 100%. Health check?"),
    ("chan-deploys", 2, "Almost certainly. Check that your health path returns 200 without a "
                        "redirect — `/` that redirects to `/login` fails the probe."),
    ("chan-deploys", 0, "That was exactly it. Set health_check.path to /healthz and it went "
                        "live first try. Thank you."),
    ("chan-showcase", 2, "Shipped inkwell-web to eu-west-1 this morning: "
                         "https://inkwell-web.cloudlaunch.app"),
    ("chan-showcase", 1, "Nice — the cold start feels instant. What runtime?"),
    ("chan-showcase", 2, "node-20 with a pinned lockfile and npm ci. Build is 41 seconds warm."),
]

FORUM_SEED = [
    {
        "id": "thread-health-check", "channel_id": "chan-deploys", "author": 1,
        "title": "Deploy reaches 100% then fails — what does that actually mean?",
        "tags": ["health-check", "deployment", "timeout"], "views": 214, "solved": True,
        "body": "My build finishes, the log says the container started, and then the deploy "
                "fails a minute later with a health-check timeout. Nothing in my app logs "
                "looks wrong. Where should I be looking?",
        "replies": [
            (2, True, "The health check is a real HTTP request from outside your container. "
                      "Two things break it: binding 127.0.0.1 instead of 0.0.0.0, and a "
                      "health path that redirects. Set `health_check.path` to a route that "
                      "returns a bare 200 and try again."),
            (0, False, "Adding to that — if your app needs the database before it can answer, "
                       "give the check a longer `initial_delay_seconds` rather than removing "
                       "it entirely."),
        ],
    },
    {
        "id": "thread-secrets", "channel_id": "chan-general", "author": 2,
        "title": "Where should API keys live — .env, config file or the environment?",
        "tags": ["secrets", "environment", "security"], "views": 168, "solved": False,
        "body": "I have a Stripe key and a database URL. Right now they are in a committed "
                ".env because that was easiest. I know that is wrong. What is the right "
                "shape on CloudLaunch?",
        "replies": [
            (1, False, "Set them as secret environment variables on the environment. Secret "
                       "values are write-only and redacted from logs and exports, and a "
                       "config change snapshots a new environment version you can roll back "
                       "on its own. Then rotate the key you already committed — it is in "
                       "your git history forever."),
        ],
    },
    {
        "id": "thread-cost", "channel_id": "chan-general", "author": 0,
        "title": "Bill doubled after I added a preview environment per PR",
        "tags": ["cost", "environments", "scaling"], "views": 97, "solved": False,
        "body": "Previews are great but idle ones seem to cost as much as production. Is "
                "there a way to keep them without the bill?",
        "replies": [
            (2, False, "Scale previews to zero after 30 minutes idle — they cold-start in "
                       "about two seconds and cost nothing while asleep. Analytics → cost "
                       "optimisation shows which environments are burning hours."),
        ],
    },
]


def _community_authors() -> list[dict]:
    """Demo user first, then the seeded teammates — skipping anyone not created yet."""
    people = [core.demo_user()] + [db.find_one("users", {"email": email})
                                   for email in core.TEAMMATE_EMAILS]
    return [p for p in people if p]


def _seed_community() -> None:
    authors = _community_authors()
    if not authors:
        return

    if db.count("chat_messages") == 0:
        stamp = core.now() - 6 * 3600
        for offset, (channel_id, author_index, content) in enumerate(CHAT_SCRIPT):
            author = authors[author_index % len(authors)]
            db.insert("chat_messages", {
                "channel_id": channel_id,
                "user_id": author["id"],
                "author_name": _display_name(author),
                "content": content,
                "timestamp": stamp + offset * 420,
                "created_at": core.iso(stamp + offset * 420),
                "edited": False, "flagged": False, "pinned": False, "hidden": False,
            })

    if db.count("forum_threads") == 0:
        stamp = core.now() - 4 * 86400
        for offset, spec in enumerate(FORUM_SEED):
            author = authors[spec["author"] % len(authors)]
            created = stamp + offset * 7200
            thread = db.insert("forum_threads", {
                "id": spec["id"],
                "channel_id": spec["channel_id"],
                "title": spec["title"],
                "body": spec["body"],
                "author_id": author["id"],
                "author_name": _display_name(author),
                "tags": spec["tags"],
                "replies_count": len(spec["replies"]),
                "views": spec["views"],
                "solved": spec["solved"],
                "pinned": offset == 0,
                "hidden": False,
                "created_at": created,
                "updated_at": created + 3600,
            })
            for reply_index, (author_index, is_answer, text) in enumerate(spec["replies"]):
                replier = authors[author_index % len(authors)]
                db.insert("forum_replies", {
                    "thread_id": thread["id"],
                    "author_id": replier["id"],
                    "author_name": _display_name(replier),
                    "body": text,
                    "is_answer": is_answer,
                    "hidden": False,
                    "created_at": created + (reply_index + 1) * 1800,
                })


# ================================================================ seed

def seed() -> None:
    """Idempotent boot seeding — every collection guarded so reboots never duplicate rows."""
    _seed_collection("tutorials", TUTORIALS)
    _seed_collection("docs", DOCS, updated_at=core.iso())
    _seed_collection("coaches", COACHES)
    _seed_collection("chat_channels", CHAT_CHANNELS)
    _seed_community()
