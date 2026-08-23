"""Deployment state synchronisation — git pushes and IDE edits in ONE place.

`app.routes.deployments` used to carry three near-identical copies of "work out what the
project is running versus what the developer actually has": the git webhook, the per
deployment `/sync` endpoint and `GET /api/projects/{id}/deployment-state`. They now all
call this module, so a commit arriving from GitHub and an edit arriving from the IDE
plugin update the *same* record through the *same* drift rules.

Public API (everything else is an implementation detail of these five):

    apply_git_commit(project_id, commit)   a push landed  -> realign + record
    apply_ide_change(project_id, change)   the IDE edited files -> realign + record
    state_for(project_id)                  the current, aggregated state of a project
    history(project_id)                    raw `deployment_state` rows, newest first
    events(project_id)                     the `deployment_sync_events` audit stream

Collections
    deployment_state         {id, project_id, deployment_id, git_commit_hash, git_branch,
                              ide_change_detected, source, synced_at, timestamp, drift}
                             (pre-existing — declared in app.routes.deployments)
    deployment_sync_events   {id, project_id, deployment_id, event_type, source,
                              commit_hash, branch, detail, drift, user_id, timestamp,
                              created_at}   (owned here)

Nothing in this module touches the network: a "git commit" is whatever the webhook parsed
out of the payload, and an "IDE change" is whatever the plugin posted.
"""

from __future__ import annotations

import hashlib
import hmac

from app import core, db

# ---------------------------------------------------------------- collections

STATE = "deployment_state"
SYNC_EVENTS = "deployment_sync_events"
DELIVERIES = "webhook_deliveries"
SECRETS = "webhook_secrets"

BIG_LIMIT = 100_000

#: Where a state transition came from.
SOURCES = ("git", "ide", "deployment", "manual", "seed")

#: Sync event vocabulary (kept small on purpose — the UI groups on it).
EVENT_TYPES = ("git.commit", "ide.change", "deployment.synced", "state.recorded")


def _all(collection: str, flt: dict | None = None) -> list[dict]:
    return db.find(collection, flt, limit=BIG_LIMIT)


def _newest(rows: list[dict], field: str = "timestamp") -> list[dict]:
    return sorted(rows, key=lambda r: int(r.get(field) or 0), reverse=True)


# ================================================================ git payload parsing

def normalize_repo(url: str) -> str:
    """github.com/demo/app, https://github.com/demo/app.git and git@… all compare equal."""
    value = (url or "").strip().lower().rstrip("/")
    for prefix in ("https://", "http://", "ssh://", "git://"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    if value.startswith("git@"):
        value = value[4:].replace(":", "/", 1)
    if value.startswith("www."):
        value = value[4:]
    if value.endswith(".git"):
        value = value[:-4]
    return value


def parse_push(payload: dict, provider_hint: str = "") -> dict:
    """Normalize a GitHub or GitLab push payload into one shape (never raises)."""
    provider = provider_hint
    if not provider:
        provider = "gitlab" if (payload.get("object_kind") or payload.get("project")) \
            else "github"
    repository = payload.get("repository") or {}
    gl_project = payload.get("project") or {}
    repo_url = (repository.get("html_url") or repository.get("clone_url")
                or repository.get("url") or gl_project.get("web_url")
                or gl_project.get("http_url") or "")
    full_name = (repository.get("full_name") or gl_project.get("path_with_namespace")
                 or repository.get("name") or "")
    ref = payload.get("ref") or ""
    branch = ref.split("refs/heads/")[-1] if "refs/heads/" in ref else (ref or "")
    commits = payload.get("commits") or []
    head = payload.get("head_commit") or (commits[-1] if commits else {}) or {}
    author = head.get("author") or {}
    if isinstance(author, dict):
        author_name = author.get("name") or author.get("username") or author.get("email") or ""
    else:
        author_name = str(author)
    return {
        "provider": provider,
        "repo_url": repo_url,
        "full_name": full_name,
        "ref": ref,
        "branch": branch,
        "commit_sha": (head.get("id") or head.get("sha") or payload.get("checkout_sha")
                       or payload.get("after") or ""),
        "commit_message": (head.get("message") or "").strip().splitlines()[0]
        if head.get("message") else "",
        "author": author_name or payload.get("user_name") or (
            (payload.get("pusher") or {}).get("name") if isinstance(payload.get("pusher"), dict)
            else "") or "git",
        "commit_count": len(commits),
        "event": "push",
    }


def match_project(parsed: dict) -> dict:
    """Resolve the push to a project by repo url (or owner/name suffix)."""
    target = normalize_repo(parsed.get("repo_url") or "")
    full_name = (parsed.get("full_name") or "").strip().lower()
    for project in _all("projects"):
        candidate = normalize_repo(project.get("repo_url") or "")
        if not candidate:
            continue
        if target and candidate == target:
            return project
        if full_name and candidate.endswith("/" + full_name):
            return project
    return {}


def webhook_secret(project_id: str) -> str:
    row = db.find_one(SECRETS, {"project_id": project_id})
    return (row or {}).get("secret", "")


def signature_matches(secret: str, raw: bytes, signature: str) -> bool:
    """Constant-time HMAC-SHA256 comparison of a `sha256=…` header."""
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (signature or "").strip())


