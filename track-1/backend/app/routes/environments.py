"""Versioned runtime environments + the custom runtime environment builder.

This module owns everything about *what a project runs on*: the runtime base catalogue,
starter templates, per-project environment configuration, an immutable version history,
git linking, config-file import/export, the validation engine that produces actionable
feedback, provisioning records and the IDE sync contract.

Collections owned here
    runtime_bases            {id, language, version, label, image, default_libraries,
                              size_mb, eol_date, recommended, service_type}
    runtime_versions         {id, base_runtime_id, version_number, libraries, changelog,
                              released_at, is_latest, created_at}
    custom_runtimes          {id, project_id, base_version_id, name, custom_libraries,
                              revision, created_by, created_at, updated_at}
    custom_runtime_history   {id, custom_runtime_id, revision, name, base_version_id,
                              custom_libraries, change_summary, changed_by, changed_at}
    environment_templates    {id, name, language, framework, base_runtime_id, description,
                              is_public, libraries, env_vars, dockerfile, icon, popularity}
    environments             {id, project_id, name, base_runtime_id, runtime_label,
                              template_id, libraries, env_vars, build_command,
                              start_command, dockerfile, status, current_version_id,
                              git_branch, git_commit_hash, config_status, last_synced_at,
                              created_at, updated_at, created_by}
    environment_versions     {id, environment_id, project_id, version_number, label,
                              base_runtime_id, libraries, env_vars, build_command,
                              start_command, change_summary, git_branch, git_commit_hash,
                              rolled_back_from, created_at, created_by, is_current}
    environment_git_links    {id, environment_id, version_id, project_id, git_branch,
                              git_commit_hash, linked_by, linked_at}
    environment_config_files {id, environment_id, project_id, path, content, parsed,
                              synced_at, source}
    env_sync_events          {id, environment_id, project_id, status, detail,
                              changed_keys, timestamp}
    environment_provisions   {id, project_id, environment_id, version_id, deployment_id,
                              git_commit_hash, status, libraries_installed,
                              duration_seconds, provisioned_at}
    environment_ide_syncs    {id, environment_id, plugin_id, user_id, version_id,
                              version_number, synced_at}

Everything is offline: the "git adapter" and the config-file importer generate deterministic
content from the project + runtime, no network call is ever made.

RBAC follows app.core: reads need viewer, writes need editor/deployer, deletes need admin.
Secret environment-variable values are masked for viewers (they may read keys, not values).
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import core, db
from app.auth import require_user

router = APIRouter(tags=["environments"])

ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# semver-ish: 1, 1.2, 1.2.3, 1.2.3-rc.1, ^1.2, ~1.2.3, >=1.0, 1.x, latest, *
VERSION_RE = re.compile(
    r"^\s*(?:latest|\*|(?:[~^]|[><]=?|==?)?\s*v?\d+(?:\.(?:\d+|[xX*]))*"
    r"(?:[-+][0-9A-Za-z][0-9A-Za-z.\-]*)?)\s*$"
)
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
SECRET_HINTS = ("SECRET", "TOKEN", "PASSWORD", "PASSWD", "APIKEY", "API_KEY", "PRIVATE",
                "DSN", "WEBHOOK", "CREDENTIAL")
MASK = "•" * 8

SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

ENV_STATUSES = ("draft", "active", "archived")


# ================================================================ runtime catalogue

RUNTIME_BASES = [
    {"id": "python-3.12", "language": "python", "version": "3.12", "label": "Python 3.12",
     "image": "cloudlaunch/python:3.12-slim", "size_mb": 128, "eol_date": "2028-10-02",
     "recommended": True, "service_type": "container",
     "default_libraries": [{"name": "pip", "version": "24.2"},
                           {"name": "setuptools", "version": "73.0.1"}]},
    {"id": "python-3.11", "language": "python", "version": "3.11", "label": "Python 3.11",
     "image": "cloudlaunch/python:3.11-slim", "size_mb": 124, "eol_date": "2027-10-24",
     "recommended": False, "service_type": "container",
     "default_libraries": [{"name": "pip", "version": "24.2"},
                           {"name": "setuptools", "version": "73.0.1"}]},
    {"id": "python-3.10", "language": "python", "version": "3.10", "label": "Python 3.10",
     "image": "cloudlaunch/python:3.10-slim", "size_mb": 120, "eol_date": "2026-10-04",
     "recommended": False, "service_type": "container",
     "default_libraries": [{"name": "pip", "version": "24.0"},
                           {"name": "setuptools", "version": "69.5.1"}]},
    {"id": "node-22", "language": "node", "version": "22", "label": "Node.js 22",
     "image": "cloudlaunch/node:22-alpine", "size_mb": 142, "eol_date": "2027-04-30",
     "recommended": False, "service_type": "web",
     "default_libraries": [{"name": "npm", "version": "10.8.2"}]},
    {"id": "node-20", "language": "node", "version": "20", "label": "Node.js 20 (LTS)",
     "image": "cloudlaunch/node:20-alpine", "size_mb": 138, "eol_date": "2027-04-30",
     "recommended": True, "service_type": "web",
     "default_libraries": [{"name": "npm", "version": "10.8.1"}]},
    {"id": "node-18", "language": "node", "version": "18", "label": "Node.js 18",
     "image": "cloudlaunch/node:18-alpine", "size_mb": 134, "eol_date": "2025-04-30",
     "recommended": False, "service_type": "web",
     "default_libraries": [{"name": "npm", "version": "9.8.1"}]},
    {"id": "go-1.22", "language": "go", "version": "1.22", "label": "Go 1.22",
     "image": "cloudlaunch/go:1.22-bookworm", "size_mb": 96, "eol_date": "2027-02-06",
     "recommended": True, "service_type": "worker", "default_libraries": []},
    {"id": "go-1.21", "language": "go", "version": "1.21", "label": "Go 1.21",
     "image": "cloudlaunch/go:1.21-bookworm", "size_mb": 94, "eol_date": "2025-08-13",
     "recommended": False, "service_type": "worker", "default_libraries": []},
    {"id": "ruby-3.3", "language": "ruby", "version": "3.3", "label": "Ruby 3.3",
     "image": "cloudlaunch/ruby:3.3-slim", "size_mb": 156, "eol_date": "2027-03-31",
     "recommended": True, "service_type": "web",
     "default_libraries": [{"name": "bundler", "version": "2.5.11"}]},
    {"id": "bun-1.1", "language": "bun", "version": "1.1", "label": "Bun 1.1",
     "image": "cloudlaunch/bun:1.1", "size_mb": 108, "eol_date": "2027-01-31",
     "recommended": True, "service_type": "web", "default_libraries": []},
    {"id": "deno-1.44", "language": "deno", "version": "1.44", "label": "Deno 1.44",
     "image": "cloudlaunch/deno:1.44", "size_mb": 112, "eol_date": "2026-06-01",
     "recommended": False, "service_type": "web", "default_libraries": []},
    {"id": "deno-2.0", "language": "deno", "version": "2.0", "label": "Deno 2.0",
     "image": "cloudlaunch/deno:2.0", "size_mb": 118, "eol_date": "2028-01-31",
     "recommended": True, "service_type": "web", "default_libraries": []},
    {"id": "java-21", "language": "java", "version": "21", "label": "Java 21 (LTS)",
     "image": "cloudlaunch/temurin:21-jre", "size_mb": 246, "eol_date": "2031-09-30",
     "recommended": True, "service_type": "container",
     "default_libraries": [{"name": "gradle", "version": "8.9"}]},
]

# Cloud regions the deployment gate checks a runtime against (fully local table).
REGIONS = {
    "us-east-1": {"name": "US East (N. Virginia)", "edge": False,
                  "languages": ["python", "node", "go", "ruby", "bun", "deno", "java"]},
    "us-west-2": {"name": "US West (Oregon)", "edge": False,
                  "languages": ["python", "node", "go", "ruby", "bun", "deno", "java"]},
    "eu-west-1": {"name": "EU West (Ireland)", "edge": False,
                  "languages": ["python", "node", "go", "ruby", "bun", "deno", "java"]},
    "eu-central-1": {"name": "EU Central (Frankfurt)", "edge": False,
                     "languages": ["python", "node", "go", "ruby", "java"]},
    "ap-south-1": {"name": "Asia Pacific (Mumbai)", "edge": False,
                   "languages": ["python", "node", "go", "java"]},
    "ap-southeast-2": {"name": "Asia Pacific (Sydney)", "edge": False,
                       "languages": ["python", "node", "go", "ruby"]},
    "edge-global": {"name": "Global Edge Network", "edge": True, "max_image_mb": 150,
                    "languages": ["node", "bun", "deno"]},
}

# Library -> ecosystem, used to catch "this package cannot run on that runtime".
LIBRARY_LANGUAGES = {
    "django": "python", "flask": "python", "fastapi": "python", "uvicorn": "python",
    "gunicorn": "python", "celery": "python", "sqlalchemy": "python", "pydantic": "python",
    "numpy": "python", "pandas": "python", "alembic": "python", "asyncpg": "python",
    "next": "node", "react": "node", "react-dom": "node", "express": "node", "vite": "node",
    "typescript": "node", "tailwindcss": "node", "webpack": "node", "eslint": "node",
    "rails": "ruby", "sidekiq": "ruby", "puma": "ruby", "rspec": "ruby",
    "spring-boot": "java", "hibernate-core": "java",
    "hono": "bun", "fresh": "deno",
}

# Minimum runtime version a library major needs — the actionable-feedback core.
COMPATIBILITY = [
    {"library": "django", "library_min": "5.0", "language": "python", "runtime_min": "3.10",
     "note": "Django 5.x requires Python 3.10 or newer."},
    {"library": "django", "library_min": "4.0", "language": "python", "runtime_min": "3.8",
     "note": "Django 4.x requires Python 3.8 or newer."},
    {"library": "fastapi", "library_min": "0.100.0", "language": "python", "runtime_min": "3.8",
     "note": "FastAPI 0.100+ is built on Pydantic v2 and requires Python 3.8 or newer."},
    {"library": "pydantic", "library_min": "2.0", "language": "python", "runtime_min": "3.8",
     "note": "Pydantic v2 requires Python 3.8 or newer."},
    {"library": "numpy", "library_min": "2.0", "language": "python", "runtime_min": "3.9",
     "note": "NumPy 2.x requires Python 3.9 or newer."},
    {"library": "sqlalchemy", "library_min": "2.0", "language": "python", "runtime_min": "3.7",
     "note": "SQLAlchemy 2.x requires Python 3.7 or newer."},
    {"library": "next", "library_min": "15.0", "language": "node", "runtime_min": "18.18",
     "note": "Next.js 15 requires Node.js 18.18 or newer."},
    {"library": "next", "library_min": "14.0", "language": "node", "runtime_min": "18.17",
     "note": "Next.js 14 requires Node.js 18.17 or newer."},
    {"library": "react", "library_min": "19.0", "language": "node", "runtime_min": "18.0",
     "note": "React 19 requires Node.js 18 or newer."},
    {"library": "vite", "library_min": "5.0", "language": "node", "runtime_min": "18.0",
     "note": "Vite 5 requires Node.js 18 or newer."},
    {"library": "express", "library_min": "5.0", "language": "node", "runtime_min": "18.0",
     "note": "Express 5 requires Node.js 18 or newer."},
    {"library": "typescript", "library_min": "5.0", "language": "node", "runtime_min": "16.0",
     "note": "TypeScript 5 requires Node.js 16 or newer."},
    {"library": "rails", "library_min": "7.1", "language": "ruby", "runtime_min": "3.1",
     "note": "Rails 7.1 requires Ruby 3.1 or newer."},
    {"library": "spring-boot", "library_min": "3.0", "language": "java", "runtime_min": "17",
     "note": "Spring Boot 3 requires Java 17 or newer."},
]

# What a service type must declare, and the severity when it is missing.
SERVICE_RULES = {
    "container": {"build": SEVERITY_WARNING, "start": SEVERITY_CRITICAL},
    "web": {"build": SEVERITY_WARNING, "start": SEVERITY_CRITICAL},
    "worker": {"build": SEVERITY_INFO, "start": SEVERITY_CRITICAL},
    "static": {"build": SEVERITY_CRITICAL, "start": SEVERITY_INFO},
}

# Suggested commands per language, quoted verbatim in remediation text.
COMMAND_HINTS = {
    "python": {"build": "pip install -r requirements.txt",
               "start": "uvicorn app.main:app --host 0.0.0.0 --port $PORT"},
    "node": {"build": "npm ci && npm run build", "start": "npm run start"},
    "bun": {"build": "bun install", "start": "bun run src/index.ts"},
    "deno": {"build": "deno cache main.ts", "start": "deno run -A main.ts"},
    "go": {"build": "go build -o bin/app ./cmd/app", "start": "./bin/app"},
    "ruby": {"build": "bundle install", "start": "bundle exec puma -p $PORT"},
    "java": {"build": "./gradlew build", "start": "java -jar build/libs/app.jar"},
}


# ================================================================ small helpers

def _runtime(runtime_id: str) -> dict | None:
    return db.find_one("runtime_bases", {"id": (runtime_id or "").strip()})


def _recommended_runtime(language: str) -> dict | None:
    rows = [r for r in db.find("runtime_bases", {"language": language}, limit=100)
            if r.get("recommended")]
    return rows[0] if rows else None


def _version_tuple(value: str) -> tuple[int, ...]:
    """Loose numeric tuple for comparisons — '^1.2.3-rc1' -> (1, 2, 3)."""
    parts = re.findall(r"\d+", (value or "").split("-")[0].split("+")[0])
    return tuple(int(p) for p in parts[:4]) or (0,)


def _version_lt(left: str, right: str) -> bool:
    a, b = _version_tuple(left), _version_tuple(right)
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)) < b + (0,) * (size - len(b))


def _is_semverish(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    return all(VERSION_RE.match(part) for part in text.split(",") if part.strip())


def _looks_secret(key: str) -> bool:
    upper = (key or "").upper()
    return any(hint in upper for hint in SECRET_HINTS)


def _norm_libraries(raw) -> list[dict]:
    """Accept ['fastapi==0.115.0', {'name':..,'version':..}] and normalise to dicts."""
    out: list[dict] = []
    for entry in raw or []:
        if isinstance(entry, str):
            name, version = _split_library_token(entry)
        elif isinstance(entry, dict):
            name = str(entry.get("name", "")).strip()
            version = str(entry.get("version", "") or "latest").strip()
        else:
            continue
        row = {"name": name, "version": version or "latest"}
        if isinstance(entry, dict) and entry.get("scope"):
            row["scope"] = entry["scope"]
        out.append(row)
    return out


def _split_library_token(token: str) -> tuple[str, str]:
    token = (token or "").strip()
    for sep in ("==", ">=", "<=", "~>", "^"):
        if sep in token:
            name, _, version = token.partition(sep)
            return name.strip(), (sep if sep in ("^", "~>") else "") + version.strip()
    if "@" in token[1:]:  # npm style, tolerating @scope/name@version
        name, _, version = token[1:].rpartition("@")
        return ("@" + name).strip() if token.startswith("@") else name.strip(), version.strip()
    if " " in token:
        name, _, version = token.partition(" ")
        return name.strip(), version.strip()
    return token, "latest"


def _norm_env_vars(raw) -> list[dict]:
    out: list[dict] = []
    for entry in raw or []:
        if isinstance(entry, str) and "=" in entry:
            key, _, value = entry.partition("=")
            entry = {"key": key, "value": value}
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key", "")).strip()
        value = "" if entry.get("value") is None else str(entry.get("value"))
        secret = entry.get("secret")
        out.append({"key": key, "value": value,
                    "secret": bool(_looks_secret(key) if secret is None else secret)})
    return out


def _mask_env_vars(env_vars: list[dict], role: str) -> list[dict]:
    """Viewers may read variable *keys*; secret values are masked for them."""
    if core.rank(role) >= core.rank("editor"):
        return env_vars
    return [{**v, "value": MASK if v.get("secret") else v.get("value", ""),
             "masked": bool(v.get("secret"))} for v in env_vars]


def _effective_role(user: dict, project_id: str) -> str:
    role = core.role_for(user["id"], project_id)
    if role is None and core.is_platform_admin(user):
        role = "admin"
    return role or "none"


def _eol_timestamp(eol_date: str) -> int | None:
    try:
        return int(datetime.strptime(eol_date, "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp())
    except (TypeError, ValueError):
        return None


def _fake_sha(*parts) -> str:
    return hashlib.sha1("::".join(str(p) for p in parts).encode()).hexdigest()


def _stable_int(*parts) -> int:
    return int(_fake_sha(*parts)[:8], 16)


def _service_type(env: dict, project: dict | None = None) -> str:
    """Container / web / worker / static — drives the required-command checks."""
    explicit = (env or {}).get("service_type")
    if explicit in SERVICE_RULES:
        return explicit
    if project is None and (env or {}).get("project_id"):
        project = db.find_one("projects", {"id": env["project_id"]})
    service = ((project or {}).get("service") or "").strip().lower()
    if service in SERVICE_RULES:
        return service
    runtime = _runtime((env or {}).get("base_runtime_id", "")) or {}
    return runtime.get("service_type") or "container"


# ================================================================ validation engine
# Every finding carries a code (stable for the UI), the offending field, a human message,
# a concrete remediation and a severity. `valid` is false only for critical findings.

def _finding(code: str, field: str, message: str, remediation: str, severity: str) -> dict:
    return {"code": code, "field": field, "message": message,
            "remediation": remediation, "severity": severity}


def _check_runtime(cfg: dict, out: list[dict]) -> dict | None:
    runtime_id = (cfg.get("base_runtime_id") or "").strip()
    if not runtime_id:
        out.append(_finding(
            "runtime_missing", "base_runtime_id",
            "No base runtime selected for this environment.",
            "Pick a base runtime — Python 3.12, Node.js 20 (LTS) and Go 1.22 are the "
            "recommended defaults.", SEVERITY_CRITICAL))
        return None

    runtime = _runtime(runtime_id)
    if not runtime:
        known = ", ".join(r["id"] for r in db.find("runtime_bases", limit=100)[:6])
        out.append(_finding(
            "runtime_unknown", "base_runtime_id",
            f"'{runtime_id}' is not a runtime CloudLaunch can build.",
            f"Choose one of the supported bases (for example {known}).", SEVERITY_CRITICAL))
        return None

    eol_ts = _eol_timestamp(runtime.get("eol_date", ""))
    if eol_ts is not None:
        newest = _recommended_runtime(runtime.get("language", ""))
        upgrade = newest["version"] if newest else runtime.get("version", "")
        pretty = runtime.get("label", runtime_id)
        family = {"node": "Node.js", "python": "Python", "go": "Go", "ruby": "Ruby",
                  "java": "Java", "bun": "Bun", "deno": "Deno"}.get(
                      runtime.get("language", ""), runtime.get("language", "runtime").title())
        if eol_ts < core.now():
            out.append(_finding(
                "runtime_eol", "base_runtime_id",
                f"{pretty} reached end of life on {runtime['eol_date']} — it no longer "
                "receives security patches.",
                f"Update {family} to {upgrade}.x ({newest['id'] if newest else upgrade}).",
                SEVERITY_WARNING))
        elif eol_ts < core.now() + 180 * 86400:
            days = max(1, (eol_ts - core.now()) // 86400)
            out.append(_finding(
                "runtime_eol_soon", "base_runtime_id",
                f"{pretty} reaches end of life in {days} days ({runtime['eol_date']}).",
                f"Plan an upgrade to {family} {upgrade}.x before then.", SEVERITY_INFO))
    return runtime


def _check_libraries(cfg: dict, runtime: dict | None, out: list[dict]) -> None:
    libraries = cfg.get("libraries") or []
    seen: dict[str, int] = {}
    language = (runtime or {}).get("language", "")
    runtime_version = (runtime or {}).get("version", "")

    for index, lib in enumerate(libraries):
        name = (lib.get("name") or "").strip()
        version = (lib.get("version") or "").strip()
        field = f"libraries[{index}]"

        if not name:
            out.append(_finding("library_name_empty", field,
                                "A library entry has no package name.",
                                "Remove the empty row or type the package name.",
                                SEVERITY_CRITICAL))
            continue

        key = name.lower()
        if key in seen:
            out.append(_finding(
                "library_duplicate", field,
                f"'{name}' is listed twice (rows {seen[key] + 1} and {index + 1}).",
                f"Delete the duplicate row and keep a single pinned version of '{name}'.",
                SEVERITY_CRITICAL))
        else:
            seen[key] = index

        if not version:
            out.append(_finding("library_version_missing", field,
                                f"'{name}' has no version.",
                                f"Pin it, e.g. {name} 1.0.0, or use 'latest' explicitly.",
                                SEVERITY_CRITICAL))
        elif not _is_semverish(version):
            out.append(_finding(
                "library_version_invalid", field,
                f"'{version}' is not a valid version for '{name}'.",
                "Use a semver-style value such as 1.4.2, ^1.4, ~1.4.2, >=1.4 or 'latest'.",
                SEVERITY_CRITICAL))
        elif version.lower() in ("latest", "*"):
            out.append(_finding(
                "library_unpinned", field,
                f"'{name}' is not pinned — builds may drift between deploys.",
                f"Pin '{name}' to the exact version your last green build installed.",
                SEVERITY_INFO))

        owner = LIBRARY_LANGUAGES.get(key)
        if owner and language and owner != language:
            out.append(_finding(
                "library_wrong_ecosystem", field,
                f"'{name}' is a {owner} package but the base runtime is "
                f"{(runtime or {}).get('label', language)}.",
                f"Remove '{name}' or switch the base runtime to a {owner} image.",
                SEVERITY_CRITICAL))
            continue

        if not runtime or not version or version.lower() in ("latest", "*"):
            continue
        for rule in COMPATIBILITY:
            if rule["library"] != key or rule["language"] != language:
                continue
            if _version_lt(version, rule["library_min"]):
                continue  # older major — the rule does not apply
            if _version_lt(runtime_version, rule["runtime_min"]):
                newest = _recommended_runtime(language)
                out.append(_finding(
                    "library_incompatible", field,
                    f"{name} {version} is not compatible with "
                    f"{runtime.get('label', language)} — {rule['note']}",
                    f"Upgrade the base runtime to {language}-{rule['runtime_min']} or newer"
                    + (f" (recommended: {newest['id']})" if newest else "")
                    + f", or downgrade {name} below {rule['library_min']}.",
                    SEVERITY_CRITICAL))
            break

    if libraries:
        pinned = sum(1 for lib in libraries
                     if (lib.get("version") or "").lower() not in ("", "latest", "*"))
        out.append(_finding(
            "library_summary", "libraries",
            f"{len(libraries)} libraries declared, {pinned} pinned to an exact version.",
            "Pinned dependencies make rollbacks reproducible.", SEVERITY_INFO))


def _check_env_vars(cfg: dict, out: list[dict]) -> None:
    env_vars = cfg.get("env_vars") or []
    seen: dict[str, int] = {}
    for index, var in enumerate(env_vars):
        key = (var.get("key") or "").strip()
        value = var.get("value") or ""
        secret = bool(var.get("secret"))
        field = f"env_vars[{index}]"

        if not key:
            out.append(_finding("env_key_empty", field,
                                "An environment variable has no name.",
                                "Name it in UPPER_SNAKE_CASE, e.g. DATABASE_URL.",
                                SEVERITY_CRITICAL))
            continue
        if not ENV_KEY_RE.match(key):
            suggestion = re.sub(r"[^A-Z0-9_]", "_", key.upper()) or "MY_VARIABLE"
            if suggestion[0].isdigit():
                suggestion = f"_{suggestion}"
            out.append(_finding(
                "env_key_invalid", field,
                f"'{key}' is not a valid environment variable name — it must match "
                "^[A-Z_][A-Z0-9_]*$.",
                f"Rename it to {suggestion}.", SEVERITY_CRITICAL))
        if key.upper() in seen:
            out.append(_finding(
                "env_key_duplicate", field,
                f"'{key}' is defined twice (rows {seen[key.upper()] + 1} and {index + 1}).",
                f"Delete one of the '{key}' rows — the last one silently wins at runtime.",
                SEVERITY_CRITICAL))
        else:
            seen[key.upper()] = index

        if not value and not secret:
            out.append(_finding(
                "env_value_empty", field,
                f"'{key}' has an empty value.",
                f"Give '{key}' a value, or mark it as a secret injected at deploy time.",
                SEVERITY_WARNING))
        if value and not secret and _looks_secret(key):
            out.append(_finding(
                "env_secret_plaintext", field,
                f"'{key}' looks like a credential but is stored in plain text.",
                f"Toggle 'secret' on '{key}' so the value is encrypted and masked in logs.",
                SEVERITY_WARNING))

    secrets = sum(1 for v in env_vars if v.get("secret"))
    if env_vars:
        out.append(_finding(
            "env_summary", "env_vars",
            f"{len(env_vars)} environment variables declared, {secrets} stored as secrets.",
            "Secrets are encrypted at rest and never rendered in build logs.",
            SEVERITY_INFO))


def _check_commands(cfg: dict, runtime: dict | None, service_type: str,
                    out: list[dict]) -> None:
    rules = SERVICE_RULES.get(service_type, SERVICE_RULES["container"])
    hints = COMMAND_HINTS.get((runtime or {}).get("language", ""), {})
    for kind in ("build", "start"):
        command = (cfg.get(f"{kind}_command") or "").strip()
        if command:
            continue
        hint = hints.get(kind, "")
        out.append(_finding(
            f"{kind}_command_missing", f"{kind}_command",
            f"No {kind} command for this {service_type} service.",
            f"Set the {kind} command" + (f", e.g. `{hint}`." if hint else "."),
            rules[kind]))


def validate_config(cfg: dict, *, service_type: str = "container") -> dict:
    """Run every check against a normalised environment payload. Importable helper."""
    findings: list[dict] = []
    runtime = _check_runtime(cfg, findings)
    _check_libraries(cfg, runtime, findings)
    _check_env_vars(cfg, findings)
    _check_commands(cfg, runtime, service_type, findings)

    errors = [f for f in findings if f["severity"] == SEVERITY_CRITICAL]
    warnings = [f for f in findings if f["severity"] == SEVERITY_WARNING]
    info = [f for f in findings if f["severity"] == SEVERITY_INFO]
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "info": info,
        "counts": {"critical": len(errors), "warning": len(warnings), "info": len(info)},
        "service_type": service_type,
        "base_runtime_id": cfg.get("base_runtime_id", ""),
        "checked_at": core.iso(),
    }


def _config_of(env: dict) -> dict:
    return {
        "base_runtime_id": env.get("base_runtime_id", ""),
        "libraries": env.get("libraries") or [],
        "env_vars": env.get("env_vars") or [],
        "build_command": env.get("build_command", ""),
        "start_command": env.get("start_command", ""),
    }


# ================================================================ version history
# Versions are immutable snapshots: nothing ever edits an existing environment_versions
# row except the `is_current` flag, so rollback can always replay an exact payload.

def _versions_of(environment_id: str, limit: int = 200) -> list[dict]:
    rows = db.find("environment_versions", {"environment_id": environment_id}, limit=limit)
    return sorted(rows, key=lambda v: int(v.get("version_number", 0)), reverse=True)


def _next_version_number(environment_id: str) -> int:
    rows = _versions_of(environment_id)
    return (int(rows[0].get("version_number", 0)) + 1) if rows else 1


def record_version(env: dict, *, change_summary: str, user: dict | None = None,
                   label: str = "", git_branch: str | None = None,
                   git_commit_hash: str | None = None, rolled_back_from: str = "",
                   created_at: int | None = None) -> dict:
    """Snapshot `env` as the new current version and point the environment at it."""
    number = _next_version_number(env["id"])
    db.update("environment_versions", {"environment_id": env["id"], "is_current": True},
              {"is_current": False})
    version = db.insert("environment_versions", {
        "environment_id": env["id"],
        "project_id": env.get("project_id", ""),
        "version_number": number,
        "label": label or f"v{number}",
        "base_runtime_id": env.get("base_runtime_id", ""),
        "runtime_label": env.get("runtime_label", ""),
        "libraries": env.get("libraries") or [],
        "env_vars": env.get("env_vars") or [],
        "build_command": env.get("build_command", ""),
        "start_command": env.get("start_command", ""),
        "dockerfile": env.get("dockerfile", ""),
        "change_summary": change_summary,
        "git_branch": env.get("git_branch", "") if git_branch is None else git_branch,
        "git_commit_hash": (env.get("git_commit_hash", "") if git_commit_hash is None
                            else git_commit_hash),
        "rolled_back_from": rolled_back_from,
        "created_at": created_at if created_at is not None else core.now(),
        "created_by": (user or {}).get("id", ""),
        "created_by_email": (user or {}).get("email", ""),
        "is_current": True,
    })
    db.update("environments", {"id": env["id"]},
              {"current_version_id": version["id"], "version_number": number,
               "updated_at": created_at if created_at is not None else core.now()})
    return version


def _diff_versions(previous: dict | None, current: dict) -> dict:
    """{added, removed, changed} across libraries, env vars and commands."""
    added: list[dict] = []
    removed: list[dict] = []
    changed: list[dict] = []
    if previous is None:
        for lib in current.get("libraries") or []:
            added.append({"kind": "library", "name": lib.get("name", ""),
                          "from": None, "to": lib.get("version", "")})
        for var in current.get("env_vars") or []:
            added.append({"kind": "env_var", "name": var.get("key", ""),
                          "from": None, "to": "secret" if var.get("secret") else "set"})
        return {"added": added, "removed": removed, "changed": changed,
                "total": len(added), "is_first_version": True}

    old_libs = {(l.get("name") or "").lower(): l for l in previous.get("libraries") or []}
    new_libs = {(l.get("name") or "").lower(): l for l in current.get("libraries") or []}
    for key, lib in new_libs.items():
        if key not in old_libs:
            added.append({"kind": "library", "name": lib.get("name", ""),
                          "from": None, "to": lib.get("version", "")})
        elif old_libs[key].get("version") != lib.get("version"):
            changed.append({"kind": "library", "name": lib.get("name", ""),
                            "from": old_libs[key].get("version", ""),
                            "to": lib.get("version", "")})
    for key, lib in old_libs.items():
        if key not in new_libs:
            removed.append({"kind": "library", "name": lib.get("name", ""),
                            "from": lib.get("version", ""), "to": None})

    old_vars = {(v.get("key") or "").upper(): v for v in previous.get("env_vars") or []}
    new_vars = {(v.get("key") or "").upper(): v for v in current.get("env_vars") or []}
    for key, var in new_vars.items():
        display = MASK if var.get("secret") else var.get("value", "")
        if key not in old_vars:
            added.append({"kind": "env_var", "name": var.get("key", ""),
                          "from": None, "to": display})
        elif old_vars[key].get("value") != var.get("value") or \
                bool(old_vars[key].get("secret")) != bool(var.get("secret")):
            changed.append({
                "kind": "env_var", "name": var.get("key", ""),
                "from": MASK if old_vars[key].get("secret") else old_vars[key].get("value", ""),
                "to": display})
    for key, var in old_vars.items():
        if key not in new_vars:
            removed.append({"kind": "env_var", "name": var.get("key", ""),
                            "from": MASK if var.get("secret") else var.get("value", ""),
                            "to": None})

    for field, kind in (("base_runtime_id", "runtime"), ("build_command", "command"),
                        ("start_command", "command")):
        if (previous.get(field) or "") != (current.get(field) or ""):
            changed.append({"kind": kind, "name": field,
                            "from": previous.get(field, ""), "to": current.get(field, "")})

    return {"added": added, "removed": removed, "changed": changed,
            "total": len(added) + len(removed) + len(changed), "is_first_version": False}


# ================================================================ stub git adapter
# Deterministic, offline: branch names and commits are derived from the project row so the
# same project always reports the same history. No network access, ever.

_COMMIT_MESSAGES = (
    "Pin runtime dependencies for reproducible builds",
    "Add health check endpoint for the load balancer",
    "Bump base image and rebuild the lockfile",
    "Move worker tuning into cloudlaunch.yaml",
    "Fix cold-start timeout on first request",
    "Cache node_modules between CI builds",
    "Split staging and production env files",
    "Document required environment variables",
)


def _branch_row(project: dict, name: str, index: int) -> dict:
    seed = _stable_int(project.get("id", ""), name)
    return {
        "name": name,
        "last_commit": _fake_sha(project.get("id", ""), name, index)[:40],
        "last_commit_message": _COMMIT_MESSAGES[seed % len(_COMMIT_MESSAGES)],
        "last_commit_at": core.iso(core.now() - (seed % 14) * 86400 - 3600),
        "last_commit_author": ("maya@cloudlaunch.dev", "rui@cloudlaunch.dev",
                               core.DEMO_EMAIL)[seed % 3],
        "ahead": 0 if index == 0 else seed % 7,
        "behind": 0 if index == 0 else (seed >> 4) % 4,
        "is_default": name == (project.get("branch") or "main"),
        "protected": name in ("main", "master", "develop"),
    }


def _git_branches(project: dict) -> list[dict]:
    slug = re.sub(r"[^a-z0-9]+", "-", (project.get("name") or "app").lower()).strip("-")
    names = ["main", "develop", f"feature/{slug}-runtime-upgrade",
             f"feature/{slug}-observability", f"fix/{slug}-cold-start", "release/1.4"]
    default = (project.get("branch") or "main").strip()
    if default and default not in names:
        names.insert(0, default)
    return [_branch_row(project, name, index) for index, name in enumerate(names)]


# ================================================================ config files in git
# The importer *generates* file content from the runtime instead of cloning a repo. The
# generated files intentionally declare one extra library + variable so the drift report
# has something real to show until the developer imports or edits them.

CONFIG_PATHS = ("Dockerfile", "docker-compose.yml", ".env.example", "cloudlaunch.yaml")

_EXTRA_LIBRARY = {
    "python": {"name": "gunicorn", "version": "22.0.0"},
    "node": {"name": "cross-env", "version": "7.0.3"},
    "bun": {"name": "hono", "version": "4.5.3"},
    "deno": {"name": "std", "version": "0.224.0"},
    "go": {"name": "github.com/joho/godotenv", "version": "1.5.1"},
    "ruby": {"name": "dotenv", "version": "3.1.2"},
    "java": {"name": "micrometer-core", "version": "1.13.3"},
}
_EXTRA_ENV_VAR = {
    "python": {"key": "WEB_CONCURRENCY", "value": "4", "secret": False},
    "node": {"key": "NODE_OPTIONS", "value": "--max-old-space-size=1024", "secret": False},
    "go": {"key": "SHUTDOWN_GRACE_SECONDS", "value": "30", "secret": False},
}
_DEFAULT_EXTRA_ENV_VAR = {"key": "SHUTDOWN_GRACE_SECONDS", "value": "30", "secret": False}

_INSTALL_TEMPLATES = {
    "python": "RUN pip install --no-cache-dir {specs}",
    "node": "RUN npm install {specs}",
    "bun": "RUN bun add {specs}",
    "deno": "RUN deno cache deps.ts",
    "go": "RUN go get {specs}",
    "ruby": "RUN gem install {specs}",
    "java": "RUN ./gradlew --no-daemon dependencies",
}


def _library_spec(language: str, lib: dict) -> str:
    name, version = lib.get("name", ""), lib.get("version", "latest")
    if version in ("", "latest", "*"):
        return name
    if language == "python":
        return f"{name}=={version}"
    if language in ("node", "bun"):
        return f"{name}@{version}"
    if language == "go":
        return f"{name}@v{version}"
    if language == "ruby":
        return f"{name}:{version}"
    return f"{name} {version}"


def _generate_config_files(env: dict, project: dict) -> list[dict]:
    runtime = _runtime(env.get("base_runtime_id", "")) or {}
    language = runtime.get("language", "python")
    image = runtime.get("image", "cloudlaunch/base:latest")
    libraries = list(env.get("libraries") or [])
    extra_lib = _EXTRA_LIBRARY.get(language)
    if extra_lib and not any((l.get("name") or "").lower() == extra_lib["name"].lower()
                             for l in libraries):
        libraries = libraries + [extra_lib]
    env_vars = list(env.get("env_vars") or [])
    extra_var = _EXTRA_ENV_VAR.get(language, _DEFAULT_EXTRA_ENV_VAR)
    if not any((v.get("key") or "").upper() == extra_var["key"] for v in env_vars):
        env_vars = env_vars + [extra_var]

    build = env.get("build_command") or COMMAND_HINTS.get(language, {}).get("build", "")
    start = env.get("start_command") or COMMAND_HINTS.get(language, {}).get("start", "")
    service = _service_type(env, project)
    specs = " ".join(_library_spec(language, lib) for lib in libraries)
    install = _INSTALL_TEMPLATES.get(language, "RUN echo 'no package manager step'")
    install = install.format(specs=specs) if "{specs}" in install else install

    dockerfile = "\n".join([
        f"# Generated by CloudLaunch Studio for {project.get('name', 'app')}",
        f"FROM {image}",
        "WORKDIR /app",
        "COPY . .",
        install,
        *([f"ENV {v['key']}={v['value']}" for v in env_vars
           if not v.get("secret") and v.get("value")]),
        *([f"RUN {build}"] if build else []),
        "EXPOSE 8080",
        f"CMD {start}" if start else "CMD [\"/bin/sh\", \"-c\", \"true\"]",
        "",
    ])

    compose_env = "\n".join(
        f"      - {v['key']}=${{{v['key']}}}" if v.get("secret")
        else f"      - {v['key']}={v.get('value', '')}" for v in env_vars) or "      []"
    compose = "\n".join([
        "# Generated by CloudLaunch Studio — local parity with the deployed container",
        "services:",
        f"  {project.get('name', 'app')}:",
        "    build: .",
        f"    image: {image}",
        "    ports:",
        '      - "8080:8080"',
        "    environment:",
        compose_env,
        "    restart: unless-stopped",
        "",
    ])

    env_example = "\n".join([
        "# Generated by CloudLaunch Studio — copy to .env and fill in the blanks",
        *[f"{v['key']}=" if v.get("secret") else f"{v['key']}={v.get('value', '')}"
          for v in env_vars],
        "",
    ])

    cloudlaunch = "\n".join([
        "# cloudlaunch.yaml — deployment contract checked into the repo",
        "version: 1",
        f"runtime: {env.get('base_runtime_id', '')}",
        f"service: {service}",
        f"region: {project.get('region', 'us-east-1')}",
        f"build: {build}",
        f"start: {start}",
        "libraries:",
        *[f"  - name: {lib.get('name', '')}\n    version: \"{lib.get('version', 'latest')}\""
          for lib in libraries],
        "env:",
        *[f"  - key: {v['key']}\n    secret: {'true' if v.get('secret') else 'false'}"
          + ("" if v.get("secret") else f"\n    value: \"{v.get('value', '')}\"")
          for v in env_vars],
        "",
    ])

    return [
        {"path": "Dockerfile", "content": dockerfile, "source": "generated"},
        {"path": "docker-compose.yml", "content": compose, "source": "generated"},
        {"path": ".env.example", "content": env_example, "source": "generated"},
        {"path": "cloudlaunch.yaml", "content": cloudlaunch, "source": "generated"},
    ]


def _empty_parse() -> dict:
    return {"libraries": [], "env_vars": [], "build_command": "", "start_command": "",
            "base_runtime_id": ""}


def _parse_dockerfile(content: str) -> dict:
    parsed = _empty_parse()
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("FROM "):
            image = line.split(None, 1)[1].strip()
            tag = image.rsplit(":", 1)[-1] if ":" in image else ""
            name = image.rsplit("/", 1)[-1].split(":")[0]
            digits = re.findall(r"\d+(?:\.\d+)?", tag)
            if name and digits:
                parsed["base_runtime_id"] = f"{name}-{digits[0]}"
        elif upper.startswith("ENV "):
            body = line[4:].strip()
            if "=" in body:
                key, _, value = body.partition("=")
                parsed["env_vars"].append({"key": key.strip(), "value": value.strip()})
        elif upper.startswith("RUN "):
            body = line[4:].strip()
            for marker in ("pip install", "npm install", "npm i ", "bun add", "go get",
                           "gem install", "yarn add"):
                if marker in body:
                    tokens = body.split(marker, 1)[1].split()
                    for token in tokens:
                        if token.startswith("-") or "/" in token and "." not in token:
                            continue
                        name, version = _split_library_token(token)
                        if name and not name.startswith("-"):
                            parsed["libraries"].append(
                                {"name": name, "version": version.lstrip("v")})
                    break
            else:
                if not parsed["build_command"] and any(
                        word in body for word in ("build", "compile", "bundle", "gradlew")):
                    parsed["build_command"] = body
        elif upper.startswith(("CMD ", "ENTRYPOINT ")):
            body = line.split(None, 1)[1].strip()
            if body.startswith("["):
                parts = re.findall(r'"([^"]*)"', body)
                body = " ".join(p for p in parts if p not in ("/bin/sh", "-c"))
            parsed["start_command"] = body.strip()
    return parsed


def _parse_dotenv(content: str) -> dict:
    parsed = _empty_parse()
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.replace("export ", "").strip()
        parsed["env_vars"].append({"key": key, "value": value.strip().strip('"')})
    return parsed


def _parse_compose(content: str) -> dict:
    parsed = _empty_parse()
    in_env = False
    for raw in content.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("environment:"):
            in_env = True
            continue
        if in_env and stripped.startswith("- "):
            body = stripped[2:]
            key, _, value = body.partition("=")
            value = value.strip()
            parsed["env_vars"].append({
                "key": key.strip(),
                "value": "" if value.startswith("${") else value.strip('"'),
                "secret": value.startswith("${")})
            continue
        if in_env and not stripped.startswith("-"):
            in_env = False
        if stripped.startswith("image:"):
            image = stripped.split(":", 1)[1].strip()
            name = image.rsplit("/", 1)[-1].split(":")[0]
            digits = re.findall(r"\d+(?:\.\d+)?", image.rsplit(":", 1)[-1])
            if name and digits:
                parsed["base_runtime_id"] = f"{name}-{digits[0]}"
    return parsed


def _parse_cloudlaunch_yaml(content: str) -> dict:
    """Line-based reader for the small, well-known cloudlaunch.yaml shape (no PyYAML)."""
    parsed = _empty_parse()
    section = ""
    current: dict = {}
    for raw in content.splitlines():
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        stripped = raw.strip()
        if not raw.startswith(" ") and stripped.endswith(":") and ":" in stripped:
            key = stripped[:-1].strip()
            if current and section:
                parsed[section].append(current)
                current = {}
            section = {"libraries": "libraries", "env": "env_vars"}.get(key, "")
            continue
        if not raw.startswith(" ") and ":" in stripped:
            key, _, value = stripped.partition(":")
            key, value = key.strip(), value.strip().strip('"')
            if current and section:
                parsed[section].append(current)
                current = {}
            section = ""
            if key == "runtime":
                parsed["base_runtime_id"] = value
            elif key == "build":
                parsed["build_command"] = value
            elif key == "start":
                parsed["start_command"] = value
            elif key == "service":
                parsed["service_type"] = value
            continue
        if not section:
            continue
        item = stripped[2:].strip() if stripped.startswith("- ") else stripped
        if stripped.startswith("- ") and current:
            parsed[section].append(current)
            current = {}
        if ":" in item:
            key, _, value = item.partition(":")
            value = value.strip().strip('"')
            key = key.strip()
            if key == "secret":
                current["secret"] = value.lower() == "true"
            else:
                current[key] = value
        elif stripped.startswith("- "):
            name, version = _split_library_token(item)
            current = {"name": name, "version": version}
    if current and section:
        parsed[section].append(current)
    return parsed


def parse_config_file(path: str, content: str) -> dict:
    """Parse one config file into {libraries, env_vars, build_command, start_command}."""
    name = (path or "").rsplit("/", 1)[-1].lower()
    if name.startswith("dockerfile"):
        parsed = _parse_dockerfile(content)
    elif name.startswith(".env"):
        parsed = _parse_dotenv(content)
    elif "compose" in name:
        parsed = _parse_compose(content)
    elif name.endswith((".yaml", ".yml")):
        parsed = _parse_cloudlaunch_yaml(content)
    else:
        parsed = _empty_parse()
    parsed["libraries"] = _norm_libraries(parsed.get("libraries"))
    parsed["env_vars"] = _norm_env_vars(parsed.get("env_vars"))
    return parsed


def _merge_parsed(files: list[dict]) -> dict:
    """Fold every parsed file into one config — later files win on conflicts."""
    merged = _empty_parse()
    libraries: dict[str, dict] = {}
    env_vars: dict[str, dict] = {}
    for row in files:
        parsed = row.get("parsed") or {}
        for lib in parsed.get("libraries") or []:
            libraries[(lib.get("name") or "").lower()] = lib
        for var in parsed.get("env_vars") or []:
            key = (var.get("key") or "").upper()
            existing = env_vars.get(key, {})
            env_vars[key] = {**existing, **{k: v for k, v in var.items()
                                            if v not in ("", None) or k not in existing}}
        for field in ("build_command", "start_command", "base_runtime_id"):
            if parsed.get(field):
                merged[field] = parsed[field]
    merged["libraries"] = list(libraries.values())
    merged["env_vars"] = list(env_vars.values())
    return merged


def _drift(env: dict, parsed: dict) -> list[dict]:
    """What the checked-in config declares vs what the environment is configured with."""
    drift: list[dict] = []
    env_libs = {(l.get("name") or "").lower(): l for l in env.get("libraries") or []}
    cfg_libs = {(l.get("name") or "").lower(): l for l in parsed.get("libraries") or []}
    for key, lib in cfg_libs.items():
        if key not in env_libs:
            drift.append({"type": "library_missing_in_environment", "name": lib.get("name", ""),
                          "config_value": lib.get("version", ""), "environment_value": None,
                          "message": f"{lib.get('name')} is installed by the repo config but "
                                     "is not declared on the environment.",
                          "remediation": "Import the config files to adopt it."})
        elif env_libs[key].get("version") != lib.get("version"):
            drift.append({"type": "library_version_drift", "name": lib.get("name", ""),
                          "config_value": lib.get("version", ""),
                          "environment_value": env_libs[key].get("version", ""),
                          "message": f"{lib.get('name')} is pinned to "
                                     f"{lib.get('version')} in the repo but "
                                     f"{env_libs[key].get('version')} on the environment.",
                          "remediation": "Import the config files or edit the environment."})
    for key, lib in env_libs.items():
        if key not in cfg_libs:
            drift.append({"type": "library_missing_in_config", "name": lib.get("name", ""),
                          "config_value": None,
                          "environment_value": lib.get("version", ""),
                          "message": f"{lib.get('name')} is declared on the environment but "
                                     "not present in the checked-in config.",
                          "remediation": "Sync the environment to regenerate the config."})
    env_keys = {(v.get("key") or "").upper() for v in env.get("env_vars") or []}
    cfg_keys = {(v.get("key") or "").upper() for v in parsed.get("env_vars") or []}
    for key in sorted(cfg_keys - env_keys):
        drift.append({"type": "env_var_missing_in_environment", "name": key,
                      "config_value": "declared", "environment_value": None,
                      "message": f"{key} is required by the repo config but is not set on "
                                 "the environment.",
                      "remediation": f"Add {key} to the environment before deploying."})
    for key in sorted(env_keys - cfg_keys):
        drift.append({"type": "env_var_missing_in_config", "name": key,
                      "config_value": None, "environment_value": "set",
                      "message": f"{key} is set on the environment but absent from "
                                 ".env.example.",
                      "remediation": "Sync the environment so teammates see the variable."})
    for field in ("build_command", "start_command"):
        if parsed.get(field) and parsed[field] != (env.get(field) or ""):
            drift.append({"type": f"{field}_drift", "name": field,
                          "config_value": parsed[field],
                          "environment_value": env.get(field, ""),
                          "message": f"The repo config runs `{parsed[field]}` while the "
                                     f"environment runs `{env.get(field, '')}`.",
                          "remediation": "Import the config files to adopt the repo command."})
    return drift


# ================================================================ pydantic bodies

class EnvironmentIn(BaseModel):
    project_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    base_runtime_id: str = ""
    template_id: str = ""
    libraries: list = Field(default_factory=list)
    env_vars: list = Field(default_factory=list)
    build_command: str = ""
    start_command: str = ""
    dockerfile: str = ""
    git_branch: str = ""
    git_commit_hash: str = ""
    status: str = "active"
    service_type: str = ""


class EnvironmentUpdateIn(BaseModel):
    name: str | None = None
    base_runtime_id: str | None = None
    template_id: str | None = None
    libraries: list | None = None
    env_vars: list | None = None
    build_command: str | None = None
    start_command: str | None = None
    dockerfile: str | None = None
    git_branch: str | None = None
    git_commit_hash: str | None = None
    status: str | None = None
    service_type: str | None = None
    change_summary: str = ""
    label: str = ""


class RollbackIn(BaseModel):
    version_id: str = Field(min_length=1)
    reason: str = ""


class LinkGitIn(BaseModel):
    version_id: str = Field(min_length=1)
    git_branch: str = ""
    git_commit_hash: str = ""


class ImportConfigIn(BaseModel):
    paths: list[str] = Field(default_factory=list)
    apply: bool = True
    git_branch: str = ""


class ConfigFileIn(BaseModel):
    path: str = Field(min_length=1)
    content: str = ""


class ValidatePayloadIn(BaseModel):
    payload: dict | None = None
    project_id: str = ""
    base_runtime_id: str = ""
    libraries: list = Field(default_factory=list)
    env_vars: list = Field(default_factory=list)
    build_command: str = ""
    start_command: str = ""
    service_type: str = ""


class ProvisionIn(BaseModel):
    project_id: str = Field(min_length=1)
    git_branch: str = ""
    git_commit_hash: str = ""
    deployment_id: str = ""
    environment_id: str = ""


class IdeSyncIn(BaseModel):
    plugin_id: str = Field(min_length=1)
    installed_version: str = ""


class CustomRuntimeIn(BaseModel):
    project_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    base_version_id: str = Field(min_length=1)
    custom_libraries: list = Field(default_factory=list)
    notes: str = ""


class CustomRuntimeUpdateIn(BaseModel):
    name: str | None = None
    base_version_id: str | None = None
    custom_libraries: list | None = None
    notes: str | None = None
    change_summary: str = ""


# ================================================================ view helpers

def _env_view(env: dict, role: str) -> dict:
    runtime = _runtime(env.get("base_runtime_id", "")) or {}
    return {
        **env,
        "env_vars": _mask_env_vars(env.get("env_vars") or [], role),
        "runtime_label": env.get("runtime_label") or runtime.get("label", ""),
        "library_count": len(env.get("libraries") or []),
        "env_var_count": len(env.get("env_vars") or []),
        "secret_count": sum(1 for v in env.get("env_vars") or [] if v.get("secret")),
        "service_type": _service_type(env),
        "role": role,
    }


def _version_view(version: dict, role: str) -> dict:
    return {**version, "env_vars": _mask_env_vars(version.get("env_vars") or [], role)}


def _load_env(env_id: str, user: dict, minimum: str) -> tuple[dict, str]:
    """Fetch an environment and assert the caller's role on its project."""
    env = core.get_or_404("environments", env_id, "environment")
    core.assert_role(user, env.get("project_id", ""), minimum)
    return env, _effective_role(user, env.get("project_id", ""))


