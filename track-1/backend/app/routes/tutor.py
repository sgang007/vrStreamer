"""AI deployment tutor — preferences, contextual suggestions, chat and adaptive engagement.

The tutor is a deterministic, self-contained advisor: it matches the developer's question
against a keyword-indexed knowledge base and answers with text, follow-up actions and links
into the seeded documentation (`docs`, owned by `app.routes.onboarding`). No external model
and no network call is ever made.

Collections owned here
    tutor_preferences  {id, user_id, enabled, frequency, style, auto_suggest,
                        explain_errors, created_at, updated_at}
    tutor_messages     {id, user_id, session_id, role, content, context, intent,
                        suggestions, sources, response_time_ms, accepted_suggestion,
                        created_at}

`tutor_messages` doubles as the engagement signal: user turns count as interactions, and a
user turn whose text repeats a chip the tutor just offered counts as an accepted suggestion.
GET /api/tutor/engagement turns those counters into the adapted tutoring style the settings
screen explains back to the user.
"""

from __future__ import annotations

import re
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app import core, db
from app.auth import require_user

router = APIRouter(tags=["tutor"])

# ---------------------------------------------------------------- vocabularies

FREQUENCIES = ("off", "low", "medium", "high")
STYLES = ("concise", "detailed", "interactive")

PREFERENCE_DEFAULTS = {
    "enabled": True,
    "frequency": "medium",
    "style": "detailed",
    "auto_suggest": True,
    "explain_errors": True,
}

# The panel maps every studio route onto one of these before it calls us.
CONTEXTS = ("deployment_config", "environment", "code_editor", "git", "logs", "general")


# ================================================================ knowledge base

