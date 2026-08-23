"""Startup seeding — every screen must render alive on first load, never empty.

Idempotent: safe to call on every boot. This module seeds the shared workspace (demo user,
teammates, projects, memberships) and then delegates to each feature router's own `seed()`
so feature data lives next to the code that serves it.
"""

import time

from app import core, db
from app.auth import _hash_password, ensure_demo_user
from app.routes import (
    access,
    admin,
    analytics,
    audit,
    codeshare,
    deployments,
    environments,
    integrations,
    metrics,
    onboarding,
    permissions,
    subscriptions,
    tutor,
)

PROJECT_BLUEPRINTS = [
    {
        "id": core.DEMO_PROJECTS[0],
        "name": "aurora-api",
        "description": "FastAPI service powering the Aurora mobile app.",
        "repo_url": "https://github.com/demo/aurora-api",
        "provider": "github",
        "branch": "main",
        "region": "us-east-1",
        "runtime": "python-3.12",
        "service": "container",
    },
    {
        "id": core.DEMO_PROJECTS[1],
        "name": "inkwell-web",
        "description": "React marketing site + blog for Inkwell.",
        "repo_url": "https://github.com/demo/inkwell-web",
        "provider": "github",
        "branch": "main",
        "region": "eu-west-1",
        "runtime": "node-20",
        "service": "static",
    },
    {
        "id": core.DEMO_PROJECTS[2],
        "name": "relay-worker",
        "description": "Background job worker for Relay notifications.",
        "repo_url": "https://gitlab.com/demo/relay-worker",
        "provider": "gitlab",
        "branch": "develop",
        "region": "us-west-2",
        "runtime": "go-1.22",
        "service": "worker",
    },
]

TEAMMATES = [
    {"email": core.TEAMMATE_EMAILS[0], "name": "Maya Chen", "role": "admin"},
    {"email": core.TEAMMATE_EMAILS[1], "name": "Rui Alves", "role": "deployer"},
    {"email": core.TEAMMATE_EMAILS[2], "name": "Sam Okafor", "role": "viewer"},
]


def _ensure_teammates() -> list[dict]:
    users = []
    for spec in TEAMMATES:
        user = db.find_one("users", {"email": spec["email"]})
        if not user:
            user = db.insert("users", {
                "email": spec["email"],
                "name": spec["name"],
                "is_demo": False,
                "is_admin": False,
                "password_hash": _hash_password("cloudlaunch"),
                "created_at": int(time.time()),
            })
        users.append({**user, "seed_role": spec["role"]})
    return users


def _ensure_projects(demo: dict) -> None:
    for blueprint in PROJECT_BLUEPRINTS:
        if db.find_one("projects", {"id": blueprint["id"]}):
            continue
        db.insert("projects", {
            **blueprint,
            "owner_id": demo["id"],
            "status": "active",
            "created_at": int(time.time()),
        })


def _ensure_members(demo: dict, teammates: list[dict]) -> None:
    for project in PROJECT_BLUEPRINTS:
        for mate in teammates:
            if db.find_one("project_members",
                           {"project_id": project["id"], "user_id": mate["id"]}):
                continue
            db.insert("project_members", {
                "project_id": project["id"],
                "user_id": mate["id"],
                "email": mate["email"],
                "name": mate["name"],
                "role": mate["seed_role"],
                "invited_by": demo["id"],
                "created_at": int(time.time()),
            })


def seed_demo_data() -> None:
    demo = ensure_demo_user()
    if not demo.get("is_admin"):
        db.update("users", {"id": demo["id"]}, {"is_admin": True})
        demo = db.find_one("users", {"id": demo["id"]}) or demo
    teammates = _ensure_teammates()
    _ensure_projects(demo)
    _ensure_members(demo, teammates)

    if db.count("items") == 0:
        for title in ("Connect your Git repository", "Pick a runtime environment",
                      "Ship with one click"):
            db.insert("items", {"title": title, "owner_id": demo["id"],
                                "created_at": int(time.time())})


def run() -> None:
    seed_demo_data()
    # metrics/permissions run after deployments: they backfill whatever the deploy
    # seeder left thin (status points, drift events) instead of duplicating it.
    for module in (access, environments, deployments, codeshare, audit, onboarding,
                   integrations, subscriptions, analytics, tutor, metrics, permissions,
                   admin):
        try:
            module.seed()
        except Exception as exc:  # pragma: no cover - a bad seeder must not block boot
            print(f"[seed] {module.__name__} failed: {exc}")