def _validate_or_422(cfg: dict, service_type: str, action: str) -> dict:
    report = validate_config(cfg, service_type=service_type)
    if not report["valid"]:
        raise HTTPException(422, {
            "message": f"cannot {action}: {len(report['errors'])} blocking problem(s) "
                       "in this environment configuration",
            "validation": report,
        })
    return report


# ================================================================ runtime catalogue

@router.get("/api/runtimes")
def list_runtimes(language: str = Query(default=""), recommended: bool | None = None):
    """Base images the environment builder offers, newest first per language."""
    rows = db.find("runtime_bases", limit=200)
    if language:
        rows = [r for r in rows if r.get("language") == language.strip().lower()]
    if recommended is not None:
        rows = [r for r in rows if bool(r.get("recommended")) is recommended]
    rows.sort(key=lambda r: (r.get("language", ""), _version_tuple(r.get("version", ""))),
              reverse=False)
    today = core.now()
    for row in rows:
        eol = _eol_timestamp(row.get("eol_date", ""))
        row["is_eol"] = bool(eol and eol < today)
        row["days_until_eol"] = int((eol - today) // 86400) if eol else None
    return rows


# ---------------------------------------------------------------- runtime versions
# NOTE ON ORDERING: these literal paths are declared immediately after /api/runtimes and
# before anything else under that prefix. There is deliberately NO /api/runtimes/{id} route
# in this module — if one is ever added it must come after these, or FastAPI will match
# "versions" and "custom" as a path parameter and shadow them.

def _runtime_version_view(row: dict) -> dict:
    base = _runtime(row.get("base_runtime_id", "")) or {}
    return {**row, "language": base.get("language", ""),
            "runtime_label": base.get("label", row.get("base_runtime_id", "")),
            "image": base.get("image", "")}


@router.get("/api/runtimes/versions")
def list_runtime_versions(base_runtime_id: str = Query(default=""),
                          language: str = Query(default="")):
    """Released versions of a runtime base, newest first — the upgrade history a developer
    reads before pinning or bumping a runtime."""
    rows = db.find("runtime_versions", limit=2000)
    if base_runtime_id:
        needle = base_runtime_id.strip()
        rows = [r for r in rows if r.get("base_runtime_id") == needle]
    views = [_runtime_version_view(r) for r in rows]
    if language:
        needle = language.strip().lower()
        views = [v for v in views if v.get("language") == needle]
    views.sort(key=lambda v: (int(v.get("released_at") or 0),
                              int(v.get("version_number") or 0)), reverse=True)
    return {"items": views, "total": len(views),
            "base_runtime_id": base_runtime_id.strip(), "language": language.strip().lower()}


# ---------------------------------------------------------------- custom runtimes

def _custom_view(row: dict) -> dict:
    version = db.find_one("runtime_versions", {"id": row.get("base_version_id", "")}) or {}
    base = _runtime(version.get("base_runtime_id", "")) or {}
    return {**row,
            "base_runtime_id": version.get("base_runtime_id", ""),
            "base_version_number": version.get("version_number"),
            "runtime_label": base.get("label", ""),
            "language": base.get("language", ""),
            "library_count": len(row.get("custom_libraries") or [])}


def _custom_or_404(custom_id: str) -> dict:
    return core.get_or_404("custom_runtimes", custom_id, "custom runtime")


def _archive_custom_revision(row: dict, *, user: dict, change_summary: str) -> dict:
    """Snapshot the state *before* an edit so every revision stays queryable."""
    return db.insert("custom_runtime_history", {
        "custom_runtime_id": row["id"],
        "project_id": row.get("project_id", ""),
        "revision": int(row.get("revision", 1)),
        "name": row.get("name", ""),
        "base_version_id": row.get("base_version_id", ""),
        "custom_libraries": row.get("custom_libraries") or [],
        "notes": row.get("notes", ""),
        "change_summary": change_summary,
        "changed_by": user.get("id", ""),
        "changed_at": core.now(),
        "created_at": core.iso(),
    })


@router.get("/api/runtimes/custom")
def list_custom_runtimes(project_id: str = Query(default=""),
                         user: dict = Depends(require_user)):
    """Custom runtimes for one project, or across everything the caller can see."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        project_ids = [project_id]
    else:
        project_ids = [p["id"] for p in core.visible_projects(user)]
    rows: list[dict] = []
    for pid in project_ids:
        rows.extend(db.find("custom_runtimes", {"project_id": pid}, limit=500))
    rows.sort(key=lambda r: int(r.get("updated_at") or r.get("created_at") or 0), reverse=True)
    return {"items": [_custom_view(r) for r in rows], "total": len(rows)}


@router.post("/api/runtimes/custom")
def create_custom_runtime(body: CustomRuntimeIn, request: Request,
                          user: dict = Depends(require_user)):
    """Build a project-specific runtime on top of a released base version."""
    core.assert_role(user, body.project_id, "deployer")
    core.get_or_404("projects", body.project_id, "project")
    version = db.find_one("runtime_versions", {"id": body.base_version_id.strip()})
    if not version:
        raise HTTPException(404, f"runtime version '{body.base_version_id}' not found — see "
                                 "GET /api/runtimes/versions")
    name = body.name.strip()
    if any((r.get("name") or "").lower() == name.lower()
           for r in db.find("custom_runtimes", {"project_id": body.project_id}, limit=500)):
        raise HTTPException(409, f"a custom runtime called '{name}' already exists on this "
                                 "project")
    libraries = _norm_libraries(body.custom_libraries)
    row = db.insert("custom_runtimes", {
        "project_id": body.project_id,
        "base_version_id": version["id"],
        "name": name,
        "custom_libraries": libraries,
        "notes": (body.notes or "").strip(),
        "revision": 1,
        "created_by": user["id"],
        "created_at": core.now(),
        "updated_at": core.now(),
    })
    core.audit("runtime.custom_created", user=user, resource_type="custom_runtime",
               resource_id=row["id"], project_id=body.project_id,
               changes={"name": name, "base_version_id": version["id"],
                        "libraries": len(libraries)},
               category="environment", request=request)
    return _custom_view(row)


@router.put("/api/runtimes/custom/{custom_id}")
def update_custom_runtime(custom_id: str, body: CustomRuntimeUpdateIn, request: Request,
                          user: dict = Depends(require_user)):
    """Edit a custom runtime — bumps `revision` and archives the previous state."""
    row = _custom_or_404(custom_id)
    core.assert_role(user, row.get("project_id", ""), "deployer")
    supplied = body.model_dump(exclude_none=True)
    supplied.pop("change_summary", None)
    if not supplied:
        raise HTTPException(422, "supply at least one field to update")

    changes: dict = {}
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(422, "name must not be empty")
        changes["name"] = name
    if body.base_version_id is not None:
        version = db.find_one("runtime_versions", {"id": body.base_version_id.strip()})
        if not version:
            raise HTTPException(404, f"runtime version '{body.base_version_id}' not found")
        changes["base_version_id"] = version["id"]
    if body.custom_libraries is not None:
        changes["custom_libraries"] = _norm_libraries(body.custom_libraries)
    if body.notes is not None:
        changes["notes"] = body.notes.strip()

    summary = (body.change_summary or "").strip() or \
        f"updated {', '.join(sorted(changes))}"
    _archive_custom_revision(row, user=user, change_summary=summary)

    changes["revision"] = int(row.get("revision", 1)) + 1
    changes["updated_at"] = core.now()
    changes["updated_by"] = user["id"]
    db.update("custom_runtimes", {"id": custom_id}, changes)
    core.audit("runtime.custom_updated", user=user, resource_type="custom_runtime",
               resource_id=custom_id, project_id=row.get("project_id", ""),
               changes={**changes, "change_summary": summary},
               category="environment", request=request)
    return _custom_view(_custom_or_404(custom_id))


@router.get("/api/runtimes/custom/{custom_id}/history")
def custom_runtime_history(custom_id: str, user: dict = Depends(require_user)):
    """Every archived revision of a custom runtime, newest first."""
    row = _custom_or_404(custom_id)
    core.assert_role(user, row.get("project_id", ""), "viewer")
    rows = db.find("custom_runtime_history", {"custom_runtime_id": custom_id}, limit=500)
    rows.sort(key=lambda r: (int(r.get("revision") or 0), int(r.get("changed_at") or 0)),
              reverse=True)
    return {"custom_runtime": _custom_view(row), "items": rows, "total": len(rows),
            "current_revision": int(row.get("revision", 1))}


@router.get("/api/environment-templates")
def list_templates(language: str = Query(default=""), framework: str = Query(default=""),
                   q: str = Query(default="")):
    rows = db.find("environment_templates", sort=("popularity", -1), limit=200)
    if language:
        rows = [r for r in rows if r.get("language") == language.strip().lower()]
    if framework:
        needle = framework.strip().lower()
        rows = [r for r in rows if needle in (r.get("framework") or "").lower()]
    if q:
        needle = q.strip().lower()
        rows = [r for r in rows if needle in (r.get("name") or "").lower()
                or needle in (r.get("description") or "").lower()]
    return rows


@router.get("/api/environment-templates/{template_id}")
def get_template(template_id: str):
    template = core.get_or_404("environment_templates", template_id, "template")
    return {**template, "runtime": _runtime(template.get("base_runtime_id", ""))}


# ================================================================ environments

@router.get("/api/environments")
def list_environments(project_id: str = Query(default=""), status: str = Query(default=""),
                      user: dict = Depends(require_user)):
    """Environments for one project, or across every project the caller can see."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        project_ids = [project_id]
    else:
        project_ids = [p["id"] for p in core.visible_projects(user)]
    rows: list[dict] = []
    for pid in project_ids:
        role = _effective_role(user, pid)
        for env in db.find("environments", {"project_id": pid}, sort=("created_at", -1),
                           limit=200):
            if status and env.get("status") != status.strip().lower():
                continue
            rows.append(_env_view(env, role))
    rows.sort(key=lambda e: e.get("updated_at") or e.get("created_at") or 0, reverse=True)
    return rows


@router.post("/api/environments")
def create_environment(body: EnvironmentIn, request: Request,
                       user: dict = Depends(require_user)):
    """Create an environment from a template and/or an explicit runtime + library set."""
    core.assert_role(user, body.project_id, "deployer")
    project = core.get_or_404("projects", body.project_id, "project")
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "environment name must not be empty")
    if any((e.get("name") or "").lower() == name.lower()
           for e in db.find("environments", {"project_id": body.project_id}, limit=200)):
        raise HTTPException(409, f"an environment named '{name}' already exists on this project")

    template = None
    if body.template_id:
        template = core.get_or_404("environment_templates", body.template_id, "template")

    runtime_id = (body.base_runtime_id or (template or {}).get("base_runtime_id") or "").strip()
    libraries = _norm_libraries(body.libraries or (template or {}).get("libraries") or [])
    env_vars = _norm_env_vars(body.env_vars or (template or {}).get("env_vars") or [])
    runtime = _runtime(runtime_id) or {}
    hints = COMMAND_HINTS.get(runtime.get("language", ""), {})
    build = (body.build_command or (template or {}).get("build_command")
             or hints.get("build", "")).strip()
    start = (body.start_command or (template or {}).get("start_command")
             or hints.get("start", "")).strip()
    status = body.status if body.status in ENV_STATUSES else "active"
    service_type = (body.service_type or _service_type(
        {"base_runtime_id": runtime_id, "project_id": body.project_id}, project))

    cfg = {"base_runtime_id": runtime_id, "libraries": libraries, "env_vars": env_vars,
           "build_command": build, "start_command": start}
    report = _validate_or_422(cfg, service_type, "create this environment")

    env = db.insert("environments", {
        "project_id": body.project_id,
        "name": name,
        "base_runtime_id": runtime_id,
        "runtime_label": runtime.get("label", runtime_id),
        "template_id": body.template_id or "",
        "service_type": service_type,
        "libraries": libraries,
        "env_vars": env_vars,
        "build_command": build,
        "start_command": start,
        "dockerfile": body.dockerfile or (template or {}).get("dockerfile", ""),
        "status": status,
        "current_version_id": "",
        "config_status": "not_synced",
        "last_synced_at": None,
        "git_branch": (body.git_branch or project.get("branch") or "main").strip(),
        "git_commit_hash": body.git_commit_hash.strip(),
        "created_at": core.now(),
        "updated_at": core.now(),
        "created_by": user["id"],
        "created_by_email": user.get("email", ""),
    })
    version = record_version(env, change_summary="Initial environment configuration",
                             user=user, label="v1")
    env = db.find_one("environments", {"id": env["id"]}) or env

    core.audit("environment.created", user=user, resource_type="environment",
               resource_id=env["id"], project_id=body.project_id,
               changes={"name": name, "base_runtime_id": runtime_id,
                        "template_id": body.template_id, "libraries": len(libraries)},
               category="environment", request=request)
    role = _effective_role(user, body.project_id)
    return {**_env_view(env, role), "version": _version_view(version, role),
            "validation": report}


