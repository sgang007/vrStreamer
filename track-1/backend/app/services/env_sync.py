"""Environment configuration change detection, validation and pipeline sync.

The product asks for a filesystem watcher over `.env` / `docker-compose.yml`. CloudLaunch
stores those documents in the database (`environment_config_files`, written by
`app.routes.environments`), so the watcher watches *documents*: `ConfigWatcher.poll()`
hashes the effective configuration and compares it with the hash recorded by the last
successful sync. No `watchdog` dependency, no filesystem access, no thread — the seam is
mockable (`set_watcher`) and every result is a pure function of the stored rows.

    watcher = env_sync.watcher()
    watcher.poll(env_id)      -> {changed, hash, previous_hash, changes[], sources[]}

`sync_environment()` is the write path shared by both HTTP surfaces:

    POST /api/environments/{env_id}/sync-env
    POST /api/deployments/{deployment_id}/sync-env

It validates first, records an `env_sync_events` row either way, mirrors the event into the
audit trail (category `environment`) and — on success — stamps the environment as in-sync
and logs a `environment_synced` deployment event so the pipeline shows the config it built
with.

Collections
    environment_config_files  read-only here (owned by app.routes.environments)
    env_sync_events           {id, environment_id, project_id, deployment_id, status,
                               detail, changed_keys, keys, changes, config_hash,
                               previous_hash, errors, warnings, user_id, source,
                               timestamp, created_at}
"""

from __future__ import annotations

import hashlib
import json

from app import core, db
from app.models.environment import ENVIRONMENTS, ENVIRONMENT_VERSIONS  # noqa: F401

CONFIG_FILES = "environment_config_files"
SYNC_EVENTS = "env_sync_events"
BIG_LIMIT = 100_000

SYNC_OK = "success"
SYNC_FAILED = "failed"

# Config documents the watcher understands. Anything else stored against the environment
# still contributes to the hash, it just does not get a friendly label.
WATCHED_PATHS = (".env", ".env.example", "docker-compose.yml", "Dockerfile",
                 "cloudlaunch.yaml")


# ================================================================ config snapshot

def config_of(env: dict) -> dict:
    """The half of an environment that is actually deployed."""
    return {
        "base_runtime_id": env.get("base_runtime_id", ""),
        "libraries": env.get("libraries") or [],
        "env_vars": env.get("env_vars") or [],
        "build_command": env.get("build_command", ""),
        "start_command": env.get("start_command", ""),
    }


def _canonical(cfg: dict, files: list[dict]) -> str:
    """A stable text form of the configuration — the thing we hash."""
    libraries = sorted(((l.get("name") or "").lower(), l.get("version") or "")
                       for l in cfg.get("libraries") or [])
    env_vars = sorted(((v.get("key") or "").upper(), str(v.get("value") or ""),
                       bool(v.get("secret")))
                      for v in cfg.get("env_vars") or [])
    documents = sorted((f.get("path", ""), hashlib.sha256(
        (f.get("content") or "").encode()).hexdigest()) for f in files)
    return json.dumps({
        "base_runtime_id": cfg.get("base_runtime_id", ""),
        "build_command": cfg.get("build_command", ""),
        "start_command": cfg.get("start_command", ""),
        "libraries": libraries,
        "env_vars": env_vars,
        "documents": documents,
    }, sort_keys=True, separators=(",", ":"))


def config_hash(cfg: dict, files: list[dict] | None = None) -> str:
    return hashlib.sha256(_canonical(cfg, files or []).encode()).hexdigest()


def _files_for(environment_id: str) -> list[dict]:
    return db.find(CONFIG_FILES, {"environment_id": environment_id}, limit=500)


def _mask(var: dict) -> str:
    return "••••••••" if var.get("secret") else str(var.get("value") or "")


def diff_config(previous: dict | None, current: dict) -> list[dict]:
    """{kind, name, change, from, to} rows across variables, libraries and commands."""
    if previous is None:
        return [{"kind": "env_var", "name": (v.get("key") or ""), "change": "added",
                 "from": None, "to": _mask(v)} for v in current.get("env_vars") or []] + [
            {"kind": "library", "name": l.get("name", ""), "change": "added",
             "from": None, "to": l.get("version", "")}
            for l in current.get("libraries") or []]

    changes: list[dict] = []
    old_vars = {(v.get("key") or "").upper(): v for v in previous.get("env_vars") or []}
    new_vars = {(v.get("key") or "").upper(): v for v in current.get("env_vars") or []}
    for key, var in new_vars.items():
        if key not in old_vars:
            changes.append({"kind": "env_var", "name": var.get("key", key),
                            "change": "added", "from": None, "to": _mask(var)})
        elif _mask(old_vars[key]) != _mask(var) or \
                bool(old_vars[key].get("secret")) != bool(var.get("secret")):
            changes.append({"kind": "env_var", "name": var.get("key", key),
                            "change": "changed", "from": _mask(old_vars[key]),
                            "to": _mask(var)})
    for key, var in old_vars.items():
        if key not in new_vars:
            changes.append({"kind": "env_var", "name": var.get("key", key),
                            "change": "removed", "from": _mask(var), "to": None})

    old_libs = {(l.get("name") or "").lower(): l for l in previous.get("libraries") or []}
    new_libs = {(l.get("name") or "").lower(): l for l in current.get("libraries") or []}
    for key, lib in new_libs.items():
        if key not in old_libs:
            changes.append({"kind": "library", "name": lib.get("name", key),
                            "change": "added", "from": None, "to": lib.get("version", "")})
        elif (old_libs[key].get("version") or "") != (lib.get("version") or ""):
            changes.append({"kind": "library", "name": lib.get("name", key),
                            "change": "changed", "from": old_libs[key].get("version", ""),
                            "to": lib.get("version", "")})
    for key, lib in old_libs.items():
        if key not in new_libs:
            changes.append({"kind": "library", "name": lib.get("name", key),
                            "change": "removed", "from": lib.get("version", ""), "to": None})

    for field in ("base_runtime_id", "build_command", "start_command"):
        if (previous.get(field) or "") != (current.get(field) or ""):
            changes.append({"kind": "command" if field.endswith("command") else "runtime",
                            "name": field, "change": "changed",
                            "from": previous.get(field, ""), "to": current.get(field, "")})
    return changes


