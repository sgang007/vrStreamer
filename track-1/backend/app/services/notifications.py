"""Notification dispatch for onboarding milestones, community replies and coaching.

There is deliberately NO Celery, no broker and no thread: the scheduler is ONE mockable
seam — `Dispatcher` — over a document queue, so every test can drive it by hand and every
run is deterministic.

    queue = notifications.dispatcher()
    queue.enqueue(user_id, type="coaching", title="…", send_at=core.now() + 3600)
    queue.run_due()                      # deliver everything whose send_at has arrived

`run_due()` is the whole scheduler. It is called from three places:

    * the manual tick endpoints (`POST /api/notifications/dispatch`,
      `POST /api/coaching/reminders/dispatch`),
    * `schedule(background_tasks, …)` — a FastAPI BackgroundTasks hook so a request that
      *creates* work (booking a session, replying to a thread) drains the queue after the
      response is written instead of blocking it,
    * directly by `dispatch()` for the "notify me now" path.

Per-user preferences (`notification_preferences`, the GET/PUT surface lives in
`app.routes.onboarding`) are honoured on delivery, never on enqueue — a user who re-enables
a category still receives everything queued while it was muted.

Collections owned here
    notification_queue  {id, user_id, type, severity, title, message, meta, send_at,
                         dedupe_key, status, channels, delivered_at, notification_id,
                         suppressed_reason, source, created_at}

`notifications` itself is declared in `app.core` — this service is one writer of it.
"""

from __future__ import annotations

from app import core, db

QUEUE = "notification_queue"
PREFERENCES = "notification_preferences"
BIG_LIMIT = 100_000

# Kept here (not in the router) so the service can honour preferences without importing a
# router; `app.routes.onboarding` imports these names back for its GET/PUT surface.
NOTIFICATION_TYPES = ("deployment", "community", "coaching", "billing", "sla", "security",
                      "permission", "onboarding", "system", "code_share", "environment")
DIGEST_CHOICES = ("off", "daily", "weekly")

DEFAULT_PREFERENCES = {
    "email": True,
    "in_app": True,
    "digest": "weekly",
    "types": {t: True for t in NOTIFICATION_TYPES},
}

QUEUED = "queued"
DELIVERED = "delivered"
SUPPRESSED = "suppressed"


# ================================================================ preferences

def preferences_for(user_id: str) -> dict:
    """The user's notification preferences, created with defaults on first read."""
    row = db.find_one(PREFERENCES, {"user_id": user_id})
    if row:
        types = {**DEFAULT_PREFERENCES["types"], **(row.get("types") or {})}
        return {**DEFAULT_PREFERENCES, **row, "types": types}
    return db.insert(PREFERENCES, {"user_id": user_id, **DEFAULT_PREFERENCES,
                                   "updated_at": core.now()})


def channels_for(user_id: str, kind: str) -> dict:
    """Which channels this user wants for `kind`, and why one is disabled."""
    prefs = preferences_for(user_id)
    allowed_type = bool((prefs.get("types") or {}).get(kind, True))
    return {
        "in_app": bool(prefs.get("in_app", True)) and allowed_type,
        "email": bool(prefs.get("email", True)) and allowed_type,
        "digest": prefs.get("digest", "weekly"),
        "type_enabled": allowed_type,
    }


# ================================================================ the dispatcher seam