@router.get("/api/environments/{env_id}")
def get_environment(env_id: str, user: dict = Depends(require_user)):
    env, role = _load_env(env_id, user, "viewer")
    versions = _versions_of(env_id)
    return {
        **_env_view(env, role),
        "runtime": _runtime(env.get("base_runtime_id", "")),
        "template": db.find_one("environment_templates", {"id": env.get("template_id", "")}),
        "version_count": len(versions),
        "latest_versions": [_version_view(v, role) for v in versions[:5]],
        "current_version": next((_version_view(v, role) for v in versions
                                 if v["id"] == env.get("current_version_id")), None),
        "git_links": db.find("environment_git_links", {"environment_id": env_id},
                             sort=("linked_at", -1), limit=20),
        "validation": validate_config(_config_of(env), service_type=_service_type(env)),
    }


@router.put("/api/environments/{env_id}")
def update_environment(env_id: str, body: EnvironmentUpdateIn, request: Request,
                       user: dict = Depends(require_user)):
    """Every accepted change writes a brand-new immutable version snapshot."""
    env, role = _load_env(env_id, user, "editor")
    changes = body.model_dump(exclude_none=True)
    changes.pop("change_summary", None)
    changes.pop("label", None)
    if not changes:
        raise HTTPException(422, "supply at least one field to update")

    updated = {**env}
    if "libraries" in changes:
        updated["libraries"] = _norm_libraries(changes["libraries"])
    if "env_vars" in changes:
        updated["env_vars"] = _norm_env_vars(changes["env_vars"])
    for field in ("name", "build_command", "start_command", "dockerfile", "git_branch",
                  "git_commit_hash", "template_id", "service_type"):
        if field in changes:
            updated[field] = str(changes[field]).strip()
    if "base_runtime_id" in changes:
        runtime_id = str(changes["base_runtime_id"]).strip()
        updated["base_runtime_id"] = runtime_id
        updated["runtime_label"] = (_runtime(runtime_id) or {}).get("label", runtime_id)
    if "status" in changes:
        status = str(changes["status"]).strip().lower()
        if status not in ENV_STATUSES:
            raise HTTPException(422, f"status must be one of {', '.join(ENV_STATUSES)}")
        updated["status"] = status
    if not (updated.get("name") or "").strip():
        raise HTTPException(422, "environment name must not be empty")

    service_type = _service_type(updated)
    report = _validate_or_422(_config_of(updated), service_type, "save this environment")

    previous_version = db.find_one("environment_versions",
                                   {"id": env.get("current_version_id", "")})
    diff = _diff_versions(previous_version, _config_of(updated))
    updated["updated_at"] = core.now()
    db.update("environments", {"id": env_id},
              {k: v for k, v in updated.items() if k != "id"})
    summary = body.change_summary.strip() or _summarise_diff(diff)
    version = record_version(updated, change_summary=summary, user=user, label=body.label)
    env = db.find_one("environments", {"id": env_id}) or updated

    core.audit("environment.updated", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"fields": sorted(changes.keys()), "version": version["version_number"],
                        "summary": summary},
               category="environment", request=request)
    return {**_env_view(env, role), "version": _version_view(version, role),
            "diff": diff, "validation": report}