# ================================================================ the watcher seam

class ConfigWatcher:
    """Deterministic, document-backed replacement for a filesystem watcher.

    `poll()` never blocks and never sleeps: it compares the current configuration hash with
    the hash stored on the most recent successful sync event. Subclass and install with
    `set_watcher()` to fake change detection in a test.
    """

    name = "document-config-watcher"

    def snapshot(self, environment_id: str) -> dict:
        env = db.find_one(ENVIRONMENTS, {"id": environment_id}) or {}
        files = _files_for(environment_id)
        cfg = config_of(env)
        return {
            "environment_id": environment_id,
            "config": cfg,
            "files": [{"path": f.get("path", ""), "source": f.get("source", ""),
                       "size_bytes": f.get("size_bytes", 0),
                       "synced_at": f.get("synced_at", 0)} for f in files],
            "watched": [p for p in WATCHED_PATHS
                        if p in {f.get("path", "") for f in files}],
            "hash": config_hash(cfg, files),
            "keys": [v.get("key", "") for v in cfg.get("env_vars") or []],
        }

    def last_sync(self, environment_id: str) -> dict | None:
        rows = [r for r in db.find(SYNC_EVENTS, {"environment_id": environment_id},
                                   limit=BIG_LIMIT)
                if r.get("status") == SYNC_OK]
        return max(rows, key=lambda r: int(r.get("timestamp") or 0)) if rows else None

    def poll(self, environment_id: str) -> dict:
        """Has anything changed since the last successful sync?"""
        snapshot = self.snapshot(environment_id)
        previous = self.last_sync(environment_id)
        previous_hash = (previous or {}).get("config_hash", "")
        previous_config = (previous or {}).get("config")
        changes = diff_config(previous_config, snapshot["config"]) if previous else \
            diff_config(None, snapshot["config"])
        changed_keys = sorted({c["name"] for c in changes if c["kind"] == "env_var"})
        return {
            "environment_id": environment_id,
            "watcher": self.name,
            "changed": bool(previous_hash != snapshot["hash"]),
            "first_sync": previous is None,
            "hash": snapshot["hash"],
            "previous_hash": previous_hash,
            "changes": changes,
            "changed_keys": changed_keys,
            "keys": snapshot["keys"],
            "sources": snapshot["files"],
            "watched_paths": snapshot["watched"],
            "last_synced_at": core.iso(int(previous["timestamp"])) if previous else None,
            "polled_at": core.iso(),
        }

    def describe(self) -> dict:
        return {"watcher": self.name, "live": False, "filesystem": False,
                "watched_paths": list(WATCHED_PATHS)}


_watcher: ConfigWatcher = ConfigWatcher()


def watcher() -> ConfigWatcher:
    return _watcher


def set_watcher(value: ConfigWatcher) -> ConfigWatcher:
    global _watcher
    _watcher = value
    return _watcher


def reset_watcher() -> ConfigWatcher:
    return set_watcher(ConfigWatcher())


def detect_changes(environment_id: str) -> dict:
    """Public alias for `watcher().poll()` — what the sync endpoints report as `changes`."""
    return watcher().poll(environment_id)


# ================================================================ validation

def validate(env: dict, *, service_type: str = "") -> dict:
    """Validate an environment before it is allowed near the pipeline.

    Deferred import on purpose: `app.routes.environments` owns the single validation engine
    and imports this module, so importing it at module scope would be a cycle. The import
    happens at call time, when the router is fully loaded.
    """
    from app.routes.environments import _service_type, validate_config

    return validate_config(config_of(env),
                           service_type=service_type or _service_type(env))


# ================================================================ sync