class Dispatcher:
    """In-process, document-backed scheduler. Subclass + `set_dispatcher()` to replace."""

    name = "in-process-queue"

    # ---------------------------------------------------------- enqueue

    def enqueue(self, user_id: str, *, type: str = "system", title: str,
                message: str = "", severity: str = "info", meta: dict | None = None,
                send_at: int | None = None, dedupe_key: str = "",
                source: str = "") -> dict:
        """Queue one notification. A repeated `dedupe_key` returns the existing row."""
        if not user_id or not (title or "").strip():
            raise ValueError("notifications need a user_id and a title")
        kind = (type or "system").strip().lower()
        duplicate = self._already_queued(user_id, dedupe_key)
        if duplicate:
            return duplicate
        return db.insert(QUEUE, {
            "user_id": user_id,
            "type": kind,
            "severity": severity if severity in core.SEVERITIES else "info",
            "title": title.strip(),
            "message": (message or "").strip(),
            "meta": meta or {},
            "send_at": int(send_at if send_at is not None else core.now()),
            "dedupe_key": dedupe_key,
            "source": source or kind,
            "status": QUEUED,
            "channels": [],
            "notification_id": "",
            "delivered_at": None,
            "suppressed_reason": "",
            "created_at": core.now(),
        })

    @staticmethod
    def _already_queued(user_id: str, dedupe_key: str) -> dict | None:
        if not dedupe_key:
            return None
        return db.find_one(QUEUE, {"user_id": user_id, "dedupe_key": dedupe_key})

    # ---------------------------------------------------------- deliver

    def deliver(self, item: dict, *, force: bool = False) -> dict:
        """Deliver one queued item, honouring the recipient's preferences."""
        channels = channels_for(item.get("user_id", ""), item.get("type", "system"))
        if not force and not channels["in_app"]:
            reason = ("this notification type is muted in your preferences"
                      if not channels["type_enabled"]
                      else "in-app notifications are switched off in your preferences")
            db.update(QUEUE, {"id": item["id"]},
                      {"status": SUPPRESSED, "suppressed_reason": reason,
                       "channels": ["email"] if channels["email"] else [],
                       "delivered_at": core.now()})
            return {**item, "status": SUPPRESSED, "suppressed_reason": reason,
                    "notification": None}

        note = core.notify(item["user_id"], type=item.get("type", "system"),
                           title=item.get("title", ""), message=item.get("message", ""),
                           severity=item.get("severity", "info"),
                           meta={**(item.get("meta") or {}),
                                 "queue_id": item.get("id", ""),
                                 "dedupe_key": item.get("dedupe_key", "")})
        used = ["in_app"] + (["email"] if channels["email"] else [])
        db.update(QUEUE, {"id": item["id"]},
                  {"status": DELIVERED, "channels": used, "notification_id": note["id"],
                   "delivered_at": core.now(), "suppressed_reason": ""})
        return {**item, "status": DELIVERED, "channels": used,
                "notification_id": note["id"], "notification": note}

    # ---------------------------------------------------------- drain

    def due(self, user_id: str = "", *, now: int | None = None) -> list[dict]:
        stamp = core.now() if now is None else int(now)
        flt = {"status": QUEUED}
        if user_id:
            flt["user_id"] = user_id
        rows = db.find(QUEUE, flt, limit=BIG_LIMIT)
        return sorted([r for r in rows if int(r.get("send_at") or 0) <= stamp],
                      key=lambda r: (int(r.get("send_at") or 0), r.get("created_at", 0)))

    def run_due(self, user_id: str = "", *, now: int | None = None,
                limit: int = 500) -> list[dict]:
        """Deliver every queued item whose `send_at` has arrived. The whole scheduler."""
        return [self.deliver(item) for item in self.due(user_id, now=now)[:max(0, limit)]]

    def describe(self) -> dict:
        return {"dispatcher": self.name, "broker": None, "in_process": True,
                "queued": db.count(QUEUE, {"status": QUEUED})}


_dispatcher: Dispatcher = Dispatcher()


def dispatcher() -> Dispatcher:
    return _dispatcher


def set_dispatcher(value: Dispatcher) -> Dispatcher:
    global _dispatcher
    _dispatcher = value
    return _dispatcher


def reset_dispatcher() -> Dispatcher:
    return set_dispatcher(Dispatcher())


# ================================================================ convenience API

def dispatch(user_id: str, *, type: str = "system", title: str, message: str = "",
             severity: str = "info", meta: dict | None = None, dedupe_key: str = "",
             source: str = "", force: bool = False) -> dict:
    """Enqueue + deliver immediately. Returns the delivery result (`notification` inside)."""
    queue = dispatcher()
    item = queue.enqueue(user_id, type=type, title=title, message=message,
                         severity=severity, meta=meta, dedupe_key=dedupe_key,
                         source=source)
    if item.get("status") != QUEUED:      # deduped onto an already-handled item
        return {**item, "notification": db.find_one(
            "notifications", {"id": item.get("notification_id", "")})}
    return queue.deliver(item, force=force)