def _summarise_diff(diff: dict) -> str:
    if diff.get("is_first_version"):
        return "Initial environment configuration"
    bits = []
    for bucket, label in (("added", "added"), ("removed", "removed"), ("changed", "changed")):
        entries = diff.get(bucket) or []
        if entries:
            names = ", ".join(e["name"] for e in entries[:3])
            more = f" +{len(entries) - 3} more" if len(entries) > 3 else ""
            bits.append(f"{label} {names}{more}")
    return "; ".join(bits).capitalize() if bits else "No functional changes"


@router.delete("/api/environments/{env_id}")
def delete_environment(env_id: str, request: Request, user: dict = Depends(require_user)):
    env, _ = _load_env(env_id, user, "admin")
    db.delete("environments", {"id": env_id})
    removed = {
        "versions": db.delete("environment_versions", {"environment_id": env_id}),
        "git_links": db.delete("environment_git_links", {"environment_id": env_id}),
        "config_files": db.delete("environment_config_files", {"environment_id": env_id}),
        "sync_events": db.delete("env_sync_events", {"environment_id": env_id}),
        "provisions": db.delete("environment_provisions", {"environment_id": env_id}),
    }
    core.audit("environment.deleted", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"name": env.get("name", ""), **removed},
               category="environment", request=request)
    return {"deleted": env_id, "name": env.get("name", ""), "cascaded": removed}