# Each entry: keywords that select it, the answer (headline paragraph first so the
# `concise` style can stop after one), follow-up chips and supporting doc slugs.
KNOWLEDGE = [
    {
        "intent": "build_failure",
        "keywords": ("fail", "failed", "failing", "error", "broken", "crash", "exit code",
                     "build error", "why did my build"),
        "headline": "Start from the last error line, not the first — the build stops at the "
                    "first non-zero exit code and everything after it is noise.",
        "detail": "Open the deployment, switch the log filter to `error`, and read the "
                  "command that exited non-zero. The three failures I see most often are: a "
                  "dependency that resolves locally but not in a clean container (commit "
                  "your lockfile), a build command that needs a dev dependency you only "
                  "installed in production mode, and a start command that binds 127.0.0.1 "
                  "instead of 0.0.0.0:$PORT — that one builds fine and then times out in the "
                  "health-check phase.",
        "question": "Which phase does it stop in — install, build or health check?",
        "suggestions": [
            {"label": "Open deployments", "route": "/app/deployments"},
            {"label": "Read the failure playbook", "route": "/app/docs/troubleshooting-failed-builds"},
            {"label": "How do I roll back?"},
        ],
        "sources": ["troubleshooting-failed-builds", "deployment-logs"],
    },
    {
        "intent": "environment_vars",
        "keywords": ("env", "environment variable", "variable", "secret", "secrets",
                     "config", ".env", "dotenv"),
        "headline": "Environment variables live on the environment, not the deployment — "
                    "set them once and every future release inherits them.",
        "detail": "Edit them under Environments → your environment → Configuration. Values "
                  "marked secret are write-only: you can replace one but never read it back, "
                  "and it is redacted in logs and exports. Changing a variable creates a new "
                  "environment version, so a bad value can be rolled back on its own without "
                  "touching your code.",
        "question": "Is the variable missing entirely, or present with the wrong value?",
        "suggestions": [
            {"label": "Open environments", "route": "/app/environments"},
            {"label": "Secrets reference", "route": "/app/docs/environment-variables"},
        ],
        "sources": ["environment-variables", "environment-versioning"],
    },
    {
        "intent": "rollback",
        "keywords": ("rollback", "roll back", "revert", "undo", "previous version",
                     "last stable"),
        "headline": "A rollback republishes the last successful release; it never rebuilds, "
                    "so it completes in seconds.",
        "detail": "Open the broken deployment and press Roll back — CloudLaunch repoints "
                  "traffic at the previous healthy image and records a `rolled_back` event on "
                  "both releases. Your recovery policy under Settings can do this "
                  "automatically: `retry_then_rollback` retries first, `rollback_only` skips "
                  "straight to the safe release. Note that a rollback restores the image, not "
                  "the environment config — if a bad variable caused the outage, roll the "
                  "environment version back too.",
        "question": "Do you want the rollback to happen automatically next time?",
        "suggestions": [
            {"label": "Open deployments", "route": "/app/deployments"},
            {"label": "Recovery settings", "route": "/app/settings"},
            {"label": "Rollback guide", "route": "/app/docs/rollbacks"},
        ],
        "sources": ["rollbacks", "deployment-configuration"],
    },
    {
        "intent": "pricing",
        "keywords": ("price", "pricing", "cost", "bill", "billing", "invoice", "plan",
                     "upgrade", "expensive", "cheaper", "seat"),
        "headline": "Plans are priced per project and per seat, and you can change tier "
                    "mid-cycle — upgrades are prorated, downgrades apply at renewal.",
        "detail": "Plans & Billing shows your current usage against the plan limits, every "
                  "invoice, and the payment methods on file. If the bill is the problem "
                  "before the plan is, check Analytics → cost optimisation: idle preview "
                  "environments and oversized memory limits are the two costs indie teams "
                  "most often pay by accident.",
        "question": "Are you trying to compare plans, or to cut what you already spend?",
        "suggestions": [
            {"label": "Compare plans", "route": "/app/pricing"},
            {"label": "Billing docs", "route": "/app/docs/billing-and-plans"},
        ],
        "sources": ["billing-and-plans", "sla-and-support"],
    },
    {
        "intent": "git",
        "keywords": ("git", "github", "gitlab", "branch", "commit", "push", "pull",
                     "merge", "webhook", "repo", "repository"),
        "headline": "Connect the provider once under Authentication; after that a push to "
                    "the tracked branch triggers a deployment through the webhook.",
        "detail": "The Git workspace stages, commits and pushes without leaving the studio, "
                  "and shows which commit each deployment came from. If pushes succeed but "
                  "nothing deploys, the webhook is the suspect: Integrations → your provider "
                  "lists recent deliveries with their status codes, and re-delivering one is "
                  "the fastest way to confirm the signature secret still matches.",
        "question": "Which branch should be the deploy target?",
        "suggestions": [
            {"label": "Open Git workspace", "route": "/app/git"},
            {"label": "Check webhook deliveries", "route": "/app/integrations"},
            {"label": "Git integration docs", "route": "/app/docs/git-integration"},
        ],
        "sources": ["git-integration", "webhooks"],
    },
    {
        "intent": "logs",
        "keywords": ("log", "logs", "trace", "stack trace", "stdout", "stderr", "debug",
                     "annotate"),
        "headline": "Logs stream live while a deployment runs and stay searchable "
                    "afterwards, filtered by level and phase.",
        "detail": "Filter to `error` first, then widen to `warn` for the ten lines before the "
                  "failure — that window almost always contains the cause. With “Explain "
                  "errors in deployment logs” enabled in Settings I annotate recognised error "
                  "signatures inline with the likely fix.",
        "question": "Paste the failing line and I will tell you what it means.",
        "suggestions": [
            {"label": "Open deployments", "route": "/app/deployments"},
            {"label": "Log reference", "route": "/app/docs/deployment-logs"},
        ],
        "sources": ["deployment-logs", "troubleshooting-failed-builds"],
    },
    {
        "intent": "environments",
        "keywords": ("environment", "staging", "production", "promote", "runtime",
                     "version", "provision"),
        "headline": "Environments are versioned: every config change snapshots a new "
                    "version you can diff, promote or roll back independently of code.",
        "detail": "Create one environment per stage, promote a version from staging to "
                  "production once it is proven, and link a version to the Git branch that "
                  "produced it so the audit trail joins config to commits. Runtime upgrades "
                  "are an environment change too — bump the runtime, deploy, and roll the "
                  "version back if the build breaks.",
        "question": "Which stage are you setting up — staging or production?",
        "suggestions": [
            {"label": "Open environments", "route": "/app/environments"},
            {"label": "Versioning guide", "route": "/app/docs/environment-versioning"},
        ],
        "sources": ["environment-versioning", "runtime-versions"],
    },
    {
        "intent": "code_share",
        "keywords": ("share", "sharing", "snippet", "review", "collaborate", "upload",
                     "permission", "rbac", "role"),
        "headline": "Code shares carry their own expiry and per-user permissions, so a "
                    "review link never becomes permanent access.",
        "detail": "Set viewer/editor per recipient, give the link an expiry, and every open "
                  "and edit lands in the share's audit trail. Large files upload in resumable "
                  "chunks — if the connection drops the transfer continues from the last "
                  "acknowledged chunk instead of restarting.",
        "question": "Should the people you share with be able to edit, or only read?",
        "suggestions": [
            {"label": "Open code share", "route": "/app/code-share"},
            {"label": "Sharing security docs", "route": "/app/docs/secure-code-sharing"},
            {"label": "Roles explained", "route": "/app/docs/rbac-roles"},
        ],
        "sources": ["secure-code-sharing", "rbac-roles"],
    },
    {
        "intent": "getting_started",
        "keywords": ("start", "started", "first", "new", "how do i deploy", "quickstart",
                     "setup", "hello"),
        "headline": "Connect a repository, confirm the detected runtime, pick a region, "
                    "deploy — a first release usually takes under three minutes.",
        "detail": "The onboarding checklist walks the same four steps and remembers where "
                  "you stopped. The one setting worth getting right on the first attempt is "
                  "the start command: bind 0.0.0.0 and read $PORT, or the health check will "
                  "fail on a build that is otherwise perfect.",
        "question": "What are you deploying — an API, a static site or a worker?",
        "suggestions": [
            {"label": "Open onboarding", "route": "/app/onboarding"},
            {"label": "Quickstart", "route": "/app/docs/quickstart-first-deploy"},
        ],
        "sources": ["quickstart-first-deploy", "deployment-configuration"],
    },
]

# Used when nothing matches — context still lets us answer usefully.
FALLBACK_BY_CONTEXT = {
    "deployment_config": "build_failure",
    "environment": "environment_vars",
    "code_editor": "code_share",
    "git": "git",
    "logs": "logs",
    "general": "getting_started",
}

KNOWLEDGE_BY_INTENT = {entry["intent"]: entry for entry in KNOWLEDGE}


# ================================================================ suggestion catalogue

