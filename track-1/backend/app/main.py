"""CloudLaunch Studio API — one-click cloud deployment for indie developers.

Every endpoint lives under /api/... (the frontend dev-server proxy depends on it).
Storage goes through the document API in `app.db`; authentication ships working in
`app.auth` (signup/signin/demo/me) and shared RBAC / audit / notification primitives live
in `app.core`.

Feature routers live in `app.routes.*`; each module exposes `router` and an idempotent
`seed()` used by `app.seed` to populate the demo workspace on boot.
"""

import time

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app import db, seed
from app.auth import require_user, router as auth_router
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

db.init_db()   # at import time — TestClient(app) does not fire startup events
seed.run()

app = FastAPI(title="CloudLaunch Studio API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

app.include_router(auth_router)
for _module in (access, deployments, environments, codeshare, audit, onboarding,
                integrations, subscriptions, analytics, tutor, metrics, permissions,
                admin):
    app.include_router(_module.router)


class ItemIn(BaseModel):
    title: str


@app.get("/")
def root():
    return {"service": "cloudlaunch-studio", "docs": "/docs", "health": "/api/health"}


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "cloudlaunch-studio",
        "database": "mongodb" if db.using_mongo() else "sqlite",
        "time": int(time.time()),
    }


@app.get("/api/items")
def list_items():
    return db.find("items", sort=("created_at", -1))


@app.post("/api/items")
def create_item(item: ItemIn, user: dict = Depends(require_user)):
    title = item.title.strip()
    if not title:
        raise HTTPException(422, "title must not be empty")
    return db.insert("items", {"title": title, "owner_id": user["id"],
                               "created_at": int(time.time())})


@app.delete("/api/items/{item_id}")
def delete_item(item_id: str, user: dict = Depends(require_user)):
    db.delete("items", {"id": item_id})
    return {"deleted": item_id}