@router.post("/api/environments/{env_id}/rollback")
def rollback_environment(env_id: str, body: RollbackIn, request: Request,
                         user: dict = Depends(require_user)):
    """Restore a previous snapshot and record the restore itself as a new version."""
    env, role = _load_env(env_id, user, "deployer")
    target = core.get_or_404("environment_versions", body.version_id, "version")
    if target.get("environment_id") != env_id:
        raise HTTPException(400, "that version belongs to a different environment")
    if target.get("id") == env.get("current_version_id"):
        raise HTTPException(409, "that version is already the current environment configuration")

    restored = {
        **env,
        "base_runtime_id": target.get("base_runtime_id", ""),
        "runtime_label": target.get("runtime_label") or
        (_runtime(target.get("base_runtime_id", "")) or {}).get("label", ""),
        "libraries": target.get("libraries") or [],
        "env_vars": target.get("env_vars") or [],
        "build_command": target.get("build_command", ""),
        "start_command": target.get("start_command", ""),
        "dockerfile": target.get("dockerfile", env.get("dockerfile", "")),
        "config_status": "out_of_sync",
        "updated_at": core.now(),
    }
    db.update("environments", {"id": env_id},
              {k: v for k, v in restored.items() if k != "id"})
    summary = (f"Rolled back to {target.get('label') or 'v' + str(target.get('version_number'))}"
               + (f" — {body.reason.strip()}" if body.reason.strip() else ""))
    version = record_version(restored, change_summary=summary, user=user,
                             rolled_back_from=target["id"])
    env = db.find_one("environments", {"id": env_id}) or restored

    core.audit("environment.rolled_back", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"from_version": env.get("version_number"),
                        "restored_version": target.get("version_number"),
                        "reason": body.reason.strip()},
               category="environment", request=request)
    core.notify(user["id"], type="environment", severity="warning",
                title=f"{env.get('name', 'Environment')} rolled back",
                message=f"Configuration restored to {target.get('label')} "
                        f"as {version['label']}.",
                meta={"environment_id": env_id, "version_id": version["id"],
                      "restored_from": target["id"]})
    return {**_env_view(env, role), "version": _version_view(version, role),
            "restored_from": _version_view(target, role),
            "validation": validate_config(_config_of(env),
                                          service_type=_service_type(env))}


# ================================================================ versions + git linking

@router.get("/api/environments/versions/{version_id}")
def get_version(version_id: str, user: dict = Depends(require_user)):
    """One immutable snapshot plus its diff against the version that preceded it."""
    version = core.get_or_404("environment_versions", version_id, "version")
    core.assert_role(user, version.get("project_id", ""), "viewer")
    role = _effective_role(user, version.get("project_id", ""))
    history = _versions_of(version["environment_id"])
    older = [v for v in history
             if int(v.get("version_number", 0)) < int(version.get("version_number", 0))]
    previous = older[0] if older else None
    return {
        "version": _version_view(version, role),
        "previous_version_id": (previous or {}).get("id"),
        "previous_version_label": (previous or {}).get("label"),
        "diff": _diff_versions(previous, version),
        "environment_id": version["environment_id"],
        "is_current": bool(version.get("is_current")),
        "git_links": db.find("environment_git_links", {"version_id": version_id}, limit=20),
    }


@router.post("/api/environments/versions/link-git")
def link_git(body: LinkGitIn, request: Request, user: dict = Depends(require_user)):
    """Bind a version to an exact branch + commit so deploys are reproducible."""
    version = core.get_or_404("environment_versions", body.version_id, "version")
    core.assert_role(user, version.get("project_id", ""), "editor")
    branch = body.git_branch.strip()
    commit = body.git_commit_hash.strip()
    if not branch:
        raise HTTPException(422, "git_branch must not be empty — pick the branch this "
                                 "environment version was built from")
    if not SHA_RE.match(commit):
        raise HTTPException(422, "git_commit_hash must be a 7-40 character hexadecimal "
                                 "commit sha (e.g. 9f3c1ab)")

    existing = db.find_one("environment_git_links", {"version_id": version["id"]})
    payload = {
        "environment_id": version["environment_id"],
        "version_id": version["id"],
        "project_id": version.get("project_id", ""),
        "git_branch": branch,
        "git_commit_hash": commit.lower(),
        "short_commit": commit.lower()[:7],
        "linked_by": user["id"],
        "linked_by_email": user.get("email", ""),
        "linked_at": core.now(),
    }
    if existing:
        db.update("environment_git_links", {"id": existing["id"]}, payload)
        link = {**existing, **payload}
    else:
        link = db.insert("environment_git_links", payload)

    db.update("environment_versions", {"id": version["id"]},
              {"git_branch": branch, "git_commit_hash": commit.lower()})
    if version.get("is_current"):
        db.update("environments", {"id": version["environment_id"]},
                  {"git_branch": branch, "git_commit_hash": commit.lower(),
                   "updated_at": core.now()})
    core.audit("environment.git_linked", user=user, resource_type="environment_version",
               resource_id=version["id"], project_id=version.get("project_id", ""),
               changes={"branch": branch, "commit": commit.lower()[:7]},
               category="environment", request=request)
    return link


@router.get("/api/environments/{env_id}/versions")
def list_versions(env_id: str, user: dict = Depends(require_user)):
    """Newest-first version history with a per-entry diff against its predecessor."""
    env, role = _load_env(env_id, user, "viewer")
    history = _versions_of(env_id)
    links = {l.get("version_id"): l for l in
             db.find("environment_git_links", {"environment_id": env_id}, limit=500)}
    rows = []
    for index, version in enumerate(history):
        previous = history[index + 1] if index + 1 < len(history) else None
        rows.append({
            **_version_view(version, role),
            "diff": _diff_versions(previous, version),
            "git_link": links.get(version["id"]),
        })
    return {"environment_id": env_id, "environment_name": env.get("name", ""),
            "current_version_id": env.get("current_version_id", ""),
            "total": len(rows), "versions": rows}


@router.get("/api/environments/{env_id}/git-links")
def list_git_links(env_id: str, user: dict = Depends(require_user)):
    env, _ = _load_env(env_id, user, "viewer")
    links = db.find("environment_git_links", {"environment_id": env_id},
                    sort=("linked_at", -1), limit=200)
    numbers = {v["id"]: v.get("label") or f"v{v.get('version_number')}"
               for v in _versions_of(env_id)}
    return [{**link, "version_label": numbers.get(link.get("version_id", ""), "")}
            for link in links]


@router.get("/api/projects/{project_id}/git-branches")
def git_branches(project_id: str, user: dict = Depends(core.require_role("viewer"))):
    """Stub Git adapter — deterministic branch metadata derived from the project row."""
    project = core.get_or_404("projects", project_id, "project")
    branches = _git_branches(project)
    return {
        "project_id": project_id,
        "repo_url": project.get("repo_url", ""),
        "provider": project.get("provider", "github"),
        "default_branch": project.get("branch") or "main",
        "branches": branches,
        "fetched_at": core.iso(),
        "adapter": "stub",
    }


# ================================================================ config files in git

def _store_config_file(env: dict, path: str, content: str, source: str) -> dict:
    parsed = parse_config_file(path, content)
    payload = {
        "environment_id": env["id"],
        "project_id": env.get("project_id", ""),
        "path": path,
        "content": content,
        "parsed": parsed,
        "source": source,
        "synced_at": core.now(),
        "size_bytes": len(content.encode()),
    }
    existing = db.find_one("environment_config_files",
                           {"environment_id": env["id"], "path": path})
    if existing:
        db.update("environment_config_files", {"id": existing["id"]}, payload)
        return {**existing, **payload}
    return db.insert("environment_config_files", payload)


def _config_files(env_id: str) -> list[dict]:
    rows = db.find("environment_config_files", {"environment_id": env_id}, limit=100)
    order = {path: index for index, path in enumerate(CONFIG_PATHS)}
    return sorted(rows, key=lambda r: order.get(r.get("path", ""), 99))


@router.post("/api/environments/{env_id}/config/import")
def import_config(env_id: str, body: ImportConfigIn, request: Request,
                  user: dict = Depends(require_user)):
    """Read Dockerfile / docker-compose.yml / .env.example / cloudlaunch.yaml from the
    linked repo (deterministically generated offline), parse them and report the delta."""
    env, role = _load_env(env_id, user, "editor")
    project = core.get_or_404("projects", env.get("project_id", ""), "project")
    wanted = [p for p in (body.paths or list(CONFIG_PATHS))]
    generated = [f for f in _generate_config_files(env, project) if f["path"] in wanted]
    if not generated:
        raise HTTPException(422, "no importable config files matched — supported paths are "
                                 + ", ".join(CONFIG_PATHS))

    branch = (body.git_branch or env.get("git_branch") or project.get("branch")
              or "main").strip()
    stored = [_store_config_file(env, f["path"], f["content"], f"git:{branch}")
              for f in generated]
    parsed = _merge_parsed(stored)
    changes = _drift(env, parsed)

    applied = False
    version = None
    if body.apply and changes:
        merged_libs = {(l.get("name") or "").lower(): l for l in env.get("libraries") or []}
        for lib in parsed.get("libraries") or []:
            merged_libs[(lib.get("name") or "").lower()] = lib
        merged_vars = {(v.get("key") or "").upper(): v for v in env.get("env_vars") or []}
        for var in parsed.get("env_vars") or []:
            key = (var.get("key") or "").upper()
            if key in merged_vars:
                keep = merged_vars[key]
                merged_vars[key] = {**keep, "secret": keep.get("secret") or var.get("secret")}
            else:
                merged_vars[key] = var
        updated = {
            **env,
            "libraries": list(merged_libs.values()),
            "env_vars": list(merged_vars.values()),
            "build_command": parsed.get("build_command") or env.get("build_command", ""),
            "start_command": parsed.get("start_command") or env.get("start_command", ""),
            "config_status": "out_of_sync",
            "last_import_at": core.now(),
            "updated_at": core.now(),
        }
        db.update("environments", {"id": env_id},
                  {k: v for k, v in updated.items() if k != "id"})
        version = record_version(
            updated, user=user,
            change_summary=f"Imported {len(stored)} config file(s) from {branch} "
                           f"({len(changes)} change(s))")
        env = db.find_one("environments", {"id": env_id}) or updated
        applied = True

    core.audit("environment.config_imported", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"files": [f["path"] for f in stored], "branch": branch,
                        "changes": len(changes), "applied": applied},
               category="environment", request=request)
    return {
        "environment_id": env_id,
        "branch": branch,
        "files": [{k: v for k, v in f.items() if k != "content"} for f in stored],
        "parsed": {**parsed, "env_vars": _mask_env_vars(parsed.get("env_vars") or [], role)},
        "changes": changes,
        "applied": applied,
        "version": _version_view(version, role) if version else None,
        "environment": _env_view(env, role),
        "imported_at": core.iso(),
    }