SUGGESTIONS = {
    "deployment_config": [
        {"id": "sug-health-check", "title": "Set an explicit health-check path",
         "message": "`health_check.path` defaults to `/`. A root route that redirects fails "
                    "the check and the deploy times out at 100%.",
         "action_route": "/app/docs/deployment-configuration", "action_label": "Config reference"},
        {"id": "sug-resources", "title": "Declare CPU and memory",
         "message": "Without limits the scheduler assumes 256Mi — enough to build, not always "
                    "enough to serve.",
         "action_route": "/app/docs/deployment-configuration", "action_label": "See defaults"},
        {"id": "sug-recovery", "title": "Choose a recovery policy",
         "message": "Retry-then-rollback recovers most failed deploys without you watching.",
         "action_route": "/app/settings", "action_label": "Open settings"},
    ],
    "environment": [
        {"id": "sug-secret-writeonly", "title": "Mark credentials as secret",
         "message": "Secret values are write-only and redacted from logs, exports and diffs.",
         "action_route": "/app/docs/environment-variables", "action_label": "Secrets guide"},
        {"id": "sug-promote", "title": "Promote instead of retyping",
         "message": "Promoting a proven staging version to production keeps the two stages "
                    "diffable.",
         "action_route": "/app/docs/environment-versioning", "action_label": "Versioning guide"},
        {"id": "sug-runtime", "title": "Pin your runtime version",
         "message": "A floating runtime upgrades under you mid-incident. Pin it, then bump it "
                    "deliberately.",
         "action_route": "/app/docs/runtime-versions", "action_label": "Runtime docs"},
    ],
    "code_editor": [
        {"id": "sug-share-expiry", "title": "Give review links an expiry",
         "message": "A share without an expiry is permanent access to your source.",
         "action_route": "/app/docs/secure-code-sharing", "action_label": "Sharing docs"},
        {"id": "sug-validate", "title": "Validate before you share",
         "message": "The scanner flags committed secrets and syntax errors before a reviewer "
                    "sees them.",
         "action_route": "/app/code-share", "action_label": "Open code share"},
    ],
    "git": [
        {"id": "sug-webhook", "title": "Confirm the webhook delivers",
         "message": "Pushes that never deploy are almost always a webhook signature mismatch.",
         "action_route": "/app/integrations", "action_label": "Check deliveries"},
        {"id": "sug-branch", "title": "Deploy from a protected branch",
         "message": "Track a branch that only accepts reviewed merges so a push cannot ship "
                    "by accident.",
         "action_route": "/app/git", "action_label": "Open Git workspace"},
    ],
    "logs": [
        {"id": "sug-filter-error", "title": "Filter to errors first",
         "message": "Read the last non-zero exit, then widen to warnings for the ten lines "
                    "before it.",
         "action_route": "/app/docs/deployment-logs", "action_label": "Log reference"},
        {"id": "sug-explain", "title": "Let me annotate the log",
         "message": "Enable “Explain errors in deployment logs” and I mark recognised failure "
                    "signatures inline.",
         "action_route": "/app/settings", "action_label": "Open settings"},
    ],
    "general": [
        {"id": "sug-quickstart", "title": "Finish the quickstart",
         "message": "Four steps from a connected repo to a live URL.",
         "action_route": "/app/onboarding", "action_label": "Open onboarding"},
    ],
}


# ================================================================ helpers

def _normalise_context(value: str | None) -> str:
    context = (value or "general").strip().lower()
    return context if context in CONTEXTS else "general"


def _preferences_for(user_id: str) -> dict:
    """The caller's tutor preferences, created with defaults on first read."""
    row = db.find_one("tutor_preferences", {"user_id": user_id})
    if row:
        return {**PREFERENCE_DEFAULTS, **row}
    return db.insert("tutor_preferences", {
        "user_id": user_id,
        **PREFERENCE_DEFAULTS,
        "created_at": core.now(),
        "updated_at": core.now(),
    })


def _doc_sources(slugs: list[str]) -> list[dict]:
    """Resolve doc slugs to {slug, title} cards, skipping any the docs seeder lacks."""
    cards = []
    for slug in slugs:
        doc = db.find_one("docs", {"slug": slug})
        if doc:
            cards.append({"slug": slug, "title": doc.get("title", slug)})
    return cards


def _match_intent(message: str, context: str) -> dict:
    """Pick the knowledge entry whose keywords the message hits hardest."""
    text = message.lower()
    best, best_score = None, 0
    for entry in KNOWLEDGE:
        score = sum(len(kw) for kw in entry["keywords"] if kw in text)
        if score > best_score:
            best, best_score = entry, score
    if best is not None:
        return best
    return KNOWLEDGE_BY_INTENT[FALLBACK_BY_CONTEXT.get(context, "getting_started")]


def _compose_reply(entry: dict, style: str) -> str:
    """Shape one knowledge entry into the depth the developer asked for."""
    if style == "concise":
        return entry["headline"]
    if style == "interactive":
        return f"{entry['headline']}\n\n{entry['detail']}\n\n{entry['question']}"
    return f"{entry['headline']}\n\n{entry['detail']}"


def _messages_for(user_id: str) -> list[dict]:
    return db.find("tutor_messages", {"user_id": user_id}, sort=("created_at", 1), limit=1000)


def _last_offered_labels(user_id: str, session_id: str) -> set[str]:
    """Chips shown on the tutor's most recent turn in this session."""
    turns = [m for m in _messages_for(user_id)
             if m.get("session_id") == session_id and m.get("role") == "assistant"]
    if not turns:
        return set()
    return {str(s.get("label", "")).strip().lower()
            for s in (turns[-1].get("suggestions") or []) if s.get("label")}