def _pipeline_targets(env: dict, deployment_id: str = "") -> list[dict]:
    """Deployments that will pick this configuration up on their next build."""
    if deployment_id:
        row = db.find_one("deployments", {"id": deployment_id})
        return [row] if row else []
    rows = db.find("deployments", {"project_id": env.get("project_id", "")},
                   limit=BIG_LIMIT)
    return sorted(rows, key=lambda d: int(d.get("created_at") or 0), reverse=True)[:1]


def sync_environment(env: dict, *, user: dict | None = None, request=None,
                     deployment_id: str = "", source: str = "environment",
                     raise_on_invalid: bool = False) -> dict:
    """Validate the environment config and push it to the deployment pipeline.

    Returns `{synced, changes, validation, event, environment_id, ...}`. When
    `raise_on_invalid` is set an invalid configuration raises 409 instead (that is what the
    existing `POST /api/environments/{env_id}/sync-env` contract does).
    """
    env_id = env.get("id", "")
    project_id = env.get("project_id", "")
    poll = detect_changes(env_id)
    report = validate(env)
    actor = user or {}
    targets = _pipeline_targets(env, deployment_id)

    if not report["valid"]:
        detail = ("Validation blocked the sync: "
                  f"{report['errors'][0]['message']}" if report["errors"]
                  else "Validation blocked the sync")
        event = db.insert(SYNC_EVENTS, {
            "environment_id": env_id,
            "project_id": project_id,
            "deployment_id": deployment_id,
            "status": SYNC_FAILED,
            "detail": detail,
            "changed_keys": poll["changed_keys"],
            "keys": poll["keys"],
            "changes": poll["changes"],
            "config": config_of(env),
            "config_hash": poll["hash"],
            "previous_hash": poll["previous_hash"],
            "errors": report["errors"],
            "warnings": report["warnings"],
            "user_id": actor.get("id", ""),
            "source": source,
            "timestamp": core.now(),
            "created_at": core.iso(),
        })
        core.audit("environment.sync_failed", user=user, resource_type="environment",
                   resource_id=env_id, project_id=project_id,
                   changes={"errors": len(report["errors"]), "source": source,
                            "deployment_id": deployment_id,
                            "changed_keys": poll["changed_keys"]},
                   category="environment", request=request)
        result = {
            "synced": False,
            "status": SYNC_FAILED,
            "environment_id": env_id,
            "deployment_id": deployment_id,
            "changes": poll["changes"],
            "changed_keys": poll["changed_keys"],
            "detection": poll,
            "validation": report,
            "event": event,
            "pipeline": {"triggered": False, "deployments": []},
            "message": detail,
        }
        if raise_on_invalid:
            from fastapi import HTTPException

            raise HTTPException(409, {
                "message": "environment configuration is invalid — fix the blocking "
                           "problems before syncing",
                "validation": report,
                "event_id": event["id"],
                "changes": poll["changes"],
            })
        return result

    detail = (f"Synced {len(env.get('libraries') or [])} librar(ies) and "
              f"{len(poll['keys'])} variable(s) to the "
              f"{env.get('runtime_label') or env.get('base_runtime_id') or 'build'} "
              "pipeline")
    if not poll["changed"]:
        detail += " (no configuration drift detected)"
    event = db.insert(SYNC_EVENTS, {
        "environment_id": env_id,
        "project_id": project_id,
        "deployment_id": deployment_id,
        "status": SYNC_OK,
        "detail": detail,
        "changed_keys": poll["changed_keys"],
        "keys": poll["keys"],
        "changes": poll["changes"],
        "config": config_of(env),
        "config_hash": poll["hash"],
        "previous_hash": poll["previous_hash"],
        "errors": [],
        "warnings": report["warnings"],
        "user_id": actor.get("id", ""),
        "source": source,
        "timestamp": core.now(),
        "created_at": core.iso(),
    })
    db.update(ENVIRONMENTS, {"id": env_id},
              {"config_status": "in_sync", "last_synced_at": core.now(),
               "config_hash": poll["hash"], "updated_at": core.now()})

    for target in targets:
        core.log_event(target.get("id", ""), "environment_synced",
                       project_id=project_id, user_id=actor.get("id", ""),
                       details=detail, status="synced")
    core.audit("environment.synced", user=user, resource_type="environment",
               resource_id=env_id, project_id=project_id,
               changes={"changed_keys": poll["changed_keys"], "source": source,
                        "deployment_id": deployment_id,
                        "warnings": len(report["warnings"]),
                        "config_hash": poll["hash"][:12]},
               category="environment", request=request)
    return {
        "synced": True,
        "status": SYNC_OK,
        "environment_id": env_id,
        "deployment_id": deployment_id,
        "changes": poll["changes"],
        "changed_keys": poll["changed_keys"],
        "detection": poll,
        "validation": report,
        "event": event,
        "pipeline": {"triggered": bool(targets),
                     "deployments": [t.get("id", "") for t in targets]},
        "message": detail,
    }


__all__ = ["ConfigWatcher", "watcher", "set_watcher", "reset_watcher", "detect_changes",
           "config_of", "config_hash", "diff_config", "validate", "sync_environment",
           "WATCHED_PATHS", "SYNC_EVENTS"]