@router.get("/api/environments/{env_id}/config")
def get_config(env_id: str, user: dict = Depends(require_user)):
    env, role = _load_env(env_id, user, "viewer")
    files = _config_files(env_id)
    parsed = _merge_parsed(files)
    last = max((f.get("synced_at") or 0 for f in files), default=0)
    return {
        "environment_id": env_id,
        "files": [{**f, "parsed": {**(f.get("parsed") or {}),
                                   "env_vars": _mask_env_vars(
                                       (f.get("parsed") or {}).get("env_vars") or [], role)}}
                  for f in files],
        "parsed": {"libraries": parsed.get("libraries") or [],
                   "env_vars": _mask_env_vars(parsed.get("env_vars") or [], role),
                   "build_command": parsed.get("build_command", ""),
                   "start_command": parsed.get("start_command", ""),
                   "base_runtime_id": parsed.get("base_runtime_id", "")},
        "last_synced_at": core.iso(last) if last else None,
        "config_status": env.get("config_status", "not_synced"),
        "drift": _drift(env, parsed) if files else [],
        "supported_paths": list(CONFIG_PATHS),
    }


@router.put("/api/environments/{env_id}/config")
def put_config(env_id: str, body: ConfigFileIn, request: Request,
               user: dict = Depends(require_user)):
    """Edit one config file in place — re-parses it and marks the environment out of sync."""
    env, role = _load_env(env_id, user, "editor")
    path = body.path.strip()
    if not path:
        raise HTTPException(422, "path must not be empty")
    if not body.content.strip():
        raise HTTPException(422, "content must not be empty — delete the file instead")

    stored = _store_config_file(env, path, body.content, "manual")
    parsed = stored["parsed"]
    version = record_version(
        env, user=user,
        change_summary=f"Edited {path} — {len(parsed.get('libraries') or [])} librar(ies) "
                       f"and {len(parsed.get('env_vars') or [])} variable(s) parsed")
    db.update("environments", {"id": env_id},
              {"config_status": "out_of_sync", "updated_at": core.now()})
    env = db.find_one("environments", {"id": env_id}) or env

    core.audit("environment.config_updated", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"path": path, "bytes": stored["size_bytes"],
                        "version": version["version_number"]},
               category="environment", request=request)
    return {
        "environment_id": env_id,
        "file": {**stored, "parsed": {**parsed,
                                      "env_vars": _mask_env_vars(parsed.get("env_vars") or [],
                                                                 role)}},
        "version": _version_view(version, role),
        "config_status": "out_of_sync",
        "drift": _drift(env, _merge_parsed(_config_files(env_id))),
        "message": f"{path} saved — run sync-env to push it to the deployment pipeline.",
    }


@router.post("/api/environments/{env_id}/sync-env")
def sync_env(env_id: str, request: Request, user: dict = Depends(require_user)):
    """Push the current configuration to the deployment pipeline (validated first)."""
    env, role = _load_env(env_id, user, "editor")
    report = validate_config(_config_of(env), service_type=_service_type(env))
    previous = db.find("env_sync_events", {"environment_id": env_id},
                       sort=("timestamp", -1), limit=1)
    previous_keys = set((previous[0].get("keys") if previous else []) or [])
    keys = [v.get("key", "") for v in env.get("env_vars") or []]
    changed_keys = sorted(set(keys) ^ previous_keys) or []

    if not report["valid"]:
        event = db.insert("env_sync_events", {
            "environment_id": env_id,
            "project_id": env.get("project_id", ""),
            "status": "failed",
            "detail": f"Validation blocked the sync: {report['errors'][0]['message']}",
            "changed_keys": changed_keys,
            "keys": keys,
            "errors": report["errors"],
            "user_id": user["id"],
            "timestamp": core.now(),
            "created_at": core.iso(),
        })
        core.audit("environment.sync_failed", user=user, resource_type="environment",
                   resource_id=env_id, project_id=env.get("project_id", ""),
                   changes={"errors": len(report["errors"])}, category="environment",
                   request=request)
        raise HTTPException(409, {
            "message": "environment configuration is invalid — fix the blocking problems "
                       "before syncing",
            "validation": report,
            "event_id": event["id"],
        })

    detail = (f"Synced {len(env.get('libraries') or [])} librar(ies) and {len(keys)} "
              f"variable(s) to the {env.get('runtime_label') or env.get('base_runtime_id')} "
              "build pipeline")
    event = db.insert("env_sync_events", {
        "environment_id": env_id,
        "project_id": env.get("project_id", ""),
        "status": "success",
        "detail": detail,
        "changed_keys": changed_keys,
        "keys": keys,
        "errors": [],
        "warnings": report["warnings"],
        "user_id": user["id"],
        "timestamp": core.now(),
        "created_at": core.iso(),
    })
    db.update("environments", {"id": env_id},
              {"config_status": "in_sync", "last_synced_at": core.now(),
               "updated_at": core.now()})
    env = db.find_one("environments", {"id": env_id}) or env

    core.audit("environment.synced", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"changed_keys": changed_keys, "warnings": len(report["warnings"])},
               category="environment", request=request)
    core.notify(user["id"], type="environment", severity="success",
                title=f"{env.get('name', 'Environment')} synced",
                message=detail,
                meta={"environment_id": env_id, "event_id": event["id"]})
    return {"event": event, "validation": report, "environment": _env_view(env, role),
            "changed_keys": changed_keys, "status": "success"}


@router.get("/api/environments/{env_id}/sync-events")
def list_sync_events(env_id: str, page: int = 1, page_size: int = 25,
                     user: dict = Depends(require_user)):
    _load_env(env_id, user, "viewer")
    rows = db.find("env_sync_events", {"environment_id": env_id},
                   sort=("timestamp", -1), limit=1000)
    payload = core.paginate(rows, page, page_size)
    payload["last_success_at"] = next((core.iso(r["timestamp"]) for r in rows
                                       if r.get("status") == "success"), None)
    return payload


# ================================================================ validation endpoints

@router.post("/api/environments/validate")
def validate_payload(body: ValidatePayloadIn, user: dict = Depends(require_user)):
    """Validate an unsaved builder payload — used live by the environment builder form."""
    raw = body.payload if isinstance(body.payload, dict) else body.model_dump()
    cfg = {
        "base_runtime_id": (raw.get("base_runtime_id") or "").strip(),
        "libraries": _norm_libraries(raw.get("libraries")),
        "env_vars": _norm_env_vars(raw.get("env_vars")),
        "build_command": raw.get("build_command") or "",
        "start_command": raw.get("start_command") or "",
    }
    service_type = raw.get("service_type") or ""
    if service_type not in SERVICE_RULES:
        project = db.find_one("projects", {"id": raw.get("project_id") or ""})
        service_type = _service_type({"base_runtime_id": cfg["base_runtime_id"]}, project)
    return validate_config(cfg, service_type=service_type)


@router.post("/api/environments/{env_id}/validate")
def validate_environment(env_id: str, user: dict = Depends(require_user)):
    """Validate a saved environment exactly as the deploy gate will."""
    env, _ = _load_env(env_id, user, "viewer")
    report = validate_config(_config_of(env), service_type=_service_type(env))
    return {**report, "environment_id": env_id, "environment_name": env.get("name", "")}


# ================================================================ deployment gate

def _project_environment(project_id: str) -> dict | None:
    """The environment a deploy should use: the active one, else the newest."""
    rows = db.find("environments", {"project_id": project_id}, sort=("created_at", -1),
                   limit=200)
    active = [e for e in rows if e.get("status") == "active"]
    return (active or rows or [None])[0]


@router.post("/api/deployments/{deployment_id}/validate-environment")
def validate_deployment_environment(deployment_id: str, user: dict = Depends(require_user)):
    """Compatibility gate rendered by the deployment preview modal before a deploy runs."""
    deployment = core.get_or_404("deployments", deployment_id, "deployment")
    project_id = deployment.get("project_id", "")
    core.assert_role(user, project_id, "viewer")
    role = _effective_role(user, project_id)
    project = db.find_one("projects", {"id": project_id}) or {}

    env_id = deployment.get("environment_id") or deployment.get("env_id") or ""
    env = db.find_one("environments", {"id": env_id}) if env_id else None
    env = env or _project_environment(project_id)
    if not env:
        raise HTTPException(404, "this project has no environment to deploy — create one "
                                 "in the environment builder first")

    report = validate_config(_config_of(env), service_type=_service_type(env, project))
    blocking = list(report["errors"])
    warnings = list(report["warnings"])

    region_id = (deployment.get("region") or project.get("region") or "us-east-1").strip()
    region = REGIONS.get(region_id)
    runtime = _runtime(env.get("base_runtime_id", "")) or {}
    if not region:
        warnings.append(_finding(
            "region_unknown", "region", f"'{region_id}' is not a known CloudLaunch region.",
            f"Pick one of {', '.join(sorted(REGIONS))}.", SEVERITY_WARNING))
    elif runtime:
        if runtime.get("language") not in region["languages"]:
            blocking.append(_finding(
                "region_runtime_unsupported", "region",
                f"{runtime.get('label')} cannot run in {region['name']}.",
                f"Deploy to a region that supports {runtime.get('language')} "
                f"(for example us-east-1), or switch the base runtime.",
                SEVERITY_CRITICAL))
        max_mb = region.get("max_image_mb")
        if max_mb and int(runtime.get("size_mb", 0)) > int(max_mb):
            blocking.append(_finding(
                "region_image_too_large", "base_runtime_id",
                f"{runtime.get('label')} is {runtime.get('size_mb')}MB — {region['name']} "
                f"only accepts images up to {max_mb}MB.",
                "Use a slimmer base image or deploy to a standard region.",
                SEVERITY_CRITICAL))

    deployed_runtime = (deployment.get("runtime") or deployment.get("runtime_version")
                        or "").strip()
    if deployed_runtime and deployed_runtime != env.get("base_runtime_id"):
        warnings.append(_finding(
            "runtime_drift", "base_runtime_id",
            f"This deployment was created for {deployed_runtime} but the environment now "
            f"targets {env.get('base_runtime_id')}.",
            f"Re-run the build so the container is rebuilt on "
            f"{env.get('base_runtime_id')}.", SEVERITY_WARNING))

    deployed_version_id = (deployment.get("environment_version_id")
                           or deployment.get("version_id") or "")
    current_id = env.get("current_version_id", "")
    deployed_version = db.find_one("environment_versions", {"id": deployed_version_id}) \
        if deployed_version_id else None
    if deployed_version and deployed_version_id != current_id:
        current = db.find_one("environment_versions", {"id": current_id}) or {}
        warnings.append(_finding(
            "environment_version_drift", "current_version_id",
            f"The running deployment is on {deployed_version.get('label')} while the "
            f"environment is on {current.get('label', 'a newer version')}.",
            "Deploy again to roll the newest environment version out.", SEVERITY_WARNING))

    return {
        "compatible": not blocking,
        "deployment_id": deployment_id,
        "blocking": blocking,
        "warnings": warnings,
        "info": report["info"],
        "environment": _env_view(env, role),
        "region": {"id": region_id, **(region or {"name": region_id, "languages": []})},
        "runtime": runtime,
        "checked_at": core.iso(),
    }


# ================================================================ provisioning

def _resolve_version_for(project_id: str, *, git_commit_hash: str = "", git_branch: str = "",
                         environment_id: str = "") -> tuple[dict | None, dict | None, str]:
    """Resolve (environment, version, how) from a git link, falling back to the current env."""
    links = db.find("environment_git_links", {"project_id": project_id},
                    sort=("linked_at", -1), limit=500)
    commit = (git_commit_hash or "").strip().lower()
    branch = (git_branch or "").strip()
    match = None
    how = "project_default"
    if commit:
        match = next((l for l in links if (l.get("git_commit_hash") or "").startswith(commit)
                      or commit.startswith(l.get("git_commit_hash") or "\0")), None)
        how = "git_commit" if match else how
    if not match and branch:
        match = next((l for l in links if l.get("git_branch") == branch), None)
        how = "git_branch" if match else how
    if match and (not environment_id or match.get("environment_id") == environment_id):
        env = db.find_one("environments", {"id": match.get("environment_id")})
        version = db.find_one("environment_versions", {"id": match.get("version_id")})
        if env and version:
            return env, version, how

    env = db.find_one("environments", {"id": environment_id}) if environment_id else None
    env = env or _project_environment(project_id)
    if not env:
        return None, None, "none"
    version = db.find_one("environment_versions", {"id": env.get("current_version_id", "")})
    return env, version, "current_version"


@router.post("/api/environments/provision")
def provision_environment(body: ProvisionIn, request: Request,
                          user: dict = Depends(require_user)):
    """Resolve + 'provision' the environment for a git push or a manual deploy trigger."""
    core.assert_role(user, body.project_id, "deployer")
    env, version, how = _resolve_version_for(
        body.project_id, git_commit_hash=body.git_commit_hash, git_branch=body.git_branch,
        environment_id=body.environment_id)
    if not env:
        raise HTTPException(404, "this project has no environment to provision — create one "
                                 "in the environment builder first")

    payload = version or env
    cfg = {
        "base_runtime_id": payload.get("base_runtime_id", ""),
        "libraries": payload.get("libraries") or [],
        "env_vars": payload.get("env_vars") or [],
        "build_command": payload.get("build_command", ""),
        "start_command": payload.get("start_command", ""),
    }
    report = validate_config(cfg, service_type=_service_type(env))
    runtime = _runtime(cfg["base_runtime_id"]) or {}
    libraries = cfg["libraries"]
    # Deterministic "install time": base image pull + per-library resolution.
    duration = round(4.0 + len(libraries) * 1.4 + int(runtime.get("size_mb", 100)) / 40, 1)
    commit = (body.git_commit_hash or (version or {}).get("git_commit_hash")
              or env.get("git_commit_hash") or "").strip().lower()
    branch = (body.git_branch or (version or {}).get("git_branch")
              or env.get("git_branch") or "main").strip()

    provision = db.insert("environment_provisions", {
        "project_id": body.project_id,
        "environment_id": env["id"],
        "environment_name": env.get("name", ""),
        "version_id": (version or {}).get("id", ""),
        "version_label": (version or {}).get("label", ""),
        "deployment_id": body.deployment_id,
        "git_branch": branch,
        "git_commit_hash": commit,
        "resolved_via": how,
        "status": "succeeded" if report["valid"] else "failed",
        "libraries_installed": len(libraries) if report["valid"] else 0,
        "duration_seconds": duration,
        "base_runtime_id": cfg["base_runtime_id"],
        "runtime_label": runtime.get("label", ""),
        "detail": ("Installed "
                   f"{len(libraries)} librar(ies) on {runtime.get('label', 'the base image')}"
                   if report["valid"]
                   else f"Blocked by {len(report['errors'])} validation error(s)"),
        "provisioned_at": core.now(),
        "created_at": core.iso(),
        "provisioned_by": user["id"],
    })
    core.audit("environment.provisioned", user=user, resource_type="environment",
               resource_id=env["id"], project_id=body.project_id,
               changes={"version": (version or {}).get("label", ""), "resolved_via": how,
                        "status": provision["status"], "commit": commit[:7]},
               category="environment", request=request)
    if body.deployment_id:
        core.log_event(body.deployment_id, "environment_provisioned",
                       project_id=body.project_id, user_id=user["id"],
                       details=provision["detail"], status=provision["status"])
    return {**provision, "validation": report,
            "environment": _env_view(env, _effective_role(user, body.project_id))}