def record_delivery(parsed: dict, project_id: str, status: str, *, error: str = "",
                    deployment_id: str = "", ts: int | None = None) -> dict:
    ts = ts if ts is not None else core.now()
    return db.insert(DELIVERIES, {
        "provider": parsed.get("provider", "github"),
        "project_id": project_id,
        "event": parsed.get("event", "push"),
        "ref": parsed.get("ref", ""),
        "commit_sha": parsed.get("commit_sha", ""),
        "status": status,
        "payload_summary": f"{parsed.get('commit_count', 0)} commit(s) on "
                           f"{parsed.get('branch') or 'unknown branch'} by "
                           f"{parsed.get('author', 'git')}",
        "error": error,
        "deployment_id": deployment_id,
        "received_at": ts,
        "created_at": core.iso(ts),
    })


# ================================================================ shared lookups

def env_version(env: dict) -> int:
    """The revision number of an environment, whichever field the module stored it in."""
    for key in ("version_number", "version", "environment_version", "revision"):
        if isinstance(env.get(key), int):
            return env[key]
    return 1 if env else 0


def latest_commit(project_id: str, fallback: str = "") -> tuple[str, str]:
    """Latest known commit for a project: newest accepted delivery, else newest deploy."""
    deliveries = [d for d in _all(DELIVERIES, {"project_id": project_id})
                  if d.get("commit_sha")]
    deliveries.sort(key=lambda d: int(d.get("received_at") or 0), reverse=True)
    if deliveries:
        return deliveries[0]["commit_sha"], "webhook"
    deps = _newest(_all("deployments", {"project_id": project_id}), "started_at")
    if deps:
        return deps[0].get("commit_sha", fallback), "deployment"
    return fallback, "none"


def latest_deployment(project_id: str) -> dict:
    deps = _newest(_all("deployments", {"project_id": project_id}), "started_at")
    return deps[0] if deps else {}


def _resolve_deployment(project_id: str, deployment_id: str = "") -> dict:
    if deployment_id:
        return db.find_one("deployments", {"id": deployment_id}) or {}
    return latest_deployment(project_id)


# ================================================================ drift

def deployment_drift(deployment: dict, project: dict) -> tuple[list[dict], str, str]:
    """(drift, latest_commit, commit_source) for one deployment against reality.

    Three signals, in the order a developer notices them: a newer commit exists, the
    environment moved on, or the project was pointed at another region.
    """
    project_id = project.get("id", "") or deployment.get("project_id", "")
    latest, source = latest_commit(project_id, deployment.get("commit_sha", ""))
    drift: list[dict] = []
    if latest and latest != deployment.get("commit_sha"):
        drift.append({"field": "commit_sha",
                      "deployed": (deployment.get("commit_sha") or "")[:7],
                      "latest": latest[:7],
                      "detail": f"the {source} reports a newer commit"})
    env = db.find_one("environments", {"id": deployment.get("environment_id", "")}) or {}
    if env and env_version(env) != int(deployment.get("environment_version") or 0):
        drift.append({"field": "environment_version",
                      "deployed": deployment.get("environment_version"),
                      "latest": env_version(env),
                      "detail": "environment variables changed since this deploy"})
    if project.get("region") and project.get("region") != deployment.get("region"):
        drift.append({"field": "region", "deployed": deployment.get("region"),
                      "latest": project.get("region"),
                      "detail": "the project moved to another region"})
    return drift, latest, source


# ================================================================ writes