# ================================================================ schemas

class TutorPreferencesIn(BaseModel):
    enabled: bool | None = None
    frequency: str | None = None
    style: str | None = None
    auto_suggest: bool | None = None
    explain_errors: bool | None = None


class ChatIn(BaseModel):
    message: str
    context: str | None = None
    session_id: str | None = None


class SuggestIn(BaseModel):
    content: str
    language: str | None = None
    context: str | None = None
    error_text: str | None = None
    project_id: str | None = None
    session_id: str | None = None


# ================================================================ preferences

@router.get("/api/user/tutor-preferences")
def get_tutor_preferences(user: dict = Depends(require_user)):
    return _preferences_for(user["id"])


@router.put("/api/user/tutor-preferences")
def update_tutor_preferences(body: TutorPreferencesIn, user: dict = Depends(require_user)):
    supplied = body.model_dump(exclude_none=True)
    if not supplied:
        raise HTTPException(422, "supply at least one preference to update")

    changes: dict = {}
    for key, value in supplied.items():
        if key == "frequency":
            frequency = str(value).strip().lower()
            if frequency not in FREQUENCIES:
                raise HTTPException(422, f"frequency must be one of {', '.join(FREQUENCIES)}")
            changes[key] = frequency
        elif key == "style":
            style = str(value).strip().lower()
            if style not in STYLES:
                raise HTTPException(422, f"style must be one of {', '.join(STYLES)}")
            changes[key] = style
        else:
            changes[key] = bool(value)

    _preferences_for(user["id"])          # ensure the row exists before updating it
    changes["updated_at"] = core.now()
    db.update("tutor_preferences", {"user_id": user["id"]}, changes)
    core.audit("tutor.preferences.update", user=user, resource_type="tutor_preferences",
               resource_id=user["id"], changes=changes, category="system")
    return _preferences_for(user["id"])


# ================================================================ suggestions

@router.get("/api/tutor/suggestions")
def tutor_suggestions(context: str = Query("general"), user: dict = Depends(require_user)):
    """Proactive cards for the surface the developer is looking at right now."""
    prefs = _preferences_for(user["id"])
    if prefs.get("enabled") is False or prefs.get("frequency") == "off":
        return {"items": [], "context": _normalise_context(context), "muted": True}

    key = _normalise_context(context)
    items = [{**card, "context": key} for card in SUGGESTIONS.get(key, SUGGESTIONS["general"])]

    # A real failure outranks any generic tip.
    project_ids = {p["id"] for p in core.visible_projects(user)}
    failed = [d for d in db.find("deployments", {"status": "failed"},
                                 sort=("created_at", -1), limit=20)
              if d.get("project_id") in project_ids]
    if failed and key in ("deployment_config", "logs"):
        latest = failed[0]
        items.insert(0, {
            "id": f"sug-failed-{latest['id']}",
            "context": key,
            "title": "A recent deployment failed",
            "message": f"{latest.get('commit_message') or latest.get('branch') or 'The latest run'} "
                       "did not reach a healthy state. Ask me why and I will read the log with you.",
            "action_route": f"/app/deployments/{latest['id']}",
            "action_label": "Open deployment",
        })

    # Low frequency means critical-only: keep the dynamic card, drop the generic tips.
    if prefs.get("frequency") == "low":
        items = [i for i in items if i["id"].startswith("sug-failed-")]

    return {"items": items, "context": key, "muted": False}


# ================================================================ chat

@router.post("/api/ai/chat")
def ai_chat(body: ChatIn, user: dict = Depends(require_user)):
    started = time.perf_counter()
    message = (body.message or "").strip()
    if not message:
        raise HTTPException(422, "message must not be empty")

    context = _normalise_context(body.context)
    session_id = (body.session_id or "").strip() or f"sess-{core.now()}"
    prefs = _preferences_for(user["id"])

    # Did this turn take up a chip the tutor just offered? That is the acceptance signal.
    accepted = message.lower() in _last_offered_labels(user["id"], session_id)

    db.insert("tutor_messages", {
        "user_id": user["id"], "session_id": session_id, "role": "user",
        "content": message, "context": context, "intent": "",
        "suggestions": [], "sources": [], "response_time_ms": 0,
        "accepted_suggestion": accepted, "created_at": core.now(),
    })

    entry = _match_intent(message, context)
    reply = _compose_reply(entry, prefs.get("style", "detailed"))
    suggestions = [dict(s) for s in entry["suggestions"]]
    sources = _doc_sources(entry["sources"]) if prefs.get("explain_errors", True) else []
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    db.insert("tutor_messages", {
        "user_id": user["id"], "session_id": session_id, "role": "assistant",
        "content": reply, "context": context, "intent": entry["intent"],
        "suggestions": suggestions, "sources": sources, "response_time_ms": elapsed_ms,
        "accepted_suggestion": False, "created_at": core.now(),
    })

    return {
        "session_id": session_id,
        "context": context,
        "intent": entry["intent"],
        "reply": reply,
        "suggestions": suggestions,
        "sources": sources,
        "style": prefs.get("style", "detailed"),
        "response_time_ms": elapsed_ms,
    }


# ================================================================ code suggestions
# The tutor's second surface: instead of a question it reads the file you are editing and
# proposes concrete edits. Same deterministic spirit as the chat — a fixed rule set over the
# text, each rule wired to the KNOWLEDGE entry (and therefore the doc slugs) that explains it.

LANGUAGES = ("dockerfile", "yaml", "env", "python", "javascript", "text")