@router.get("/api/environments/{env_id}/provisions")
def list_provisions(env_id: str, page: int = 1, page_size: int = 25,
                    user: dict = Depends(require_user)):
    _load_env(env_id, user, "viewer")
    rows = db.find("environment_provisions", {"environment_id": env_id},
                   sort=("provisioned_at", -1), limit=1000)
    return core.paginate(rows, page, page_size)


# ================================================================ IDE environment sync

def _version_number_of(value: str, history: list[dict]) -> int | None:
    """Resolve 'v3', '3' or a version id to a version number."""
    text = (value or "").strip().lower().lstrip("v")
    if not text:
        return None
    for version in history:
        if version["id"] == value.strip():
            return int(version.get("version_number", 0))
    return int(text) if text.isdigit() else None


@router.get("/api/environments/{env_id}/ide-status")
def ide_status(env_id: str, installed_version: str = Query(default=""),
               plugin_id: str = Query(default=""), user: dict = Depends(require_user)):
    """Drives the in-app IDE panel banner: in sync, or prompt to sync / update."""
    env, _ = _load_env(env_id, user, "viewer")
    history = _versions_of(env_id)
    current = next((v for v in history if v["id"] == env.get("current_version_id")),
                   history[0] if history else None)
    current_number = int((current or {}).get("version_number", 0))

    provisions = db.find("environment_provisions", {"environment_id": env_id},
                         sort=("provisioned_at", -1), limit=50)
    deployed_version = next(
        (v for p in provisions for v in history if v["id"] == p.get("version_id")), None)

    if not installed_version and plugin_id:
        rows = db.find("environment_ide_syncs",
                       {"environment_id": env_id, "plugin_id": plugin_id, "user_id": user["id"]},
                       sort=("synced_at", -1), limit=1)
        installed_version = rows[0].get("version_id", "") if rows else ""

    installed_number = _version_number_of(installed_version, history)
    if installed_number is None:
        in_sync, action = False, "sync"
        message = (f"The IDE has not synced this environment yet — pull "
                   f"{(current or {}).get('label', 'v1')} to match the cloud build.")
    elif installed_number == current_number:
        in_sync, action = True, "none"
        message = (f"IDE is on {(current or {}).get('label')} — identical to the cloud "
                   "environment.")
    elif installed_number < current_number:
        behind = current_number - installed_number
        in_sync, action = False, "update"
        message = (f"IDE is {behind} version(s) behind — update to "
                   f"{(current or {}).get('label')} to pick up the latest libraries.")
    else:
        in_sync, action = False, "sync"
        message = ("IDE has local changes ahead of the cloud environment — sync them up "
                   "so deploys use the same configuration.")

    return {
        "environment_id": env_id,
        "environment_name": env.get("name", ""),
        "in_sync": in_sync,
        "action": action,
        "message": message,
        "installed_version": installed_version or None,
        "installed_version_number": installed_number,
        "linked_version": {"id": (current or {}).get("id", ""),
                           "label": (current or {}).get("label", ""),
                           "version_number": current_number,
                           "change_summary": (current or {}).get("change_summary", "")},
        "deployed_version": {"id": (deployed_version or {}).get("id", ""),
                             "label": (deployed_version or {}).get("label", ""),
                             "version_number": int((deployed_version or {})
                                                   .get("version_number", 0)),
                             "provisioned_at": core.iso(provisions[0]["provisioned_at"])
                             if provisions else None} if deployed_version else None,
        "checked_at": core.iso(),
    }


@router.post("/api/environments/{env_id}/ide-sync")
def ide_sync(env_id: str, body: IdeSyncIn, request: Request,
             user: dict = Depends(require_user)):
    """Mark an IDE plugin as synced to the environment's current version."""
    env, role = _load_env(env_id, user, "editor")
    plugin = core.get_or_404("ide_plugins", body.plugin_id.strip(), "ide plugin")
    history = _versions_of(env_id)
    current = next((v for v in history if v["id"] == env.get("current_version_id")),
                   history[0] if history else None)
    if not current:
        raise HTTPException(409, "this environment has no versions to sync yet")

    synced_at = core.now()
    record = db.insert("environment_ide_syncs", {
        "environment_id": env_id,
        "project_id": env.get("project_id", ""),
        "plugin_id": plugin["id"],
        "plugin_name": plugin.get("name", ""),
        "user_id": user["id"],
        "version_id": current["id"],
        "version_number": int(current.get("version_number", 0)),
        "version_label": current.get("label", ""),
        "synced_at": synced_at,
        "created_at": core.iso(synced_at),
    })
    core.audit("environment.ide_synced", user=user, resource_type="environment",
               resource_id=env_id, project_id=env.get("project_id", ""),
               changes={"plugin_id": plugin["id"], "version": current.get("label", "")},
               category="environment", request=request)
    return {
        "sync": record,
        "in_sync": True,
        "action": "none",
        "message": f"{plugin.get('name', 'The IDE plugin')} is now on "
                   f"{current.get('label')} — {len(env.get('libraries') or [])} librar(ies) "
                   f"and {len(env.get('env_vars') or [])} variable(s) mirrored locally.",
        "linked_version": _version_view(current, role),
        "environment": _env_view(env, role),
    }


# ================================================================ seed data

def _dockerfile_for(image: str, install: str, start: str) -> str:
    return (f"FROM {image}\nWORKDIR /app\nCOPY . .\n{install}\nEXPOSE 8080\nCMD {start}\n")


ENVIRONMENT_TEMPLATES = [
    {
        "id": "tpl-node-express", "name": "Node + Express API", "language": "node",
        "framework": "express", "base_runtime_id": "node-20", "icon": "server",
        "popularity": 92, "is_public": True,
        "description": "Minimal REST API on Express 4 with CORS, dotenv and a health route.",
        "libraries": [{"name": "express", "version": "4.19.2"},
                      {"name": "cors", "version": "2.8.5"},
                      {"name": "dotenv", "version": "16.4.5"},
                      {"name": "pino", "version": "9.3.2"}],
        "env_vars": [{"key": "PORT", "value": "8080", "secret": False},
                     {"key": "NODE_ENV", "value": "production", "secret": False},
                     {"key": "DATABASE_URL", "value": "", "secret": True}],
        "build_command": "npm ci", "start_command": "node src/server.js",
    },
    {
        "id": "tpl-nextjs", "name": "Next.js App Router", "language": "node",
        "framework": "next.js", "base_runtime_id": "node-20", "icon": "layout",
        "popularity": 98, "is_public": True,
        "description": "Server-rendered React with the App Router, Tailwind and ISR ready.",
        "libraries": [{"name": "next", "version": "14.2.5"},
                      {"name": "react", "version": "18.3.1"},
                      {"name": "react-dom", "version": "18.3.1"},
                      {"name": "tailwindcss", "version": "3.4.7"}],
        "env_vars": [{"key": "NODE_ENV", "value": "production", "secret": False},
                     {"key": "NEXT_PUBLIC_API_URL", "value": "https://api.example.com",
                      "secret": False},
                     {"key": "REVALIDATE_SECRET", "value": "", "secret": True}],
        "build_command": "npm ci && npm run build", "start_command": "npm run start",
    },
    {
        "id": "tpl-react-spa", "name": "React SPA (Vite)", "language": "node",
        "framework": "react", "base_runtime_id": "node-20", "icon": "atom",
        "popularity": 89, "is_public": True,
        "description": "Client-rendered React bundled by Vite and served from the CDN edge.",
        "libraries": [{"name": "react", "version": "18.3.1"},
                      {"name": "react-dom", "version": "18.3.1"},
                      {"name": "vite", "version": "5.4.0"},
                      {"name": "react-router-dom", "version": "6.26.0"}],
        "env_vars": [{"key": "VITE_API_URL", "value": "https://api.example.com",
                      "secret": False},
                     {"key": "NODE_ENV", "value": "production", "secret": False}],
        "build_command": "npm ci && npm run build", "start_command": "npx serve dist",
    },
    {
        "id": "tpl-fastapi", "name": "Python + FastAPI", "language": "python",
        "framework": "fastapi", "base_runtime_id": "python-3.12", "icon": "bolt",
        "popularity": 95, "is_public": True,
        "description": "Async API with Pydantic v2 models, SQLAlchemy 2 and uvicorn workers.",
        "libraries": [{"name": "fastapi", "version": "0.115.0"},
                      {"name": "uvicorn", "version": "0.30.6"},
                      {"name": "pydantic", "version": "2.8.2"},
                      {"name": "sqlalchemy", "version": "2.0.32"}],
        "env_vars": [{"key": "DATABASE_URL", "value": "", "secret": True},
                     {"key": "LOG_LEVEL", "value": "info", "secret": False},
                     {"key": "PORT", "value": "8080", "secret": False}],
        "build_command": "pip install -r requirements.txt",
        "start_command": "uvicorn app.main:app --host 0.0.0.0 --port $PORT",
    },
    {
        "id": "tpl-django", "name": "Django + Postgres", "language": "python",
        "framework": "django", "base_runtime_id": "python-3.12", "icon": "database",
        "popularity": 87, "is_public": True,
        "description": "Batteries-included Django 5 with gunicorn, WhiteNoise and migrations.",
        "libraries": [{"name": "django", "version": "5.0.8"},
                      {"name": "gunicorn", "version": "22.0.0"},
                      {"name": "psycopg", "version": "3.2.1"},
                      {"name": "whitenoise", "version": "6.7.0"}],
        "env_vars": [{"key": "DJANGO_SECRET_KEY", "value": "", "secret": True},
                     {"key": "DATABASE_URL", "value": "", "secret": True},
                     {"key": "DJANGO_ALLOWED_HOSTS", "value": "*", "secret": False}],
        "build_command": "pip install -r requirements.txt && python manage.py collectstatic --noinput",
        "start_command": "gunicorn config.wsgi:application --bind 0.0.0.0:$PORT",
    },
    {
        "id": "tpl-flask", "name": "Flask Micro Service", "language": "python",
        "framework": "flask", "base_runtime_id": "python-3.11", "icon": "flask",
        "popularity": 74, "is_public": True,
        "description": "Small Flask app behind gunicorn — ideal for webhooks and glue code.",
        "libraries": [{"name": "flask", "version": "3.0.3"},
                      {"name": "gunicorn", "version": "22.0.0"},
                      {"name": "requests", "version": "2.32.3"}],
        "env_vars": [{"key": "FLASK_ENV", "value": "production", "secret": False},
                     {"key": "WEBHOOK_SECRET", "value": "", "secret": True}],
        "build_command": "pip install -r requirements.txt",
        "start_command": "gunicorn app:app --bind 0.0.0.0:$PORT",
    },
    {
        "id": "tpl-go-fiber", "name": "Go + Fiber API", "language": "go",
        "framework": "fiber", "base_runtime_id": "go-1.22", "icon": "rocket",
        "popularity": 81, "is_public": True,
        "description": "Compiled single-binary HTTP API with structured logging.",
        "libraries": [{"name": "github.com/gofiber/fiber/v2", "version": "2.52.5"},
                      {"name": "go.uber.org/zap", "version": "1.27.0"}],
        "env_vars": [{"key": "PORT", "value": "8080", "secret": False},
                     {"key": "DATABASE_URL", "value": "", "secret": True}],
        "build_command": "go build -o bin/api ./cmd/api", "start_command": "./bin/api",
    },
    {
        "id": "tpl-rails", "name": "Ruby on Rails", "language": "ruby", "framework": "rails",
        "base_runtime_id": "ruby-3.3", "icon": "gem", "popularity": 68, "is_public": True,
        "description": "Rails 7.1 API + Hotwire front end served by Puma.",
        "libraries": [{"name": "rails", "version": "7.1.3"},
                      {"name": "puma", "version": "6.4.2"},
                      {"name": "pg", "version": "1.5.7"}],
        "env_vars": [{"key": "RAILS_ENV", "value": "production", "secret": False},
                     {"key": "SECRET_KEY_BASE", "value": "", "secret": True},
                     {"key": "DATABASE_URL", "value": "", "secret": True}],
        "build_command": "bundle install && bundle exec rake assets:precompile",
        "start_command": "bundle exec puma -p $PORT",
    },
    {
        "id": "tpl-bun-hono", "name": "Bun + Hono Edge API", "language": "bun",
        "framework": "hono", "base_runtime_id": "bun-1.1", "icon": "zap",
        "popularity": 71, "is_public": True,
        "description": "Ultra-fast TypeScript API on Bun with Hono routing.",
        "libraries": [{"name": "hono", "version": "4.5.3"},
                      {"name": "zod", "version": "3.23.8"}],
        "env_vars": [{"key": "PORT", "value": "8080", "secret": False},
                     {"key": "API_TOKEN", "value": "", "secret": True}],
        "build_command": "bun install", "start_command": "bun run src/index.ts",
    },
    {
        "id": "tpl-deno-fresh", "name": "Deno Fresh", "language": "deno", "framework": "fresh",
        "base_runtime_id": "deno-2.0", "icon": "leaf", "popularity": 58, "is_public": True,
        "description": "Islands-architecture site on Fresh with zero client JS by default.",
        "libraries": [{"name": "fresh", "version": "1.7.0"},
                      {"name": "preact", "version": "10.23.1"}],
        "env_vars": [{"key": "PORT", "value": "8080", "secret": False},
                     {"key": "DENO_DEPLOY_TOKEN", "value": "", "secret": True}],
        "build_command": "deno task build", "start_command": "deno run -A main.ts",
    },
    {
        "id": "tpl-static-site", "name": "Static Site (CDN)", "language": "node",
        "framework": "static", "base_runtime_id": "node-20", "icon": "globe",
        "popularity": 84, "is_public": True,
        "description": "Any static generator output pushed straight to the global CDN.",
        "libraries": [{"name": "vite", "version": "5.4.0"}],
        "env_vars": [{"key": "NODE_ENV", "value": "production", "secret": False},
                     {"key": "BASE_URL", "value": "https://example.com", "secret": False}],
        "build_command": "npm ci && npm run build", "start_command": "npx serve dist",
    },
    {
        "id": "tpl-worker-queue", "name": "Background Worker", "language": "go",
        "framework": "worker", "base_runtime_id": "go-1.22", "icon": "cpu",
        "popularity": 76, "is_public": True,
        "description": "Redis-backed job worker with graceful shutdown and metrics.",
        "libraries": [{"name": "github.com/hibiken/asynq", "version": "0.25.0"},
                      {"name": "github.com/redis/go-redis/v9", "version": "9.6.1"},
                      {"name": "go.uber.org/zap", "version": "1.27.0"}],
        "env_vars": [{"key": "REDIS_URL", "value": "", "secret": True},
                     {"key": "QUEUE_NAME", "value": "default", "secret": False},
                     {"key": "WORKER_CONCURRENCY", "value": "8", "secret": False}],
        "build_command": "go build -o bin/worker ./cmd/worker",
        "start_command": "./bin/worker",
    },
    {
        "id": "tpl-celery-worker", "name": "Python Celery Worker", "language": "python",
        "framework": "celery", "base_runtime_id": "python-3.11", "icon": "list-checks",
        "popularity": 63, "is_public": True,
        "description": "Celery worker for scheduled and fan-out background jobs.",
        "libraries": [{"name": "celery", "version": "5.4.0"},
                      {"name": "redis", "version": "5.0.8"},
                      {"name": "sqlalchemy", "version": "2.0.32"}],
        "env_vars": [{"key": "CELERY_BROKER_URL", "value": "", "secret": True},
                     {"key": "WORKER_CONCURRENCY", "value": "4", "secret": False}],
        "build_command": "pip install -r requirements.txt",
        "start_command": "celery -A app.worker worker --loglevel=info",
    },
    {
        "id": "tpl-spring-boot", "name": "Java + Spring Boot", "language": "java",
        "framework": "spring-boot", "base_runtime_id": "java-21", "icon": "coffee",
        "popularity": 55, "is_public": True,
        "description": "Spring Boot 3 service on the Temurin 21 JRE with actuator health.",
        "libraries": [{"name": "spring-boot", "version": "3.3.2"},
                      {"name": "hibernate-core", "version": "6.5.2"}],
        "env_vars": [{"key": "SPRING_PROFILES_ACTIVE", "value": "prod", "secret": False},
                     {"key": "DATABASE_URL", "value": "", "secret": True}],
        "build_command": "./gradlew bootJar",
        "start_command": "java -jar build/libs/app.jar",
    },
]