def record_sync_event(project_id: str, event_type: str, *, deployment_id: str = "",
                      source: str = "manual", commit_hash: str = "", branch: str = "",
                      detail: str = "", drift: list[dict] | None = None,
                      user_id: str = "") -> dict:
    """Append one immutable sync event. Never raises — telemetry must not fail a request."""
    try:
        return db.insert(SYNC_EVENTS, {
            "project_id": project_id,
            "deployment_id": deployment_id,
            "event_type": event_type if event_type in EVENT_TYPES else "state.recorded",
            "source": source if source in SOURCES else "manual",
            "commit_hash": commit_hash,
            "branch": branch,
            "detail": detail,
            "drift": drift or [],
            "drift_count": len(drift or []),
            "user_id": user_id,
            "timestamp": core.now(),
            "created_at": core.iso(),
        })
    except Exception:  # pragma: no cover - defensive
        return {}


def write_state(project_id: str, *, deployment_id: str = "", git_commit_hash: str = "",
                git_branch: str = "", ide_change_detected: bool = False,
                drift: list[dict] | None = None, source: str = "manual",
                ts: int | None = None) -> dict:
    """Append a `deployment_state` row — the record every surface reads back."""
    ts = int(ts if ts is not None else core.now())
    return db.insert(STATE, {
        "project_id": project_id,
        "deployment_id": deployment_id,
        "git_commit_hash": git_commit_hash,
        "git_branch": git_branch,
        "ide_change_detected": bool(ide_change_detected),
        "source": source if source in SOURCES else "manual",
        "synced_at": core.iso(ts),
        "timestamp": ts,
        "drift": drift or [],
    })


def _mark_deployment(deployment: dict, drift: list[dict], commit: str) -> None:
    """Reflect the freshly computed drift on the deployment row itself."""
    if not deployment:
        return
    db.update("deployments", {"id": deployment["id"]}, {
        "sync_state": "out_of_sync" if drift else "synced",
        "last_synced_commit": commit or deployment.get("commit_sha", ""),
        "last_synced_at": core.now(),
        "updated_at": core.now(),
    })


# ================================================================ public API

def apply_git_commit(project_id: str, commit: dict, *, user_id: str = "") -> dict:
    """Realign a project's deployment state with a git commit that just landed.

    `commit` accepts whatever the webhook parser produced plus an optional
    `deployment_id` when the push already triggered a deploy — in that case the state is
    recorded as *in sync* because the running release IS this commit.
    """
    sha = str(commit.get("commit_sha") or commit.get("sha") or commit.get("id") or "").strip()
    branch = str(commit.get("branch") or "").strip()
    deployment = _resolve_deployment(project_id, str(commit.get("deployment_id") or ""))
    project = db.find_one("projects", {"id": project_id}) or {}

    drift: list[dict] = []
    if deployment and sha and deployment.get("commit_sha") != sha:
        drift.append({"field": "commit_sha",
                      "deployed": (deployment.get("commit_sha") or "")[:7],
                      "latest": sha[:7],
                      "detail": "a newer commit was pushed after this release"})
    state = write_state(
        project_id, deployment_id=deployment.get("id", ""),
        git_commit_hash=sha or deployment.get("commit_sha", ""),
        git_branch=branch or deployment.get("branch", "") or project.get("branch", ""),
        ide_change_detected=False, drift=drift, source="git")
    record_sync_event(
        project_id, "git.commit", deployment_id=deployment.get("id", ""), source="git",
        commit_hash=sha, branch=branch, user_id=user_id, drift=drift,
        detail=(commit.get("commit_message") or f"commit {sha[:7]} on "
                f"{branch or 'the tracked branch'}"))
    _mark_deployment(deployment, drift, sha)
    return state


def apply_ide_change(project_id: str, change: dict, *, user_id: str = "") -> dict:
    """Record an IDE-side edit and re-sync the project's deployment state.

    `change` fields (all optional): deployment_id, files[list[str]], summary, branch,
    commit_sha, dirty (default True — an unsaved/uncommitted workspace).
    """
    deployment = _resolve_deployment(project_id, str(change.get("deployment_id") or ""))
    project = db.find_one("projects", {"id": project_id}) or {}
    files = [str(f) for f in (change.get("files") or []) if str(f).strip()]
    dirty = bool(change.get("dirty", True))
    branch = str(change.get("branch") or deployment.get("branch")
                 or project.get("branch") or "").strip()
    sha = str(change.get("commit_sha") or deployment.get("commit_sha") or "").strip()

    drift, _latest, _source = deployment_drift(deployment, project) if deployment else ([], "", "")
    if dirty:
        listed = ", ".join(files[:5]) + ("…" if len(files) > 5 else "")
        drift = [d for d in drift if d.get("field") != "workspace"]
        drift.append({
            "field": "workspace",
            "deployed": (sha or "")[:7] or "unknown",
            "latest": "uncommitted",
            "detail": (change.get("summary")
                       or (f"{len(files)} uncommitted file(s) in the IDE: {listed}" if files
                           else "the IDE workspace has changes that are not deployed yet")),
        })

    state = write_state(project_id, deployment_id=deployment.get("id", ""),
                        git_commit_hash=sha, git_branch=branch,
                        ide_change_detected=dirty, drift=drift, source="ide")
    record_sync_event(
        project_id, "ide.change", deployment_id=deployment.get("id", ""), source="ide",
        commit_hash=sha, branch=branch, user_id=user_id, drift=drift,
        detail=(change.get("summary")
                or (f"IDE reported {len(files)} changed file(s)" if files
                    else "IDE workspace synchronised")))
    _mark_deployment(deployment, drift, sha)
    return state