CATEGORIES = ("security", "reproducibility", "reliability", "performance", "correctness")

SECRET_LITERAL_RE = re.compile(
    r"""(?P<key>[A-Za-z0-9_\-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|apikey"""
    r"""|private[_-]?key|credential)[A-Za-z0-9_\-]*)\s*[:=]\s*(?P<value>["']?[^"'\s,;]+["']?)""",
    re.IGNORECASE)
PLACEHOLDER_HINTS = ("changeme", "change-me", "replace", "your-", "your_", "xxx", "todo",
                     "placeholder", "example", "dummy", "redacted", "***", "<", "null",
                     "none", "process.env", "os.environ", "os.getenv", "getenv")
UNPINNED_PIP_RE = re.compile(r"pip3?\s+install\s+(?P<args>[^\n&|;]+)")
DEPLOY_CALL_RE = re.compile(
    r"(\w+\.)?(deploy|create_deployment|trigger_deploy|publish)\s*\(|"
    r"(requests|httpx)\.(post|put)\s*\(|fetch\s*\(", re.IGNORECASE)


def _detect_language(content: str, hint: str | None) -> str:
    """Trust the caller's hint when it is one we know, otherwise sniff the text."""
    supplied = (hint or "").strip().lower()
    aliases = {"js": "javascript", "node": "javascript", "ts": "javascript",
               "typescript": "javascript", "yml": "yaml", "py": "python",
               "docker": "dockerfile", "dotenv": "env"}
    supplied = aliases.get(supplied, supplied)
    if supplied in LANGUAGES:
        return supplied
    lowered = content.lower()
    if re.search(r"^\s*from\s+\S+", content, re.MULTILINE | re.IGNORECASE) and (
            "run " in lowered or "cmd " in lowered or "copy " in lowered):
        return "dockerfile"
    if re.search(r"^\s*(import|from)\s+\w+|^\s*def\s+\w+\(", content, re.MULTILINE):
        return "python"
    if re.search(r"\b(const|let|var|function|=>|require\()", content):
        return "javascript"
    if re.search(r"^[A-Z][A-Z0-9_]*=", content, re.MULTILINE):
        return "env"
    if re.search(r"^\s*[\w.-]+:\s", content, re.MULTILINE):
        return "yaml"
    return "text"


def _is_placeholder_value(value: str) -> bool:
    text = value.strip().strip("\"'")
    if not text or "$" in text or "{{" in text or len(text) < 6:
        return True
    return any(hint in text.lower() for hint in PLACEHOLDER_HINTS)


def _find_line(lines: list[str], pattern: str, *, regex: bool = False) -> int:
    for index, text in enumerate(lines):
        if (re.search(pattern, text, re.IGNORECASE) if regex
                else pattern.lower() in text.lower()):
            return index + 1
    return 0


def _suggestion(code: str, *, line: int, severity: str, title: str, explanation: str,
                current: str, proposed: str, confidence: float, category: str,
                sources: list[str]) -> dict:
    return {
        "id": f"sug-{code}-{line}",
        "code": code,
        "line": int(line or 0),
        "severity": severity,
        "title": title,
        "explanation": explanation,
        "current": current,
        "proposed": proposed,
        "confidence": round(float(confidence), 2),
        "category": category if category in CATEGORIES else "correctness",
        "sources": sources,
    }