def notify(user_id: str, **kwargs) -> dict | None:
    """`dispatch`, but returns the notification document (or None when suppressed)."""
    return dispatch(user_id, **kwargs).get("notification")


def schedule(background_tasks, user_id: str = "", *, now: int | None = None) -> None:
    """FastAPI BackgroundTasks hook — drain the queue once the response is on the wire."""
    if background_tasks is None:
        dispatcher().run_due(user_id, now=now)
        return
    background_tasks.add_task(_drain, user_id, now)


def _drain(user_id: str = "", now: int | None = None) -> None:
    try:
        dispatcher().run_due(user_id, now=now)
    except Exception:  # pragma: no cover - a background drain must never crash a request
        pass


def pending(user_id: str = "") -> list[dict]:
    flt = {"status": QUEUED}
    if user_id:
        flt["user_id"] = user_id
    return db.find(QUEUE, flt, sort=("send_at", 1), limit=BIG_LIMIT)


def history(user_id: str, limit: int = 50) -> list[dict]:
    rows = db.find(QUEUE, {"user_id": user_id}, sort=("created_at", -1), limit=BIG_LIMIT)
    return rows[:max(1, min(500, limit))]


# ================================================================ product events
# One function per product moment, so every call site phrases the same event identically.

def onboarding_milestone(user: dict, *, step_key: str, title: str, message: str,
                         meta: dict | None = None, completed: bool = False,
                         background_tasks=None) -> dict | None:
    """Fired when a wizard step (or the whole wizard) is completed."""
    result = dispatch(user.get("id", ""), type="onboarding",
                      severity="success" if completed else "info",
                      title=title, message=message,
                      meta={"step_key": step_key, "milestone": True, **(meta or {})},
                      dedupe_key=f"onboarding:{user.get('id', '')}:{step_key}",
                      source="onboarding")
    schedule(background_tasks, user.get("id", ""))
    return result.get("notification")


def community_reply(recipient_id: str, *, actor_name: str, thread_id: str,
                    thread_title: str, reply_id: str, accepted: bool = False,
                    background_tasks=None) -> dict | None:
    """Fired when someone replies to (or accepts an answer on) a forum thread."""
    if not recipient_id:
        return None
    if accepted:
        title, message, severity = ("Your answer was accepted",
                                    f"“{thread_title}” is now marked solved.", "success")
    else:
        title, message, severity = ("New reply on your thread",
                                    f"{actor_name} replied to “{thread_title}”.", "info")
    result = dispatch(recipient_id, type="community", severity=severity, title=title,
                      message=message,
                      meta={"thread_id": thread_id, "reply_id": reply_id,
                            "accepted": accepted},
                      dedupe_key=f"community:{reply_id}:{'accept' if accepted else 'reply'}",
                      source="community")
    schedule(background_tasks, recipient_id)
    return result.get("notification")


def coaching_update(user_id: str, *, session_id: str, title: str, message: str,
                    severity: str = "info", meta: dict | None = None,
                    send_at: int | None = None, dedupe_key: str = "",
                    background_tasks=None) -> dict | None:
    """Booking confirmations, cancellations and reminders.

    A `send_at` in the future queues the notification instead of delivering it — that is how
    coaching reminders are scheduled without a broker.
    """
    if not user_id:
        return None
    queue = dispatcher()
    item = queue.enqueue(user_id, type="coaching", severity=severity, title=title,
                         message=message, meta={"session_id": session_id, **(meta or {})},
                         send_at=send_at, dedupe_key=dedupe_key, source="coaching")
    if int(item.get("send_at") or 0) > core.now():
        schedule(background_tasks, user_id)
        return None
    result = queue.deliver(item) if item.get("status") == QUEUED else item
    schedule(background_tasks, user_id)
    return result.get("notification")


__all__ = ["Dispatcher", "dispatcher", "set_dispatcher", "reset_dispatcher", "dispatch",
           "notify", "schedule", "pending", "history", "preferences_for", "channels_for",
           "onboarding_milestone", "community_reply", "coaching_update",
           "NOTIFICATION_TYPES", "DIGEST_CHOICES", "DEFAULT_PREFERENCES", "QUEUE"]