def sync_deployment_state(deployment: dict, project: dict, *, user_id: str = "") -> dict:
    """The `/api/deployments/{id}/sync` core: recompute drift and persist the verdict."""
    drift, latest, _source = deployment_drift(deployment, project)
    state = write_state(project.get("id", "") or deployment.get("project_id", ""),
                        deployment_id=deployment.get("id", ""),
                        git_commit_hash=latest or deployment.get("commit_sha", ""),
                        git_branch=deployment.get("branch", ""),
                        ide_change_detected=bool(drift), drift=drift, source="deployment")
    record_sync_event(project.get("id", "") or deployment.get("project_id", ""),
                      "deployment.synced", deployment_id=deployment.get("id", ""),
                      source="deployment", commit_hash=latest,
                      branch=deployment.get("branch", ""), user_id=user_id, drift=drift,
                      detail=f"{len(drift)} drift item(s) against {(latest or '')[:7]}")
    return {"drift": drift, "latest_commit": latest, "state": state,
            "sync_state": "out_of_sync" if drift else "synced"}


def history(project_id: str, limit: int = 0) -> list[dict]:
    """Raw `deployment_state` rows for a project, newest first."""
    rows = _newest(_all(STATE, {"project_id": project_id}))
    return rows[:limit] if limit else rows


def events(project_id: str, limit: int = 50) -> list[dict]:
    """The project's sync-event stream, newest first."""
    return _newest(_all(SYNC_EVENTS, {"project_id": project_id}))[:max(1, limit)]


def state_for(project_id: str) -> dict:
    """The project's current deployment state — one object the IDE panel renders whole."""
    rows = history(project_id)
    latest_state = rows[0] if rows else {}
    deployment = _resolve_deployment(project_id, latest_state.get("deployment_id", ""))
    project = db.find_one("projects", {"id": project_id}) or {}
    commit, source = latest_commit(project_id, deployment.get("commit_sha", ""))

    drift = list(latest_state.get("drift") or [])
    if deployment:
        live, _c, _s = deployment_drift(deployment, project)
        known = {(d.get("field"), str(d.get("latest"))) for d in drift}
        drift += [d for d in live if (d.get("field"), str(d.get("latest"))) not in known]

    return {
        "project_id": project_id,
        "deployment_id": deployment.get("id", "") or latest_state.get("deployment_id", ""),
        "git_commit_hash": latest_state.get("git_commit_hash") or commit
        or deployment.get("commit_sha", ""),
        "git_branch": latest_state.get("git_branch") or deployment.get("branch", "")
        or project.get("branch", ""),
        "latest_commit": commit,
        "latest_commit_source": source,
        "ide_change_detected": bool(latest_state.get("ide_change_detected")),
        "in_sync": not drift,
        "sync_state": "out_of_sync" if drift else (deployment.get("sync_state") or "synced"),
        "drift": drift,
        "drift_count": len(drift),
        "synced_at": latest_state.get("synced_at") or "",
        "timestamp": int(latest_state.get("timestamp") or 0),
        "source": latest_state.get("source", ""),
        "history": rows[:20],
        "events": events(project_id, 20),
        "checked_at": core.iso(),
    }


__all__ = ["STATE", "SYNC_EVENTS", "SOURCES", "EVENT_TYPES", "normalize_repo", "parse_push",
           "match_project", "webhook_secret", "signature_matches", "record_delivery",
           "env_version", "latest_commit", "latest_deployment", "deployment_drift",
           "record_sync_event", "write_state", "apply_git_commit", "apply_ide_change",
           "sync_deployment_state", "history", "events", "state_for"]