def analyse_code(content: str, language: str) -> list[dict]:
    """Deterministic rule sweep. Returns suggestions ordered by severity then line."""
    lines = content.splitlines()
    out: list[dict] = []
    lowered = content.lower()
    dockerish = language == "dockerfile"

    # ---- Dockerfile: no EXPOSE
    if dockerish and not re.search(r"^\s*EXPOSE\b", content, re.MULTILINE | re.IGNORECASE):
        out.append(_suggestion(
            "missing-expose", line=_find_line(lines, r"^\s*CMD|^\s*ENTRYPOINT", regex=True),
            severity="warning", title="Declare the port with EXPOSE",
            explanation="EXPOSE does not open a port by itself, but CloudLaunch reads it to "
                        "know where to send traffic and where to point the health check. "
                        "Without it the router guesses port 8080, and if your app listens "
                        "anywhere else the deploy times out at the health-check phase even "
                        "though the build succeeded.",
            current="", proposed="EXPOSE 8080", confidence=0.8, category="reliability",
            sources=["deployment-configuration", "quickstart-first-deploy"]))

    # ---- Dockerfile: running as root
    if dockerish:
        user_line = _find_line(lines, r"^\s*USER\b", regex=True)
        root_line = _find_line(lines, r"^\s*USER\s+root\b", regex=True)
        if not user_line or root_line:
            out.append(_suggestion(
                "runs-as-root", line=root_line or _find_line(lines, r"^\s*CMD|^\s*ENTRYPOINT",
                                                             regex=True),
                severity="critical", title="Do not run the container as root",
                explanation="Containers default to uid 0. If anything in your dependency tree "
                            "is exploitable, the attacker lands as root inside the container "
                            "with write access to every file you copied in. Creating an "
                            "unprivileged user costs two lines and is the single highest-value "
                            "hardening change you can make to a Dockerfile.",
                current=lines[root_line - 1].strip() if root_line else "",
                proposed="RUN adduser --system --no-create-home appuser\nUSER appuser",
                confidence=0.85, category="security",
                sources=["rbac-roles", "deployment-configuration"]))

    # ---- unpinned pip install
    for index, text in enumerate(lines):
        match = UNPINNED_PIP_RE.search(text)
        if not match:
            continue
        args = match.group("args")
        packages = [tok for tok in args.split()
                    if tok and not tok.startswith("-") and tok not in ("install",)]
        if not packages or "-r" in args or "--requirement" in args:
            continue
        if all(any(op in pkg for op in ("==", "@", "===")) for pkg in packages):
            continue
        out.append(_suggestion(
            "unpinned-pip-install", line=index + 1, severity="warning",
            title="Pin the versions you pip install",
            explanation="`pip install fastapi` resolves to whatever is newest at build time, "
                        "so the image you ship next month is not the image you tested today — "
                        "and the failure shows up as a mysterious runtime error, not a build "
                        "error. Pin exact versions (or install from a committed "
                        "requirements.txt) so builds are reproducible.",
            current=text.strip(),
            proposed=re.sub(r"pip3?\s+install\s+.*",
                            "pip install --no-cache-dir -r requirements.txt", text.strip()),
            confidence=0.75, category="reproducibility",
            sources=["troubleshooting-failed-builds", "runtime-versions"]))

    # ---- npm install instead of npm ci
    for index, text in enumerate(lines):
        if re.search(r"\bnpm\s+install\b", text, re.IGNORECASE) and "-g" not in text:
            out.append(_suggestion(
                "npm-install-not-ci", line=index + 1, severity="warning",
                title="Use `npm ci` in the build, not `npm install`",
                explanation="`npm install` is allowed to update package-lock.json, so a CI "
                            "build can quietly resolve different dependency versions than your "
                            "laptop did. `npm ci` installs exactly what the lockfile says, "
                            "fails loudly if the lockfile and package.json disagree, and is "
                            "usually faster because it skips resolution entirely.",
                current=text.strip(),
                proposed=re.sub(r"npm\s+install", "npm ci", text.strip(), flags=re.IGNORECASE),
                confidence=0.9, category="reproducibility",
                sources=["troubleshooting-failed-builds", "deployment-configuration"]))

    # ---- missing .dockerignore
    if dockerish and re.search(r"^\s*(COPY|ADD)\s+\.\s", content, re.MULTILINE | re.IGNORECASE) \
            and ".dockerignore" not in lowered:
        out.append(_suggestion(
            "missing-dockerignore",
            line=_find_line(lines, r"^\s*(COPY|ADD)\s+\.\s", regex=True),
            severity="warning", title="Add a .dockerignore before COPY .",
            explanation="`COPY . .` copies everything in the build context — including `.git`, "
                        "`node_modules`, `.venv` and any local `.env`. That bloats the image, "
                        "busts the layer cache on every commit, and can bake your development "
                        "secrets into a published image. A `.dockerignore` fixes all three.",
            current="COPY . .",
            proposed=".dockerignore:\n.git\nnode_modules\n.venv\n__pycache__\n.env",
            confidence=0.7, category="performance",
            sources=["cost-optimisation", "secure-code-sharing"]))

    # ---- floating :latest tags
    for index, text in enumerate(lines):
        if re.search(r":latest\b", text, re.IGNORECASE):
            out.append(_suggestion(
                "latest-tag", line=index + 1, severity="warning",
                title="Pin the image tag instead of `latest`",
                explanation="`latest` is a moving pointer, not a version. A rebuild months "
                            "from now can pull a different base image with a different "
                            "OpenSSL, a different glibc or a removed system package — and the "
                            "diff that broke you is invisible in your git history. Pin an "
                            "explicit tag or a digest.",
                current=text.strip(),
                proposed=re.sub(r":latest\b", ":1.2.3", text.strip(), flags=re.IGNORECASE),
                confidence=0.85, category="reproducibility",
                sources=["runtime-versions", "environment-versioning"]))
        elif dockerish and re.match(r"^\s*FROM\s+\S+\s*$", text, re.IGNORECASE) \
                and ":" not in text and "@" not in text:
            out.append(_suggestion(
                "untagged-base-image", line=index + 1, severity="warning",
                title="The base image has no tag, so it resolves to `latest`",
                explanation="An untagged `FROM` means `:latest`. Same problem as pinning "
                            "`latest` explicitly, but harder to spot in review — write the "
                            "version you actually tested against.",
                current=text.strip(), proposed=f"{text.strip()}:1.2.3",
                confidence=0.8, category="reproducibility",
                sources=["runtime-versions"]))

    # ---- secrets in code
    for index, text in enumerate(lines):
        stripped = text.strip()
        if stripped.startswith("#") or stripped.startswith("//"):
            continue
        match = SECRET_LITERAL_RE.search(text)
        if not match or _is_placeholder_value(match.group("value")):
            continue
        out.append(_suggestion(
            "hardcoded-secret", line=index + 1, severity="critical",
            title=f"`{match.group('key')}` is a hardcoded secret",
            explanation="A literal credential in a file that gets committed is a credential "
                        "you can no longer rotate quietly — it lives in every clone and every "
                        "fork of your history forever. Read it from the environment instead, "
                        "and store the real value as a secret environment variable so it is "
                        "write-only and redacted from logs.",
            current=stripped,
            proposed=f"{match.group('key')} = os.environ[\"{match.group('key').upper()}\"]"
                     if language == "python"
                     else f"{match.group('key')}: ${{{match.group('key').upper()}}}",
            confidence=0.8, category="security",
            sources=["environment-variables", "secure-code-sharing"]))

    # ---- deploy calls without error handling
    guarded = ("try" in lowered and ("except" in lowered or "catch" in lowered)) or \
              ".catch(" in lowered
    if not guarded:
        for index, text in enumerate(lines):
            if not DEPLOY_CALL_RE.search(text):
                continue
            out.append(_suggestion(
                "unhandled-deploy-call", line=index + 1, severity="warning",
                title="Wrap the deploy call in error handling",
                explanation="Network calls to a deploy API fail for boring reasons — a "
                            "timeout, a 429, an expired token. Without a try/except (or a "
                            ".catch) the exception escapes, your script exits non-zero halfway "
                            "through, and you are left not knowing whether the deployment was "
                            "actually created. Catch it, log the response body, and decide "
                            "explicitly whether to retry.",
                current=text.strip(),
                proposed=("try:\n    " + text.strip() +
                          "\nexcept Exception as exc:\n    log.error(\"deploy failed: %s\", exc)"
                          "\n    raise") if language == "python"
                         else ("try {\n  " + text.strip() +
                               "\n} catch (err) {\n  console.error('deploy failed', err);\n"
                               "  throw err;\n}"),
                confidence=0.65, category="reliability",
                sources=["troubleshooting-failed-builds", "rollbacks"]))
            break

    # ---- no healthcheck
    has_health = bool(re.search(r"HEALTHCHECK|health_?check|healthz|readiness|liveness",
                                content, re.IGNORECASE))
    if not has_health and language in ("dockerfile", "yaml"):
        out.append(_suggestion(
            "missing-healthcheck", line=0, severity="warning",
            title="Define a health check",
            explanation="A container that starts is not the same as a service that works. "
                        "Without a health check CloudLaunch marks the release live as soon as "
                        "the process is up, so a service that boots but cannot reach its "
                        "database serves errors to real users instead of being rolled back "
                        "automatically.",
            current="",
            proposed=("HEALTHCHECK --interval=30s CMD curl -f http://localhost:8080/healthz "
                      "|| exit 1") if dockerish
                     else "healthcheck:\n  path: /healthz\n  interval_seconds: 30",
            confidence=0.7, category="reliability",
            sources=["deployment-configuration", "rollbacks"]))

    order = {"critical": 0, "warning": 1, "info": 2}
    out.sort(key=lambda s: (order.get(s["severity"], 3), s["line"]))
    return out