# One realistic environment per demo project, each with a 3-week version history.
DEMO_ENVIRONMENTS = [
    {
        "id": "env-aurora-api",
        "project_id": core.DEMO_PROJECTS[0],
        "name": "aurora-api · production",
        "base_runtime_id": "python-3.12",
        "template_id": "tpl-fastapi",
        "service_type": "container",
        "build_command": "pip install -r requirements.txt",
        "start_command": "uvicorn app.main:app --host 0.0.0.0 --port $PORT",
        "libraries": [{"name": "fastapi", "version": "0.110.0"},
                      {"name": "uvicorn", "version": "0.29.0"},
                      {"name": "pydantic", "version": "2.6.4"},
                      {"name": "sqlalchemy", "version": "2.0.29"},
                      {"name": "asyncpg", "version": "0.29.0"}],
        "env_vars": [{"key": "DATABASE_URL",
                      "value": "postgres://aurora:***@db.internal:5432/aurora", "secret": True},
                     {"key": "JWT_SECRET", "value": "s3cr3t-rotated-weekly", "secret": True},
                     {"key": "LOG_LEVEL", "value": "info", "secret": False},
                     {"key": "PORT", "value": "8080", "secret": False}],
        "versions": [
            {"days_ago": 21, "summary": "Initial FastAPI environment imported from the repo"},
            {"days_ago": 14,
             "summary": "Added Redis caching and an async HTTP client for the mobile API",
             "libs": {"add": [{"name": "redis", "version": "5.0.4"},
                              {"name": "httpx", "version": "0.27.0"}]},
             "vars": {"add": [{"key": "REDIS_URL", "value": "redis://cache.internal:6379/0",
                               "secret": True}]}},
            {"days_ago": 9,
             "summary": "Upgraded FastAPI to 0.115 and wired Sentry error reporting",
             "libs": {"bump": {"fastapi": "0.115.0", "uvicorn": "0.30.6",
                               "pydantic": "2.8.2"},
                      "add": [{"name": "sentry-sdk", "version": "2.13.0"}]},
             "vars": {"add": [{"key": "SENTRY_DSN",
                               "value": "https://ingest.sentry.io/aurora", "secret": True}]}},
            {"days_ago": 3,
             "summary": "Added Alembic migrations to the release build and bumped SQLAlchemy",
             "libs": {"bump": {"sqlalchemy": "2.0.32"},
                      "add": [{"name": "alembic", "version": "1.13.2"}]},
             "vars": {"add": [{"key": "ENVIRONMENT", "value": "production", "secret": False}]}},
        ],
    },
    {
        "id": "env-inkwell-web",
        "project_id": core.DEMO_PROJECTS[1],
        "name": "inkwell-web · production",
        "base_runtime_id": "node-20",
        "template_id": "tpl-nextjs",
        "service_type": "web",
        "build_command": "npm ci && npm run build",
        "start_command": "npm run start -- --port $PORT",
        "libraries": [{"name": "next", "version": "14.1.0"},
                      {"name": "react", "version": "18.2.0"},
                      {"name": "react-dom", "version": "18.2.0"},
                      {"name": "typescript", "version": "5.4.2"}],
        "env_vars": [{"key": "NODE_ENV", "value": "production", "secret": False},
                     {"key": "NEXT_PUBLIC_API_URL", "value": "https://api.inkwell.dev",
                      "secret": False},
                     {"key": "PORT", "value": "3000", "secret": False}],
        "versions": [
            {"days_ago": 20, "summary": "Initial Next.js environment for the marketing site"},
            {"days_ago": 13, "summary": "Adopted Tailwind for the marketing pages",
             "libs": {"add": [{"name": "tailwindcss", "version": "3.4.3"},
                              {"name": "autoprefixer", "version": "10.4.19"}]}},
            {"days_ago": 6,
             "summary": "Upgraded Next.js to 14.2.5 and added typed CMS content fetching",
             "libs": {"bump": {"next": "14.2.5", "react": "18.3.1", "react-dom": "18.3.1"},
                      "add": [{"name": "zod", "version": "3.23.8"}]},
             "vars": {"add": [{"key": "CMS_API_TOKEN", "value": "cms_live_9f21",
                               "secret": True}]}},
            {"days_ago": 2, "summary": "Enabled on-demand ISR revalidation behind a signed secret",
             "libs": {"add": [{"name": "@sentry/nextjs", "version": "8.26.0"}]},
             "vars": {"add": [{"key": "REVALIDATE_SECRET", "value": "rv_4c81aa",
                               "secret": True}]}},
        ],
    },
    {
        "id": "env-relay-worker",
        "project_id": core.DEMO_PROJECTS[2],
        "name": "relay-worker · production",
        "base_runtime_id": "go-1.22",
        "template_id": "tpl-worker-queue",
        "service_type": "worker",
        "build_command": "go build -o bin/worker ./cmd/worker",
        "start_command": "./bin/worker",
        "libraries": [{"name": "github.com/hibiken/asynq", "version": "0.24.1"},
                      {"name": "github.com/redis/go-redis/v9", "version": "9.5.1"},
                      {"name": "go.uber.org/zap", "version": "1.27.0"}],
        "env_vars": [{"key": "REDIS_URL", "value": "redis://queue.internal:6379/2",
                      "secret": True},
                     {"key": "QUEUE_NAME", "value": "relay-notifications", "secret": False},
                     {"key": "WORKER_CONCURRENCY", "value": "8", "secret": False},
                     {"key": "LOG_LEVEL", "value": "info", "secret": False}],
        "versions": [
            {"days_ago": 19, "summary": "Initial Go worker environment for Relay notifications"},
            {"days_ago": 12, "summary": "Moved worker tuning into a Viper config file",
             "libs": {"add": [{"name": "github.com/spf13/viper", "version": "1.18.2"}]}},
            {"days_ago": 5,
             "summary": "Upgraded asynq and added Slack alerting for dead-letter jobs",
             "libs": {"bump": {"github.com/hibiken/asynq": "0.25.0",
                               "github.com/redis/go-redis/v9": "9.6.1"}},
             "vars": {"add": [{"key": "SLACK_WEBHOOK_URL",
                               "value": "https://hooks.slack.com/services/T000/B000/xxx",
                               "secret": True}]}},
            {"days_ago": 1, "summary": "Exposed Prometheus metrics on :9100 for the dashboard",
             "libs": {"add": [{"name": "github.com/prometheus/client_golang",
                               "version": "1.20.2"}]},
             "vars": {"add": [{"key": "METRICS_PORT", "value": "9100", "secret": False}]}},
        ],
    },
]


def _apply_library_delta(libraries: list[dict], delta: dict) -> list[dict]:
    rows = [dict(lib) for lib in libraries]
    for name in (delta or {}).get("remove", []):
        rows = [lib for lib in rows if lib["name"].lower() != name.lower()]
    for name, version in ((delta or {}).get("bump") or {}).items():
        for lib in rows:
            if lib["name"].lower() == name.lower():
                lib["version"] = version
    for lib in (delta or {}).get("add", []):
        if not any(r["name"].lower() == lib["name"].lower() for r in rows):
            rows.append(dict(lib))
    return rows


def _apply_var_delta(env_vars: list[dict], delta: dict) -> list[dict]:
    rows = [dict(var) for var in env_vars]
    for key in (delta or {}).get("remove", []):
        rows = [var for var in rows if var["key"].upper() != key.upper()]
    for key, value in ((delta or {}).get("set") or {}).items():
        for var in rows:
            if var["key"].upper() == key.upper():
                var["value"] = value
    for var in (delta or {}).get("add", []):
        if not any(r["key"].upper() == var["key"].upper() for r in rows):
            rows.append(dict(var))
    return rows


def _seed_environment(blueprint: dict, demo: dict | None) -> None:
    project = db.find_one("projects", {"id": blueprint["project_id"]})
    if not project or db.find_one("environments", {"id": blueprint["id"]}):
        return
    runtime = _runtime(blueprint["base_runtime_id"]) or {}
    branch = project.get("branch") or "main"
    specs = blueprint["versions"]
    created_at = core.now() - specs[0]["days_ago"] * 86400

    env = db.insert("environments", {
        "id": blueprint["id"],
        "project_id": blueprint["project_id"],
        "name": blueprint["name"],
        "base_runtime_id": blueprint["base_runtime_id"],
        "runtime_label": runtime.get("label", blueprint["base_runtime_id"]),
        "template_id": blueprint["template_id"],
        "service_type": blueprint["service_type"],
        "libraries": blueprint["libraries"],
        "env_vars": blueprint["env_vars"],
        "build_command": blueprint["build_command"],
        "start_command": blueprint["start_command"],
        "dockerfile": _dockerfile_for(
            runtime.get("image", "cloudlaunch/base:latest"),
            _INSTALL_TEMPLATES.get(runtime.get("language", ""), "RUN true").format(
                specs=" ".join(_library_spec(runtime.get("language", ""), lib)
                               for lib in blueprint["libraries"]))
            if "{specs}" in _INSTALL_TEMPLATES.get(runtime.get("language", ""), "RUN true")
            else "RUN true",
            blueprint["start_command"]),
        "status": "active",
        "current_version_id": "",
        "config_status": "in_sync",
        "last_synced_at": core.now() - specs[-1]["days_ago"] * 86400,
        "git_branch": branch,
        "git_commit_hash": "",
        "created_at": created_at,
        "updated_at": created_at,
        "created_by": (demo or {}).get("id", ""),
        "created_by_email": (demo or {}).get("email", ""),
    })

    state = {**env}
    versions: list[dict] = []
    for index, spec in enumerate(specs):
        state["libraries"] = _apply_library_delta(state["libraries"], spec.get("libs") or {})
        state["env_vars"] = _apply_var_delta(state["env_vars"], spec.get("vars") or {})
        ts = core.now() - spec["days_ago"] * 86400
        commit = _fake_sha(blueprint["id"], index, spec["summary"])[:40]
        state["git_branch"] = branch
        state["git_commit_hash"] = commit
        db.update("environments", {"id": env["id"]},
                  {"libraries": state["libraries"], "env_vars": state["env_vars"],
                   "git_branch": branch, "git_commit_hash": commit, "updated_at": ts})
        version = record_version(state, change_summary=spec["summary"], user=demo,
                                 created_at=ts)
        versions.append(version)
        db.insert("environment_git_links", {
            "environment_id": env["id"],
            "version_id": version["id"],
            "project_id": blueprint["project_id"],
            "git_branch": branch,
            "git_commit_hash": commit,
            "short_commit": commit[:7],
            "linked_by": (demo or {}).get("id", ""),
            "linked_by_email": (demo or {}).get("email", ""),
            "linked_at": ts,
        })

    env = db.find_one("environments", {"id": env["id"]}) or env
    for row in _generate_config_files(env, project):
        _store_config_file(env, row["path"], row["content"], f"git:{branch}")

    latest = versions[-1]
    for spec, status in ((specs[-2], "success"), (specs[-1], "success")):
        ts = core.now() - spec["days_ago"] * 86400 + 600
        db.insert("env_sync_events", {
            "environment_id": env["id"],
            "project_id": blueprint["project_id"],
            "status": status,
            "detail": f"Synced {len(env.get('libraries') or [])} librar(ies) and "
                      f"{len(env.get('env_vars') or [])} variable(s) to the "
                      f"{runtime.get('label', '')} build pipeline",
            "changed_keys": [v["key"] for v in (spec.get("vars") or {}).get("add", [])],
            "keys": [v["key"] for v in env.get("env_vars") or []],
            "errors": [],
            "user_id": (demo or {}).get("id", ""),
            "timestamp": ts,
            "created_at": core.iso(ts),
        })

    db.insert("environment_provisions", {
        "project_id": blueprint["project_id"],
        "environment_id": env["id"],
        "environment_name": env.get("name", ""),
        "version_id": latest["id"],
        "version_label": latest.get("label", ""),
        "deployment_id": "",
        "git_branch": branch,
        "git_commit_hash": latest.get("git_commit_hash", ""),
        "resolved_via": "git_commit",
        "status": "succeeded",
        "libraries_installed": len(env.get("libraries") or []),
        "duration_seconds": round(4.0 + len(env.get("libraries") or []) * 1.4
                                  + int(runtime.get("size_mb", 100)) / 40, 1),
        "base_runtime_id": env.get("base_runtime_id", ""),
        "runtime_label": runtime.get("label", ""),
        "detail": f"Installed {len(env.get('libraries') or [])} librar(ies) on "
                  f"{runtime.get('label', 'the base image')}",
        "provisioned_at": core.now() - specs[-1]["days_ago"] * 86400 + 900,
        "created_at": core.iso(core.now() - specs[-1]["days_ago"] * 86400 + 900),
        "provisioned_by": (demo or {}).get("id", ""),
    })


RUNTIME_VERSION_CHANGELOGS = (
    "Initial published build of {label}: base image, package manager and the default "
    "library set, verified against the CloudLaunch build agent.",
    "Security refresh for {label} — OS packages patched, CVEs from the previous build "
    "closed and the package manager bumped to the current stable release.",
    "Performance build of {label}: smaller layers, a warm dependency cache and faster "
    "cold starts. Recommended for new environments.",
)


def _seed_runtime_versions() -> None:
    """Three released versions per runtime base, oldest first, newest flagged is_latest."""
    now = core.now()
    for base in db.find("runtime_bases", limit=200):
        total = len(RUNTIME_VERSION_CHANGELOGS)
        for index, template in enumerate(RUNTIME_VERSION_CHANGELOGS):
            number = index + 1
            extra = [{"name": "certifi", "version": "2026.7.22"}] if number >= 2 else []
            db.insert("runtime_versions", {
                "id": f"rtv-{base['id']}-{number}",
                "base_runtime_id": base["id"],
                "version_number": number,
                "libraries": (base.get("default_libraries") or []) + extra,
                "changelog": template.format(label=base.get("label", base["id"])),
                "released_at": now - (total - number) * 45 * 86400,
                "is_latest": number == total,
                "created_at": core.now(),
            })


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    if db.count("runtime_bases") == 0:
        for row in RUNTIME_BASES:
            db.insert("runtime_bases", {**row, "created_at": core.now()})

    if db.count("runtime_versions") == 0:
        _seed_runtime_versions()

    if db.count("environment_templates") == 0:
        for row in ENVIRONMENT_TEMPLATES:
            runtime = _runtime(row["base_runtime_id"]) or {}
            language = runtime.get("language", "")
            install = _INSTALL_TEMPLATES.get(language, "RUN true")
            specs = " ".join(_library_spec(language, lib) for lib in row["libraries"])
            db.insert("environment_templates", {
                **row,
                "dockerfile": _dockerfile_for(
                    runtime.get("image", "cloudlaunch/base:latest"),
                    install.format(specs=specs) if "{specs}" in install else install,
                    row["start_command"]),
                "runtime_label": runtime.get("label", row["base_runtime_id"]),
                "created_at": core.now(),
            })

    if db.count("environments") == 0:
        demo = core.demo_user()
        for blueprint in DEMO_ENVIRONMENTS:
            _seed_environment(blueprint, demo)