CORRECTIVE_ACTIONS = {
    "missing-expose": {"label": "Add EXPOSE and redeploy",
                       "description": "Declare the port your server binds, then run a "
                                      "deployment to confirm the health check passes.",
                       "command": "echo 'EXPOSE 8080' >> Dockerfile"},
    "runs-as-root": {"label": "Create an unprivileged user",
                     "description": "Add a non-root user to the Dockerfile and rebuild.",
                     "command": "docker build -t app . && docker run --rm app id -u"},
    "unpinned-pip-install": {"label": "Freeze your dependencies",
                             "description": "Generate a pinned requirements.txt from the "
                                            "environment you know works.",
                             "command": "pip freeze > requirements.txt"},
    "npm-install-not-ci": {"label": "Switch the build to npm ci",
                           "description": "Commit package-lock.json and use `npm ci` so the "
                                          "build installs exactly what you tested.",
                           "command": "npm ci"},
    "missing-dockerignore": {"label": "Add a .dockerignore",
                             "description": "Keep .git, node_modules and .env out of the "
                                            "build context.",
                             "command": "printf '.git\\nnode_modules\\n.venv\\n.env\\n' > "
                                        ".dockerignore"},
    "latest-tag": {"label": "Pin the image tag",
                   "description": "Replace `latest` with the explicit version you tested."},
    "untagged-base-image": {"label": "Tag the base image",
                            "description": "Write the version explicitly in the FROM line."},
    "hardcoded-secret": {"label": "Move the secret to the environment",
                         "description": "Set it as a secret environment variable, then rotate "
                                        "the leaked value — it is already in your history.",
                         "command": "git log -S '<the-secret>' --oneline"},
    "unhandled-deploy-call": {"label": "Add error handling",
                              "description": "Catch the exception, log the response body and "
                                             "decide explicitly whether to retry."},
    "missing-healthcheck": {"label": "Add a health check",
                            "description": "Expose /healthz and point the health check at it "
                                           "so bad releases roll back on their own.",
                            "command": "curl -f http://localhost:8080/healthz"},
}


@router.post("/api/ai/suggest")
def ai_suggest(body: SuggestIn, user: dict = Depends(require_user)):
    """Read the developer's file (and the error they are staring at) and propose fixes."""
    started = time.perf_counter()
    content = body.content or ""
    if not content.strip():
        raise HTTPException(422, "content must not be empty")

    context = _normalise_context(body.context)
    language = _detect_language(content, body.language)
    error_text = (body.error_text or "").strip()
    project_id = (body.project_id or "").strip()
    if project_id:
        core.assert_role(user, project_id, "viewer")

    suggestions = analyse_code(content, language)

    # The chat's knowledge base explains *why*, so reuse it rather than a second corpus:
    # the error text (or the code itself) selects the entry whose docs back this review.
    entry = _match_intent(error_text or content, context)

    slugs: list[str] = []
    for slug in [s for sug in suggestions for s in sug["sources"]] + list(entry["sources"]):
        if slug not in slugs:
            slugs.append(slug)

    actions: list[dict] = []
    for sug in suggestions:
        action = CORRECTIVE_ACTIONS.get(sug["code"])
        if action and action["label"] not in {a["label"] for a in actions}:
            actions.append({k: v for k, v in action.items() if v})
    for chip in entry["suggestions"]:
        if chip.get("route") and chip["label"] not in {a["label"] for a in actions}:
            actions.append({"label": chip["label"],
                            "description": f"Open {chip['route']} in the studio."})

    criticals = [s for s in suggestions if s["severity"] == "critical"]
    if suggestions:
        summary = (f"Reviewed {len(content.splitlines())} lines of {language} and found "
                   f"{len(suggestions)} improvement(s), {len(criticals)} of them critical. "
                   f"{suggestions[0]['title']} is the one to fix first.")
    else:
        summary = (f"Reviewed {len(content.splitlines())} lines of {language} and found "
                   "nothing to flag — pinned versions, a non-root user and a health check are "
                   "all in place.")
    if error_text:
        summary += f" On the error you pasted: {entry['headline']}"

    session_id = (body.session_id or "").strip() or "sess-ai-suggest"
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    # Feed the same engagement signal the chat writes, so /api/tutor/engagement stays honest.
    db.insert("tutor_messages", {
        "user_id": user["id"], "session_id": session_id, "role": "user",
        "content": (error_text or content)[:2000], "context": context,
        "intent": "code_review", "suggestions": [], "sources": [],
        "response_time_ms": 0, "accepted_suggestion": False,
        "language": language, "project_id": project_id, "created_at": core.now(),
    })
    db.insert("tutor_messages", {
        "user_id": user["id"], "session_id": session_id, "role": "assistant",
        "content": summary, "context": context, "intent": entry["intent"],
        "suggestions": actions, "sources": _doc_sources(slugs),
        "response_time_ms": elapsed_ms, "accepted_suggestion": False,
        "language": language, "project_id": project_id, "created_at": core.now(),
    })

    return {
        "suggestions": [{k: v for k, v in s.items() if k != "sources"} for s in suggestions],
        "summary": summary,
        "corrective_actions": actions,
        "sources": slugs,
        "language": language,
        "context": context,
        "intent": entry["intent"],
        "response_time_ms": elapsed_ms,
    }


# ================================================================ engagement

@router.get("/api/tutor/engagement")
def tutor_engagement(user: dict = Depends(require_user)):
    """How the developer actually responds — and the style the tutor adapts to because of it."""
    messages = _messages_for(user["id"])
    asked = [m for m in messages if m.get("role") == "user"]
    replies = [m for m in messages if m.get("role") == "assistant"]

    offered = [m for m in replies if m.get("suggestions")]
    accepted = [m for m in asked if m.get("accepted_suggestion")]
    times = [m.get("response_time_ms") or 0 for m in replies if m.get("response_time_ms")]

    acceptance_rate = round(len(accepted) / len(offered), 3) if offered else None
    prefs = _preferences_for(user["id"])
    style = prefs.get("style", "detailed")

    if len(asked) < 3:
        adapted, rationale = style, ("Not enough signal yet — ask a few more questions and I "
                                     "will tune the depth of my answers.")
    elif acceptance_rate is not None and acceptance_rate >= 0.5:
        adapted, rationale = "concise", (
            f"You act on {round(acceptance_rate * 100)}% of the follow-ups I offer, so I lead "
            "with the fix and keep the explanation short.")
    elif acceptance_rate is not None and acceptance_rate < 0.2:
        adapted, rationale = "interactive", (
            "You rarely take the shortcuts I suggest, so I ask a clarifying question first "
            "instead of guessing which one you need.")
    else:
        adapted, rationale = "detailed", (
            "Your questions dig into causes, so I explain the reasoning alongside the fix.")

    return {
        "interactions": len(asked),
        "sessions": len({m.get("session_id") for m in messages if m.get("session_id")}),
        "suggestions_offered": len(offered),
        "suggestions_accepted": len(accepted),
        "acceptance_rate": acceptance_rate,
        "response_time_avg_ms": round(sum(times) / len(times), 1) if times else None,
        "preferred_style": style,
        "adapted_style": adapted,
        "rationale": rationale,
    }


# ================================================================ seed

DEMO_CONVERSATION = [
    ("user", "Why did my build fail?", "logs", "", False),
    ("assistant", "", "logs", "build_failure", False),
    ("user", "How do I roll back?", "logs", "", True),      # took a chip the tutor offered
    ("assistant", "", "logs", "rollback", False),
]


def seed() -> None:
    """A demo user who has already talked to the tutor, so engagement renders alive."""
    user_id = core.demo_user_id()
    if not user_id:
        return
    _preferences_for(user_id)
    if db.count("tutor_messages", {"user_id": user_id}):
        return

    session_id = "sess-demo-tutor"
    stamp = core.now() - 3600
    for offset, (role, content, context, intent, accepted) in enumerate(DEMO_CONVERSATION):
        entry = KNOWLEDGE_BY_INTENT.get(intent)
        db.insert("tutor_messages", {
            "user_id": user_id,
            "session_id": session_id,
            "role": role,
            "content": content or (_compose_reply(entry, "detailed") if entry else ""),
            "context": context,
            "intent": intent,
            "suggestions": [dict(s) for s in entry["suggestions"]] if entry else [],
            "sources": _doc_sources(entry["sources"]) if entry else [],
            "response_time_ms": 120 if role == "assistant" else 0,
            "accepted_suggestion": accepted,
            "created_at": stamp + offset * 45,
        })
