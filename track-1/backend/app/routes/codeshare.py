"""Secure code sharing, validation/scanning and unified code-to-cloud Git operations.

Two product promises live here:

1. **Secure Code Share & Validation** — paste or upload a snippet, get a REAL static
   analysis (stdlib only: `ast` for Python, a hand-written brace/string scanner for
   JS/TS, `json` for JSON, a tolerant line parser for YAML/Dockerfile/requirements)
   plus cross-language secret detection and a built-in dependency advisory table.
   Shares carry their own role matrix on top of the project roles.
2. **Unified Code-to-Cloud Git operations** — a deterministic, offline Git adapter
   (branches, working tree, stage/commit/push/pull/checkout) so a validated share can
   be synced straight into a branch and trigger the deploy pipeline. The remote-facing
   half of it lives in `app.services.git_sync` behind a mockable provider registry.

Collections owned here
    validation_runs         {id, share_id, user_id, project_id, language, valid,
                             issue_counts, score, created_at}
    code_shares             {id, project_id, owner_id, title, description, language,
                             filename, code, visibility, status, validation,
                             validation_report, security_score, expires_at, link_token,
                             view_count, created_at, updated_at, synced_to_git, git_branch}
    share_permissions       {id, share_id, user_id, email, role, can_view, can_edit,
                             can_share, can_delete, granted_by, created_at}
    code_share_access_logs  {id, share_id, project_id, user_id, actor_email, action,
                             detail, ip_address, timestamp}
    git_credentials         {id, user_id, project_id, provider, username, token_hash,
                             scopes, connected_at, last_used_at}
    git_branches            {id, project_id, name, is_default, last_commit,
                             last_commit_message, author, ahead, behind, updated_at}
    git_working_tree        {id, project_id, branch, staged, unstaged, untracked,
                             ahead, behind, conflicts, updated_at}
    git_commits             {id, project_id, sha, message, author, branch, files,
                             pushed, timestamp}

Nothing in this module touches the network, spawns a process or shells out: the
analysers are pure functions and the Git adapter is a document-store simulation.
Personal access tokens are only ever persisted as a sha256 hash.
"""

from __future__ import annotations

import ast
import hashlib
import json
import random
import re
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import core, db
from app.auth import _hash_password, require_user
from app.services import git_sync

router = APIRouter(tags=["codeshare"])

# ---------------------------------------------------------------- tunables

MAX_CODE_CHARS = 200_000
SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_WEIGHTS = {"critical": 40, "high": 20, "medium": 10, "low": 4, "info": 0}
CATEGORIES = ("syntax", "security", "dependency", "style")

SHARE_ROLES = ("viewer", "editor", "admin")
VISIBILITIES = ("private", "team", "link")
SHARE_STATUSES = ("draft", "validated", "blocked", "shared")
ACCESS_ACTIONS = ("view", "create", "edit", "validate", "permission_change", "share",
                  "sync", "delete", "download")
LINK_TTL_DAYS = 30
CONFLICT_BRANCH = git_sync.CONFLICT_BRANCH  # the branch that always conflicts, by design


# ================================================================ language handling

LANGUAGE_ALIASES = {
    "py": "python", "python3": "python", "python": "python",
    "js": "javascript", "jsx": "javascript", "node": "javascript",
    "javascript": "javascript", "mjs": "javascript", "cjs": "javascript",
    "ts": "typescript", "tsx": "typescript", "typescript": "typescript",
    "yml": "yaml", "yaml": "yaml", "docker-compose": "yaml", "compose": "yaml",
    "json": "json",
    "dockerfile": "dockerfile", "docker": "dockerfile", "containerfile": "dockerfile",
    "requirements": "requirements", "pip": "requirements",
    "sh": "shell", "bash": "shell", "shell": "shell", "zsh": "shell",
    "tf": "terraform", "hcl": "terraform", "terraform": "terraform",
    "txt": "text", "text": "text", "md": "markdown", "markdown": "markdown",
}

EXTENSION_LANGUAGES = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".json": "json",
    ".yml": "yaml", ".yaml": "yaml", ".sh": "shell", ".bash": "shell",
    ".tf": "terraform", ".md": "markdown", ".txt": "text",
}


def normalise_language(language: str = "", filename: str = "") -> str:
    """Resolve a caller-supplied language (or a filename) to a canonical analyser key."""
    key = (language or "").strip().lower().lstrip(".")
    if key in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[key]
    name = (filename or "").strip().lower()
    if name.endswith(("requirements.txt", "requirements.in", "constraints.txt")):
        return "requirements"
    if name.split("/")[-1].startswith("dockerfile") or name.endswith(".dockerfile"):
        return "dockerfile"
    for ext, lang in EXTENSION_LANGUAGES.items():
        if name.endswith(ext):
            return lang
    return key or "text"


# ================================================================ rule tables
# (rule, compiled pattern, severity, category, message, remediation)

def _rule(rule: str, pattern: str, severity: str, message: str, remediation: str,
          category: str = "security", flags: int = 0) -> tuple:
    return (rule, re.compile(pattern, flags), severity, category, message, remediation)


SECRET_RULES = [
    _rule("SEC-AWS-KEY", r"\bAKIA[0-9A-Z]{12,20}\b", "critical",
          "AWS access key id hardcoded in source",
          "Rotate the key immediately and load it from an environment variable or "
          "the CloudLaunch secret store."),
    _rule("SEC-PRIVATE-KEY", r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----", "critical",
          "Private key block embedded in the file",
          "Never commit private keys — move it to a secret manager and re-issue the pair."),
    _rule("SEC-GITHUB-TOKEN", r"\bgh[pousr]_[A-Za-z0-9]{16,}\b", "critical",
          "GitHub personal access token hardcoded in source",
          "Revoke the token on GitHub and inject it as a masked CI secret."),
    _rule("SEC-SLACK-TOKEN", r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", "critical",
          "Slack API token hardcoded in source",
          "Revoke the token in the Slack app settings and read it from the environment."),
    _rule("SEC-BEARER-TOKEN", r"(?i)\bbearer\s+[A-Za-z0-9_\-\.=]{20,}", "high",
          "Bearer token hardcoded in a request header",
          "Read the token from configuration at runtime instead of embedding it."),
    _rule("SEC-API-KEY", r"(?i)\b(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?token|"
                         r"auth[_-]?token|client[_-]?secret)\s*[:=]\s*"
                         r"[\"']([A-Za-z0-9_\-]{12,})[\"']", "high",
          "API key or client secret hardcoded in source",
          "Move the value to an environment variable and rotate the exposed credential."),
    _rule("SEC-PLAINTEXT-PASSWORD",
          r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*[\"']?([^\s\"'#,}]{4,})", "high",
          "Plaintext password committed in the file",
          "Replace the literal with a secret reference (e.g. ${DB_PASSWORD}) and rotate it."),
    _rule("SEC-URL-CREDENTIALS",
          r"(?i)\b(?:postgres|postgresql|mysql|mongodb|redis|amqp|https?)://"
          r"[^\s:@/]+:[^\s:@/]+@", "high",
          "Connection URL embeds a plaintext username and password",
          "Use a credential-free URL and supply the password from the secret store."),
]

# Values that look like a secret but are obviously a placeholder / indirection.
_PLACEHOLDER_HINTS = ("${", "{{", "$(", "os.environ", "process.env", "env.", "<your",
                      "xxxx", "****", "redacted", "changeme_", "example", "placeholder",
                      "secret_name", "null", "none", "false", "true")

PYTHON_RULES = [
    _rule("PY-EVAL", r"\beval\s*\(", "critical",
          "eval() executes arbitrary code from its argument",
          "Parse the value explicitly (json.loads / ast.literal_eval) instead of eval()."),
    _rule("PY-EXEC", r"\bexec\s*\(", "critical",
          "exec() executes arbitrary code from its argument",
          "Replace exec() with an explicit dispatch table or import."),
    _rule("PY-SHELL-TRUE", r"shell\s*=\s*True", "high",
          "subprocess invoked with shell=True — command injection risk",
          "Pass an argument list and drop shell=True so the shell never parses input."),
    _rule("PY-PICKLE-LOADS", r"\bpickle\s*\.\s*loads?\s*\(", "high",
          "pickle.loads() deserialises arbitrary objects and can execute code",
          "Use json for untrusted payloads, or sign the pickle before loading it."),
    _rule("PY-VERIFY-FALSE", r"verify\s*=\s*False", "high",
          "TLS certificate verification is disabled",
          "Remove verify=False and install the CA bundle the endpoint needs."),
    _rule("PY-OS-SYSTEM", r"\bos\s*\.\s*system\s*\(", "high",
          "os.system() passes the whole string to a shell",
          "Use subprocess.run([...]) with an argument list."),
    _rule("PY-YAML-LOAD", r"\byaml\s*\.\s*load\s*\(", "medium",
          "yaml.load() without a safe loader can instantiate arbitrary objects",
          "Use yaml.safe_load() instead."),
    _rule("PY-DEBUG-TRUE", r"(?i)\bdebug\s*=\s*True", "medium",
          "Debug mode enabled — leaks tracebacks and an interactive console",
          "Drive debug from an environment variable and keep it off in production."),
    _rule("PY-BARE-EXCEPT", r"^\s*except\s*:", "low",
          "Bare except: swallows KeyboardInterrupt and hides real failures",
          "Catch the specific exception type, or use `except Exception:` at minimum.",
          "style"),
]

JS_RULES = [
    _rule("JS-EVAL", r"\beval\s*\(", "critical",
          "eval() executes attacker-controlled strings",
          "Parse the payload with JSON.parse() or a dedicated parser."),
    _rule("JS-NEW-FUNCTION", r"\bnew\s+Function\s*\(", "high",
          "new Function() compiles code from a string, same risk as eval()",
          "Build a lookup table of allowed behaviours instead."),
    _rule("JS-INNER-HTML", r"\.innerHTML\s*=", "high",
          "Assigning innerHTML injects unescaped markup (XSS)",
          "Use textContent, or sanitise the HTML before assigning it."),
    _rule("JS-CHILD-PROCESS", r"child_process.{0,60}?\bexec\s*\(", "high",
          "child_process.exec() runs its argument through a shell",
          "Use execFile()/spawn() with an argument array."),
    _rule("JS-DOCUMENT-WRITE", r"\bdocument\s*\.\s*write\s*\(", "medium",
          "document.write() re-opens the document and enables markup injection",
          "Create nodes with the DOM API and append them."),
    _rule("JS-INSECURE-TLS", r"rejectUnauthorized\s*:\s*false", "high",
          "TLS certificate validation disabled (rejectUnauthorized: false)",
          "Remove the flag and trust the proper CA chain."),
    _rule("JS-VAR", r"^\s*var\s+\w", "info",
          "`var` is function-scoped — prefer const/let",
          "Replace with const (or let when reassigned).", "style"),
]

CONFIG_RULES = [
    _rule("CFG-PRIVILEGED", r"(?i)privileged\s*:\s*(?:true|yes)", "high",
          "Container requested privileged mode — full host access",
          "Drop `privileged: true` and add only the capabilities the workload needs."),
    _rule("CFG-LATEST-TAG", r"(?i)image\s*:\s*[\"']?[\w\.\-\/]+:latest\b", "medium",
          "Image pinned to :latest — deploys are not reproducible",
          "Pin an explicit version or digest (e.g. postgres:16.3)."),
    _rule("CFG-OPEN-CIDR", r"0\.0\.0\.0/0", "high",
          "Security rule opens the resource to the entire internet (0.0.0.0/0)",
          "Restrict the CIDR to your VPC, office range or load-balancer subnet."),
    _rule("CFG-HOST-NETWORK", r"(?i)network_mode\s*:\s*[\"']?host", "medium",
          "Host networking removes container network isolation",
          "Use the default bridge network and publish only the ports you need."),
    _rule("CFG-ROOT-USER", r"(?i)^\s*user\s*:\s*[\"']?root\b", "medium",
          "Service configured to run as root",
          "Run as a dedicated unprivileged uid."),
]

DOCKERFILE_RULES = [
    _rule("DOCKER-ADD-URL", r"(?i)^\s*ADD\s+(?:https?|ftp)://", "medium",
          "ADD downloads over the network without checksum verification",
          "Use `RUN curl -fsSL <url> -o file && echo '<sha256>  file' | sha256sum -c`, "
          "or COPY a vendored artefact."),
    _rule("DOCKER-LATEST", r"(?i)^\s*FROM\s+\S+:latest\b", "medium",
          "Base image pinned to :latest — builds are not reproducible",
          "Pin an explicit tag or digest."),
    _rule("DOCKER-APT-RECOMMENDS", r"(?i)apt-get\s+(?:-\S+\s+)*install\b", "low",
          "apt-get install without --no-install-recommends bloats the image",
          "Add --no-install-recommends and clean /var/lib/apt/lists afterwards.",
          "style"),
    _rule("DOCKER-ENV-SECRET",
          r"(?i)^\s*ENV\s+\w*(?:PASSWORD|SECRET|TOKEN|APIKEY|API_KEY)\w*\s*[= ]\s*\S+",
          "high", "Secret baked into an ENV layer — readable in the image history",
          "Pass the value at runtime, or use a BuildKit --mount=type=secret."),
    _rule("DOCKER-CURL-PIPE", r"(?i)curl[^|]*\|\s*(?:sudo\s+)?(?:ba)?sh", "medium",
          "Piping a downloaded script straight into a shell",
          "Download, verify the checksum, then execute."),
]


# ================================================================ dependency advisories

DEPENDENCY_ADVISORIES = {
    "lodash": {"fixed": "4.17.21", "severity": "high",
               "advisory": "lodash < 4.17.21 is vulnerable to prototype pollution "
                           "(CVE-2021-23337) — upgrade to 4.17.21."},
    "minimist": {"fixed": "1.2.6", "severity": "high",
                 "advisory": "minimist < 1.2.6 is vulnerable to prototype pollution "
                             "(CVE-2021-44906) — upgrade to 1.2.6."},
    "django": {"fixed": "3.2.15", "severity": "high",
               "advisory": "Django < 3.2.15 is affected by SQL injection via "
                           "Trunc/Extract (CVE-2022-34265) — upgrade to 3.2.15."},
    "requests": {"fixed": "2.31.0", "severity": "high",
                 "advisory": "requests < 2.31.0 leaks the Authorization header on "
                             "cross-host redirects (CVE-2023-32681) — upgrade to 2.31.0."},
    "log4j": {"fixed": None, "severity": "critical",
              "advisory": "log4j (Log4Shell, CVE-2021-44228) allows remote code execution "
                          "through JNDI lookups — migrate to log4j-core >= 2.17.1."},
    "log4j-core": {"fixed": "2.17.1", "severity": "critical",
                   "advisory": "log4j-core < 2.17.1 is vulnerable to Log4Shell "
                               "(CVE-2021-44228 / CVE-2021-45105)."},
    "pyyaml": {"fixed": "5.4", "severity": "high",
               "advisory": "PyYAML < 5.4 allows arbitrary code execution through "
                           "full_load (CVE-2020-14343) — upgrade to 5.4."},
    "urllib3": {"fixed": "1.26.18", "severity": "medium",
                "advisory": "urllib3 < 1.26.18 forwards the Cookie header on cross-origin "
                            "redirects (CVE-2023-45803)."},
    "flask": {"fixed": "2.2.5", "severity": "medium",
              "advisory": "Flask < 2.2.5 can cache a session cookie in a proxy "
                          "(CVE-2023-30861) — upgrade to 2.2.5."},
    "axios": {"fixed": "1.6.0", "severity": "high",
              "advisory": "axios < 1.6.0 leaks the XSRF-TOKEN to third-party hosts "
                          "(CVE-2023-45857) — upgrade to 1.6.0."},
    "express": {"fixed": "4.19.2", "severity": "medium",
                "advisory": "express < 4.19.2 is affected by an open redirect in "
                            "res.location (CVE-2024-29041)."},
    "jsonwebtoken": {"fixed": "9.0.0", "severity": "high",
                     "advisory": "jsonwebtoken < 9.0.0 accepts insecure key types "
                                 "(CVE-2022-23529) — upgrade to 9.0.0."},
}

DEPENDENCY_OUTDATED = {
    "moment": "moment is in maintenance mode — migrate to date-fns, luxon or Temporal.",
    "request": "the `request` package is deprecated — use undici, axios or fetch.",
    "node-sass": "node-sass is deprecated — switch to `sass` (dart-sass).",
    "nose": "nose is unmaintained on Python 3.10+ — migrate to pytest.",
}


def _version_tuple(version: str) -> tuple | None:
    """`"1.26.5"` -> (1, 26, 5). None when no numeric prefix can be read."""
    cleaned = (version or "").strip().lstrip("^~=<>! v")
    parts: list[int] = []
    for chunk in cleaned.split(".")[:4]:
        match = re.match(r"^(\d+)", chunk)
        if not match:
            break
        parts.append(int(match.group(1)))
    return tuple(parts) if parts else None


def dependency_status(name: str, version: str) -> tuple[str, str]:
    """(status, advisory) for one dependency against the built-in advisory table."""
    key = (name or "").strip().lower()
    entry = DEPENDENCY_ADVISORIES.get(key)
    if entry:
        fixed = entry["fixed"]
        if fixed is None:
            return "vulnerable", entry["advisory"]
        current, target = _version_tuple(version), _version_tuple(fixed)
        if current is None:
            return "unknown", (f"{name} is unpinned — {entry['advisory']} Pin at least "
                               f"{fixed}.")
        if current < target:
            return "vulnerable", entry["advisory"]
        return "ok", f"{name} {version} is at or above the patched {fixed} release."
    if key in DEPENDENCY_OUTDATED:
        return "outdated", DEPENDENCY_OUTDATED[key]
    if not (version or "").strip():
        return "unknown", f"{name} is unpinned — add an explicit version for reproducible builds."
    return "ok", ""


_REQUIREMENT_RE = re.compile(
    r"^\s*([A-Za-z0-9_.\-]+)\s*(?:\[[^\]]*\])?\s*(?:(?:==|>=|<=|~=|!=|>|<)\s*"
    r"([0-9][A-Za-z0-9_.\-\*]*))?")


def _deps_from_requirements(code: str) -> list[dict]:
    deps: list[dict] = []
    for index, raw in enumerate(code.splitlines(), start=1):
        line = raw.split("#")[0].strip()
        if not line or line.startswith(("-", "--", "git+", "http://", "https://", ".")):
            continue
        match = _REQUIREMENT_RE.match(line)
        if not match:
            continue
        name, version = match.group(1), (match.group(2) or "")
        status, advisory = dependency_status(name, version)
        deps.append({"name": name, "version": version or "*", "status": status,
                     "advisory": advisory, "line": index, "manifest": "requirements.txt"})
    return deps


def _deps_from_package_json(code: str) -> list[dict]:
    try:
        parsed = json.loads(code)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, dict):
        return []
    lines = code.splitlines()
    deps: list[dict] = []
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        block = parsed.get(section)
        if not isinstance(block, dict):
            continue
        for name, version in block.items():
            if not isinstance(version, str):
                version = ""
            status, advisory = dependency_status(name, version)
            line = next((i for i, text in enumerate(lines, start=1)
                         if f'"{name}"' in text), 1)
            deps.append({"name": name, "version": version or "*", "status": status,
                         "advisory": advisory, "line": line, "manifest": section})
    return deps


def collect_dependencies(code: str, language: str, filename: str = "") -> list[dict]:
    """Dependencies declared by the snippet — requirements.txt / package.json style."""
    name = (filename or "").strip().lower()
    if language == "requirements" or name.endswith(("requirements.txt", "requirements.in",
                                                    "constraints.txt")):
        return _deps_from_requirements(code)
    if name.endswith("package.json") or (language == "json" and '"dependencies"' in code):
        return _deps_from_package_json(code)
    return []


# ================================================================ syntax analysers

def _err(line: int, column: int, message: str) -> dict:
    return {"line": max(1, int(line or 1)), "column": max(0, int(column or 0)),
            "message": message}


def _syntax_python(code: str) -> list[dict]:
    try:
        ast.parse(code)
    except SyntaxError as exc:
        return [_err(exc.lineno or 1, exc.offset or 0, exc.msg or "invalid syntax")]
    except ValueError as exc:  # e.g. source containing null bytes
        return [_err(1, 0, str(exc))]
    return []


_OPENERS = {"(": ")", "[": "]", "{": "}"}
_CLOSERS = {")": "(", "]": "[", "}": "{"}


def _syntax_curly(code: str) -> list[dict]:
    """Brace/bracket balance + string and comment termination for JS/TS-like sources."""
    errors: list[dict] = []
    stack: list[tuple[str, int, int]] = []
    mode: str | None = None          # None | "//" | "/*" | a quote character
    opened_at = (1, 1)
    index, line, column, size = 0, 1, 1, len(code)

    while index < size and len(errors) < 20:
        char = code[index]
        nxt = code[index + 1] if index + 1 < size else ""
        if mode is None:
            if char == "/" and nxt == "/":
                mode, index, column = "//", index + 2, column + 2
                continue
            if char == "/" and nxt == "*":
                mode, opened_at, index, column = "/*", (line, column), index + 2, column + 2
                continue
            if char in "\"'`":
                mode, opened_at, index, column = char, (line, column), index + 1, column + 1
                continue
            if char in _OPENERS:
                stack.append((char, line, column))
            elif char in _CLOSERS:
                if not stack:
                    errors.append(_err(line, column, f"unexpected closing '{char}'"))
                elif stack[-1][0] != _CLOSERS[char]:
                    opener, oline, ocol = stack.pop()
                    errors.append(_err(line, column,
                                       f"'{char}' does not close '{opener}' opened at "
                                       f"line {oline} column {ocol}"))
                else:
                    stack.pop()
        elif mode == "//":
            if char == "\n":
                mode = None
        elif mode == "/*":
            if char == "*" and nxt == "/":
                mode, index, column = None, index + 2, column + 2
                continue
        else:  # inside a string literal
            if char == "\\":
                index, column = index + 2, column + 2
                continue
            if char == mode:
                mode = None
            elif char == "\n" and mode in "\"'":
                errors.append(_err(opened_at[0], opened_at[1], "unterminated string literal"))
                mode = None
        if char == "\n":
            line, column = line + 1, 1
        else:
            column += 1
        index += 1

    if mode == "/*":
        errors.append(_err(opened_at[0], opened_at[1], "unterminated block comment"))
    elif mode in ("\"", "'", "`"):
        errors.append(_err(opened_at[0], opened_at[1], "unterminated string literal"))
    for opener, oline, ocol in stack[:5]:
        errors.append(_err(oline, ocol,
                           f"'{opener}' is never closed (expected '{_OPENERS[opener]}')"))
    return errors[:20]


def _syntax_json(code: str) -> list[dict]:
    try:
        json.loads(code)
    except json.JSONDecodeError as exc:
        return [_err(exc.lineno, exc.colno, exc.msg)]
    except (ValueError, TypeError) as exc:
        return [_err(1, 0, str(exc))]
    return []


def _syntax_yaml(code: str) -> list[dict]:
    """Tolerant YAML-ish check: no tab indentation, every non-sequence line is a mapping."""
    errors: list[dict] = []
    block_indent: int | None = None
    for index, raw in enumerate(code.splitlines(), start=1):
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        if block_indent is not None:
            if indent > block_indent:
                continue
            block_indent = None
        stripped = raw.strip()
        if stripped.startswith("#") or stripped in ("---", "..."):
            continue
        if "\t" in raw[:indent]:
            errors.append(_err(index, raw[:indent].index("\t") + 1,
                               "tabs are not allowed for YAML indentation — use spaces"))
            continue
        if re.search(r":\s*[|>][+-]?\s*$", stripped):
            block_indent = indent
            continue
        if stripped.startswith("-"):
            continue  # sequence entries may hold bare scalars
        if ":" not in stripped:
            errors.append(_err(index, indent + 1,
                               "expected a 'key: value' mapping or a '- item' sequence entry"))
        if len(errors) >= 20:
            break
    return errors


DOCKER_INSTRUCTIONS = {"FROM", "RUN", "CMD", "LABEL", "MAINTAINER", "EXPOSE", "ENV", "ADD",
                       "COPY", "ENTRYPOINT", "VOLUME", "USER", "WORKDIR", "ARG", "ONBUILD",
                       "STOPSIGNAL", "HEALTHCHECK", "SHELL"}


def _syntax_dockerfile(code: str) -> list[dict]:
    errors: list[dict] = []
    continuation = False
    seen_from = False
    for index, raw in enumerate(code.splitlines(), start=1):
        stripped = raw.strip()
        was_continuation, continuation = continuation, stripped.endswith("\\")
        if was_continuation or not stripped or stripped.startswith("#"):
            continue
        keyword = stripped.split(maxsplit=1)[0].upper()
        if keyword not in DOCKER_INSTRUCTIONS:
            errors.append(_err(index, 1, f"unknown Dockerfile instruction '{keyword}'"))
            continue
        if keyword == "FROM":
            seen_from = True
        elif not seen_from and keyword != "ARG":
            errors.append(_err(index, 1,
                               f"'{keyword}' appears before any FROM instruction"))
            seen_from = True  # only report the first occurrence
        if len(errors) >= 20:
            break
    if code.strip() and not seen_from:
        errors.append(_err(1, 1, "Dockerfile has no FROM instruction"))
    return errors


def _syntax_requirements(code: str) -> list[dict]:
    errors: list[dict] = []
    for index, raw in enumerate(code.splitlines(), start=1):
        line = raw.split("#")[0].strip()
        if not line or line.startswith(("-", "--", "git+", "http://", "https://", ".")):
            continue
        if not re.match(r"^[A-Za-z0-9_.\-]+(\[[^\]]*\])?\s*((==|>=|<=|~=|!=|>|<)\s*"
                        r"[0-9A-Za-z_.\-\*]+\s*,?\s*)*(;.*)?$", line):
            errors.append(_err(index, 1,
                               f"'{line}' is not a valid requirement specifier"))
        if len(errors) >= 20:
            break
    return errors


SYNTAX_ANALYSERS = {
    "python": _syntax_python,
    "javascript": _syntax_curly,
    "typescript": _syntax_curly,
    "json": _syntax_json,
    "yaml": _syntax_yaml,
    "dockerfile": _syntax_dockerfile,
    "requirements": _syntax_requirements,
}


def check_syntax(code: str, language: str) -> dict:
    """{"ok": bool, "errors": [...]} — languages without an analyser always pass."""
    analyser = SYNTAX_ANALYSERS.get(language)
    errors = analyser(code) if analyser else []
    return {"ok": not errors, "errors": errors, "checker": language if analyser else "none"}


# ================================================================ issue scanning

def _issue(rule: str, severity: str, category: str, line: int, message: str,
           remediation: str) -> dict:
    return {
        "id": f"{rule.lower()}-l{line}",
        "severity": severity if severity in SEVERITIES else "info",
        "category": category if category in CATEGORIES else "security",
        "line": max(1, int(line or 1)),
        "message": message,
        "rule": rule,
        "remediation": remediation,
    }


def _looks_like_placeholder(value: str) -> bool:
    lowered = (value or "").strip().lower()
    if not lowered or lowered.startswith(("$", "%", "{", "<")):
        return True
    return any(hint in lowered for hint in _PLACEHOLDER_HINTS)


def _apply_rules(code: str, rules: list[tuple]) -> list[dict]:
    """Run a compiled line-rule table over the source, newest rules never re-order."""
    issues: list[dict] = []
    for index, raw in enumerate(code.splitlines(), start=1):
        if raw.strip().startswith(("#", "//", "*")) and "BEGIN" not in raw:
            continue  # commented-out code is not executed
        for rule, pattern, severity, category, message, remediation in rules:
            match = pattern.search(raw)
            if not match:
                continue
            if rule == "DOCKER-APT-RECOMMENDS" and "--no-install-recommends" in raw:
                continue
            if rule.startswith("SEC-") and match.groups():
                captured = next((g for g in match.groups() if g), "")
                if _looks_like_placeholder(captured):
                    continue
            if rule == "PY-YAML-LOAD" and "safe_load" in raw:
                continue
            issues.append(_issue(rule, severity, category, index, message, remediation))
    return issues


def _dockerfile_file_rules(code: str) -> list[dict]:
    """Whole-file Dockerfile checks that a single line cannot express."""
    issues: list[dict] = []
    lines = code.splitlines()
    if not code.strip():
        return issues
    if not any(re.match(r"(?i)^\s*USER\s+\S+", line) for line in lines):
        from_line = next((i for i, line in enumerate(lines, start=1)
                          if re.match(r"(?i)^\s*FROM\s", line)), 1)
        issues.append(_issue(
            "DOCKER-ROOT-USER", "high", "security", from_line,
            "No USER instruction — the container runs every process as root",
            "Create an unprivileged account (`RUN adduser --system app`) and add "
            "`USER app` before CMD."))
    if not any(re.match(r"(?i)^\s*FROM\s+\S+[:@]\S+", line) for line in lines) \
            and any(re.match(r"(?i)^\s*FROM\s", line) for line in lines):
        from_line = next(i for i, line in enumerate(lines, start=1)
                         if re.match(r"(?i)^\s*FROM\s", line))
        issues.append(_issue(
            "DOCKER-UNPINNED-BASE", "medium", "security", from_line,
            "Base image has no tag — Docker resolves it to :latest",
            "Pin an explicit tag or digest so rebuilds are reproducible."))
    return issues


def _dependency_issues(dependencies: list[dict]) -> list[dict]:
    issues: list[dict] = []
    for dep in dependencies:
        status = dep.get("status")
        line = dep.get("line", 1)
        name, version = dep.get("name", ""), dep.get("version", "")
        if status == "vulnerable":
            entry = DEPENDENCY_ADVISORIES.get(name.lower(), {})
            issues.append(_issue(
                f"DEP-VULNERABLE-{name.upper()}", entry.get("severity", "high"),
                "dependency", line,
                f"{name} {version} has a known vulnerability",
                dep.get("advisory", "Upgrade to a patched release.")))
        elif status == "outdated":
            issues.append(_issue(
                f"DEP-OUTDATED-{name.upper()}", "low", "dependency", line,
                f"{name} is deprecated or unmaintained",
                dep.get("advisory", "Migrate to a maintained alternative.")))
        elif status == "unknown":
            issues.append(_issue(
                f"DEP-UNPINNED-{name.upper()}", "info", "dependency", line,
                f"{name} is not pinned to an explicit version",
                dep.get("advisory", "Pin the version for reproducible builds.")))
    return issues


def _dedupe(issues: list[dict]) -> list[dict]:
    """Stable ordering (line, severity) with unique ids even when a rule fires twice."""
    order = {sev: i for i, sev in enumerate(SEVERITIES)}
    issues = sorted(issues, key=lambda i: (i["line"], order.get(i["severity"], 9), i["rule"]))
    seen: dict[str, int] = {}
    for issue in issues:
        count = seen.get(issue["id"], 0) + 1
        seen[issue["id"]] = count
        if count > 1:
            issue["id"] = f"{issue['id']}-{count}"
    return issues


def severity_counts(issues: list[dict]) -> dict:
    counts = {severity: 0 for severity in SEVERITIES}
    for issue in issues:
        counts[issue["severity"]] = counts.get(issue["severity"], 0) + 1
    return counts


def _score(issues: list[dict]) -> int:
    penalty = sum(SEVERITY_WEIGHTS.get(issue["severity"], 0) for issue in issues)
    return max(0, min(100, 100 - penalty))


def scan_issues(code: str, language: str, dependencies: list[dict]) -> list[dict]:
    """Security + style findings for one snippet (syntax errors are added separately)."""
    issues = list(_apply_rules(code, SECRET_RULES))
    if language == "python":
        issues += _apply_rules(code, PYTHON_RULES)
    elif language in ("javascript", "typescript"):
        issues += _apply_rules(code, JS_RULES)
    elif language in ("yaml", "json", "terraform"):
        issues += _apply_rules(code, CONFIG_RULES)
    elif language == "dockerfile":
        issues += _apply_rules(code, DOCKERFILE_RULES) + _dockerfile_file_rules(code)
    issues += _dependency_issues(dependencies)
    return issues


def run_validation(code: str, language: str = "", filename: str = "") -> dict:
    """Full report: syntax + security + dependencies + score. Pure, offline, no I/O."""
    started = time.perf_counter()
    resolved = normalise_language(language, filename)
    syntax = check_syntax(code, resolved)
    dependencies = collect_dependencies(code, resolved, filename)
    issues = scan_issues(code, resolved, dependencies)
    for error in syntax["errors"]:
        issues.append({
            "id": f"syntax-error-l{error['line']}",
            "severity": "high",
            "category": "syntax",
            "line": error["line"],
            "column": error["column"],
            "message": error["message"],
            "rule": f"{resolved.upper()}-SYNTAX",
            "remediation": "Fix the syntax error — the file cannot be parsed as "
                           f"{resolved}.",
        })
    issues = _dedupe(issues)
    counts = severity_counts(issues)
    return {
        "valid": bool(syntax["ok"] and counts["critical"] == 0),
        "language": resolved,
        "filename": filename or "",
        "syntax": syntax,
        "issues": issues,
        "issue_counts": counts,
        "dependencies": dependencies,
        "score": _score(issues),
        "scanned_at": core.iso(),
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
    }


def report_summary(report: dict) -> dict:
    """The compact copy stored on the share document (`share["validation"]`)."""
    return {
        "valid": report.get("valid", False),
        "score": report.get("score", 0),
        "language": report.get("language", ""),
        "syntax_ok": report.get("syntax", {}).get("ok", True),
        "issue_counts": report.get("issue_counts", {}),
        "issue_total": len(report.get("issues", [])),
        "dependency_total": len(report.get("dependencies", [])),
        "vulnerable_dependencies": sum(1 for d in report.get("dependencies", [])
                                       if d.get("status") == "vulnerable"),
        "top_issues": [
            {"rule": i["rule"], "severity": i["severity"], "line": i["line"],
             "message": i["message"]}
            for i in report.get("issues", [])
            if i["severity"] in ("critical", "high")
        ][:5],
        "scanned_at": report.get("scanned_at", core.iso()),
        "duration_ms": report.get("duration_ms", 0),
    }


def _guard_code(code: str) -> str:
    if not isinstance(code, str) or not code.strip():
        raise HTTPException(422, "code must not be empty — paste a snippet to validate")
    if len(code) > MAX_CODE_CHARS:
        raise HTTPException(
            413, f"code is too large ({len(code):,} characters) — the validator accepts "
                 f"up to {MAX_CODE_CHARS:,} characters, split the file first")
    return code


def _record_run(report: dict, *, user: dict | None = None, share_id: str = "",
                project_id: str = "") -> dict:
    """Persist one row in `validation_runs` for every analyser invocation."""
    return db.insert("validation_runs", {
        "share_id": share_id,
        "user_id": (user or {}).get("id", ""),
        "project_id": project_id,
        "language": report.get("language", ""),
        "valid": report.get("valid", False),
        "issue_counts": report.get("issue_counts", {}),
        "score": report.get("score", 0),
        "created_at": core.now(),
        "created_iso": report.get("scanned_at", core.iso()),
    })


# ================================================================ share RBAC

def _client_ip(request: Request | None) -> str:
    if request is None:
        return "127.0.0.1"
    return getattr(request.client, "host", "") or "127.0.0.1"


def effective_share_role(user: dict | None, share: dict | None) -> str | None:
    """max(project role, share permission role, admin when owner) — None when no access.

    Platform admins fall back to `admin` exactly like `core.assert_role` does, but an
    explicit role always wins so the matrix stays predictable.
    """
    if not user or not share:
        return None
    roles: list[str] = []
    if share.get("owner_id") and share.get("owner_id") == user.get("id"):
        roles.append("admin")
    project_role = core.role_for(user["id"], share.get("project_id", ""))
    if project_role:
        roles.append(project_role)
    permission = db.find_one("share_permissions", {"share_id": share.get("id", ""),
                                                   "user_id": user["id"]})
    if permission and permission.get("role"):
        roles.append(permission["role"])
    if not roles and core.is_platform_admin(user):
        roles.append("admin")
    if not roles:
        return None
    return max(roles, key=core.rank)


def assert_share_role(user: dict, share: dict, minimum: str) -> str:
    """Raise 403 (naming the required role) unless the caller clears `minimum`."""
    role = effective_share_role(user, share)
    if core.rank(role) < core.rank(minimum):
        raise HTTPException(
            403,
            f"your role ({role or 'none'}) cannot perform this action — {minimum} required",
        )
    return role or "none"


def _permission_flags(role: str) -> dict:
    """The four boolean columns stored on every `share_permissions` row."""
    level = core.rank(role)
    return {
        "can_view": level >= core.rank("viewer"),
        "can_edit": level >= core.rank("editor"),
        "can_share": level >= core.rank("editor"),
        "can_delete": level >= core.rank("admin"),
    }


def _capabilities(role: str) -> dict:
    return {**_permission_flags(role),
            "can_manage_permissions": core.rank(role) >= core.rank("admin")}


def _validate_share_role(role: str) -> str:
    key = (role or "").strip().lower()
    if key == "deployer":
        key = "editor"  # product tree synonym, see core.ROLE_RANK
    if key not in SHARE_ROLES:
        raise HTTPException(
            422, f"unknown role '{role}' — choose one of {', '.join(SHARE_ROLES)}")
    return key


def _get_share(share_id: str) -> dict:
    return core.get_or_404("code_shares", share_id, "code share")


def _log_access(share: dict, user: dict | None, action: str, detail: str = "",
                request: Request | None = None, ts: int | None = None,
                mirror: bool = True) -> dict:
    """Append one share access-log row and mirror it into the global audit trail."""
    stamp = ts if ts is not None else core.now()
    row = db.insert("code_share_access_logs", {
        "share_id": share.get("id", ""),
        "project_id": share.get("project_id", ""),
        "user_id": (user or {}).get("id", ""),
        "actor_email": (user or {}).get("email", "system"),
        "action": action if action in ACCESS_ACTIONS else "view",
        "detail": detail,
        "ip_address": _client_ip(request),
        "timestamp": stamp,
        "created_at": core.iso(stamp),
    })
    if mirror:
        core.audit(f"code_share.{action}", user=user, resource_type="code_share",
                   resource_id=share.get("id", ""), project_id=share.get("project_id", ""),
                   changes={"action": action, "detail": detail,
                            "title": share.get("title", "")},
                   category="code_share", request=request)
    return row


def _optional_user(authorization: str = Header(default="")) -> dict:
    """Auth is optional on the stateless analyser endpoints — the run is still recorded."""
    try:
        return require_user(authorization)
    except HTTPException:
        return {}


def _user_by_id(user_id: str) -> dict:
    return db.find_one("users", {"id": user_id}) or {}


def _share_view(share: dict, user: dict | None = None, *, full: bool = False) -> dict:
    """A share plus the caller's effective role and capability flags."""
    payload = {k: v for k, v in share.items() if full or k != "validation_report"}
    role = effective_share_role(user, share)
    owner = _user_by_id(share.get("owner_id", ""))
    payload["role"] = role or "none"
    payload["owner_email"] = owner.get("email", "")
    payload["owner_name"] = owner.get("name", "")
    payload["recipient_count"] = db.count("share_permissions", {"share_id": share["id"]})
    payload.update(_capabilities(role or ""))
    return payload


# ================================================================ pydantic bodies

class ValidateIn(BaseModel):
    code: str = ""
    language: str = ""
    filename: str = ""
    project_id: str = ""
    share_id: str = ""


class ShareIn(BaseModel):
    project_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str = ""
    language: str = ""
    filename: str = ""
    code: str = ""
    visibility: str = "team"
    expires_in_days: int | None = None


class ShareUpdateIn(BaseModel):
    title: str | None = None
    description: str | None = None
    language: str | None = None
    filename: str | None = None
    code: str | None = None
    visibility: str | None = None
    status: str | None = None


class RecipientIn(BaseModel):
    email: str = Field(min_length=3)
    role: str = "viewer"


class AssignRolesIn(BaseModel):
    share_id: str = Field(min_length=1)
    recipients: list[RecipientIn] = Field(default_factory=list)


class ShareRoleIn(BaseModel):
    role: str


class GitCredentialIn(BaseModel):
    project_id: str = Field(min_length=1)
    provider: str = "github"
    username: str = ""
    token: str = ""
    scopes: list[str] = Field(default_factory=lambda: ["repo", "read:user"])


class PathsIn(BaseModel):
    project_id: str = Field(min_length=1)
    paths: list[str] = Field(default_factory=list)


class CommitIn(BaseModel):
    project_id: str = Field(min_length=1)
    message: str = ""
    paths: list[str] | None = None
    branch: str = ""


class BranchOpIn(BaseModel):
    project_id: str = Field(min_length=1)
    branch: str = ""


class CreateBranchIn(BaseModel):
    project_id: str = Field(min_length=1)
    name: str = ""
    from_branch: str = ""


class SyncToGitIn(BaseModel):
    branch: str = "main"
    commit_message: str = ""


# ================================================================ validation endpoints

@router.post("/api/code/validate")
def validate_code(body: ValidateIn, request: Request, user: dict = Depends(_optional_user)):
    """Full static analysis: syntax, security, dependencies and a 0-100 quality score."""
    code = _guard_code(body.code)
    report = run_validation(code, body.language, body.filename)
    _record_run(report, user=user, share_id=body.share_id, project_id=body.project_id)
    return report


@router.post("/api/code/scan")
def scan_code(body: ValidateIn, request: Request, user: dict = Depends(_optional_user)):
    """Security-only pass — the same engine with style/syntax noise filtered out."""
    code = _guard_code(body.code)
    report = run_validation(code, body.language, body.filename)
    findings = [i for i in report["issues"] if i["category"] in ("security", "dependency")]
    counts = severity_counts(findings)
    _record_run(report, user=user, share_id=body.share_id, project_id=body.project_id)
    return {
        "findings": findings,
        "severity_counts": counts,
        "passed": counts["critical"] == 0 and counts["high"] == 0,
        "language": report["language"],
        "score": _score(findings),
        "dependencies": report["dependencies"],
        "scanned_at": report["scanned_at"],
        "duration_ms": report["duration_ms"],
    }


@router.get("/api/code/rules")
def list_rules():
    """The analyser catalogue — rendered by the "what do we check?" panel."""
    tables = {"secrets": SECRET_RULES, "python": PYTHON_RULES, "javascript": JS_RULES,
              "config": CONFIG_RULES, "dockerfile": DOCKERFILE_RULES}
    return {
        "languages": sorted(set(LANGUAGE_ALIASES.values())),
        "severities": list(SEVERITIES),
        "categories": list(CATEGORIES),
        "max_code_chars": MAX_CODE_CHARS,
        "rules": [
            {"rule": rule, "severity": severity, "category": category, "table": table,
             "message": message, "remediation": remediation}
            for table, rules in tables.items()
            for rule, _pattern, severity, category, message, remediation in rules
        ],
        "advisories": [{"package": name, "fixed_in": entry["fixed"],
                        "severity": entry["severity"], "advisory": entry["advisory"]}
                       for name, entry in sorted(DEPENDENCY_ADVISORIES.items())],
    }


@router.get("/api/code/validation-runs")
def list_validation_runs(project_id: str = Query(default=""),
                         share_id: str = Query(default=""),
                         page: int = 1, page_size: int = 25,
                         user: dict = Depends(require_user)):
    rows = db.find("validation_runs", sort=("created_at", -1), limit=100_000)
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = [r for r in rows if r.get("project_id") == project_id]
    if share_id:
        rows = [r for r in rows if r.get("share_id") == share_id]
    return core.paginate(rows, page, page_size)


# ================================================================ code shares

def _visible_shares(user: dict) -> list[dict]:
    shares = db.find("code_shares", sort=("created_at", -1), limit=100_000)
    return [s for s in shares if effective_share_role(user, s) is not None]


def _validate_visibility(visibility: str) -> str:
    key = (visibility or "team").strip().lower()
    if key not in VISIBILITIES:
        raise HTTPException(
            422, f"unknown visibility '{visibility}' — choose one of "
                 f"{', '.join(VISIBILITIES)}")
    return key


def _apply_validation(share: dict, code: str, language: str,
                      filename: str) -> tuple[dict, dict]:
    """Run the analyser and fold the result into a share document (returns the changes)."""
    report = run_validation(code, language, filename)
    return {
        "validation": report_summary(report),
        "validation_report": report,
        "security_score": report["score"],
        "status": "validated" if report["valid"] else "blocked",
        "validated_at": report["scanned_at"],
    }, report


@router.get("/api/code-shares")
def list_shares(project_id: str = Query(default=""), status: str = Query(default=""),
                language: str = Query(default=""), user: dict = Depends(require_user)):
    """Shares the caller can read — project viewers plus explicit share recipients."""
    shares = _visible_shares(user)
    if project_id:
        core.assert_role(user, project_id, "viewer")
        shares = [s for s in shares if s.get("project_id") == project_id]
    if status:
        shares = [s for s in shares if s.get("status") == status.strip().lower()]
    if language:
        shares = [s for s in shares if s.get("language") == language.strip().lower()]
    return [_share_view(s, user) for s in shares]


@router.post("/api/code-shares")
def create_share(body: ShareIn, request: Request, user: dict = Depends(require_user)):
    """Create a share — the snippet is validated inline and blocked on critical findings."""
    core.assert_role(user, body.project_id, "editor")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "give the share a title so recipients recognise it")
    code = _guard_code(body.code)
    visibility = _validate_visibility(body.visibility)
    language = normalise_language(body.language, body.filename)

    expires_at = None
    if body.expires_in_days:
        expires_at = core.now() + max(1, int(body.expires_in_days)) * 86400
    elif visibility == "link":
        expires_at = core.now() + LINK_TTL_DAYS * 86400

    changes, report = _apply_validation({}, code, language, body.filename)
    share = db.insert("code_shares", {
        "project_id": body.project_id,
        "owner_id": user["id"],
        "title": title,
        "description": body.description.strip(),
        "language": language,
        "filename": body.filename.strip(),
        "code": code,
        "visibility": visibility,
        "expires_at": expires_at,
        "link_token": secrets.token_urlsafe(16),
        "view_count": 0,
        "synced_to_git": False,
        "git_branch": "",
        "created_at": core.now(),
        "updated_at": core.now(),
        **changes,
    })
    _record_run(report, user=user, share_id=share["id"], project_id=body.project_id)
    _log_access(share, user, "create",
                f"created '{title}' ({language}) — {share['status']}", request)
    if share["status"] == "blocked":
        core.notify(user["id"], type="code_share", severity="warning",
                    title="Share blocked by the validator",
                    message=f"'{title}' has "
                            f"{report['issue_counts']['critical']} critical finding(s) — "
                            "fix them before sharing or syncing to Git.",
                    meta={"share_id": share["id"], "project_id": body.project_id})
    return _share_view(share, user, full=True)


@router.get("/api/code-shares/audit")
def project_share_audit(project_id: str = Query(default=""), action: str = Query(default=""),
                        share_id: str = Query(default=""), page: int = 1,
                        page_size: int = 25, user: dict = Depends(require_user)):
    """Access trail across every share of a project (newest first)."""
    if project_id:
        core.assert_role(user, project_id, "viewer")
        allowed = {s["id"] for s in db.find("code_shares", {"project_id": project_id},
                                            limit=100_000)}
    else:
        allowed = {s["id"] for s in _visible_shares(user)}
    rows = [r for r in db.find("code_share_access_logs", sort=("timestamp", -1),
                               limit=100_000) if r.get("share_id") in allowed]
    if action:
        rows = [r for r in rows if r.get("action") == action.strip().lower()]
    if share_id:
        rows = [r for r in rows if r.get("share_id") == share_id]
    titles = {s["id"]: s.get("title", "") for s in db.find("code_shares", limit=100_000)}
    rows = [{**r, "share_title": titles.get(r.get("share_id", ""), "")} for r in rows]
    payload = core.paginate(rows, page, page_size)
    payload["actions"] = list(ACCESS_ACTIONS)
    payload["project_id"] = project_id
    return payload


@router.get("/api/code-shares/{share_id}")
def get_share(share_id: str, request: Request, token: str = Query(default=""),
              user: dict = Depends(require_user)):
    """Share detail + its latest validation report. Records a `view` row."""
    share = _get_share(share_id)
    link_ok = (share.get("visibility") == "link" and token
               and secrets.compare_digest(token, share.get("link_token", "")))
    if not link_ok:
        assert_share_role(user, share, "viewer")
    views = int(share.get("view_count", 0)) + 1
    db.update("code_shares", {"id": share_id}, {"view_count": views})
    share["view_count"] = views
    _log_access(share, user, "view", "opened the share detail view", request)
    payload = _share_view(share, user, full=True)
    payload["validation"] = share.get("validation", {})
    payload["permissions"] = _permission_rows(share_id)
    payload["expired"] = bool(share.get("expires_at")
                              and int(share["expires_at"]) < core.now())
    return payload


@router.put("/api/code-shares/{share_id}")
def update_share(share_id: str, body: ShareUpdateIn, request: Request,
                 user: dict = Depends(require_user)):
    """Edit a share — project editors and share-level editor/admin recipients only."""
    share = _get_share(share_id)
    assert_share_role(user, share, "editor")
    fields = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if not fields:
        raise HTTPException(422, "supply at least one field to update")

    changes: dict = {}
    if "title" in fields:
        title = fields["title"].strip()
        if not title:
            raise HTTPException(422, "share title must not be empty")
        changes["title"] = title
    if "description" in fields:
        changes["description"] = fields["description"].strip()
    if "filename" in fields:
        changes["filename"] = fields["filename"].strip()
    if "visibility" in fields:
        changes["visibility"] = _validate_visibility(fields["visibility"])
    if "status" in fields and fields["status"] in SHARE_STATUSES:
        changes["status"] = fields["status"]
    if "code" in fields:
        changes["code"] = _guard_code(fields["code"])
    if "language" in fields:
        changes["language"] = normalise_language(fields["language"],
                                                 changes.get("filename",
                                                             share.get("filename", "")))

    code = changes.get("code", share.get("code", ""))
    language = changes.get("language", share.get("language", ""))
    filename = changes.get("filename", share.get("filename", ""))
    validation, report = _apply_validation(share, code, language, filename)
    changes.update(validation)
    changes["updated_at"] = core.now()
    db.update("code_shares", {"id": share_id}, changes)
    updated = _get_share(share_id)

    _record_run(report, user=user, share_id=share_id,
                project_id=share.get("project_id", ""))
    _log_access(updated, user, "edit",
                f"updated {', '.join(sorted(fields))} — revalidated as "
                f"{updated['status']}", request)
    return _share_view(updated, user, full=True)


@router.delete("/api/code-shares/{share_id}")
def delete_share(share_id: str, request: Request, user: dict = Depends(require_user)):
    """Delete a share — admins (the owner always counts as an admin) only."""
    share = _get_share(share_id)
    assert_share_role(user, share, "admin")
    db.delete("code_shares", {"id": share_id})
    revoked = db.delete("share_permissions", {"share_id": share_id})
    _log_access(share, user, "delete",
                f"deleted '{share.get('title', '')}' and revoked {revoked} recipient(s)",
                request)
    return {"deleted": share_id, "title": share.get("title", ""),
            "permissions_revoked": revoked}


@router.get("/api/code-shares/{share_id}/validation")
def share_validation(share_id: str, user: dict = Depends(require_user)):
    """The full stored validation report for a share."""
    share = _get_share(share_id)
    assert_share_role(user, share, "viewer")
    report = share.get("validation_report")
    if not report:
        raise HTTPException(404, "this share has never been validated — "
                                 "run POST /api/code-shares/{id}/revalidate first")
    return {**report, "share_id": share_id, "status": share.get("status", "draft"),
            "security_score": share.get("security_score", report.get("score", 0))}


@router.post("/api/code-shares/{share_id}/revalidate")
def revalidate_share(share_id: str, request: Request, user: dict = Depends(require_user)):
    """Re-run the analyser against the stored snippet and refresh the share status."""
    share = _get_share(share_id)
    assert_share_role(user, share, "editor")
    changes, report = _apply_validation(share, share.get("code", ""),
                                        share.get("language", ""),
                                        share.get("filename", ""))
    changes["updated_at"] = core.now()
    db.update("code_shares", {"id": share_id}, changes)
    updated = _get_share(share_id)
    _record_run(report, user=user, share_id=share_id,
                project_id=share.get("project_id", ""))
    _log_access(updated, user, "validate",
                f"revalidated — score {report['score']}, status {updated['status']}",
                request)
    return {**report, "share_id": share_id, "status": updated["status"],
            "security_score": updated.get("security_score", report["score"])}


@router.get("/api/shared-code/{share_id}/audit")
def share_audit(share_id: str, action: str = Query(default=""),
                user_id: str = Query(default=""), page: int = 1, page_size: int = 25,
                user: dict = Depends(require_user)):
    """Paginated access trail for one share, newest first."""
    share = _get_share(share_id)
    assert_share_role(user, share, "viewer")
    rows = db.find("code_share_access_logs", {"share_id": share_id},
                   sort=("timestamp", -1), limit=100_000)
    if action:
        rows = [r for r in rows if r.get("action") == action.strip().lower()]
    if user_id:
        rows = [r for r in rows if r.get("user_id") == user_id]
    payload = core.paginate(rows, page, page_size)
    payload["share_id"] = share_id
    payload["share_title"] = share.get("title", "")
    payload["actions"] = list(ACCESS_ACTIONS)
    return payload


# ================================================================ share permissions

def _permission_rows(share_id: str) -> list[dict]:
    """Recipients of a share, enriched with the live user record."""
    rows = db.find("share_permissions", {"share_id": share_id}, sort=("created_at", 1),
                   limit=1000)
    enriched = []
    for row in rows:
        member = _user_by_id(row.get("user_id", ""))
        enriched.append({
            **row,
            "email": member.get("email") or row.get("email", ""),
            "name": member.get("name") or (row.get("email", "").split("@")[0]),
            **_capabilities(row.get("role", "viewer")),
        })
    return enriched


def _upsert_permission(share: dict, invitee: dict, role: str, granted_by: str) -> dict:
    existing = db.find_one("share_permissions", {"share_id": share["id"],
                                                 "user_id": invitee["id"]})
    fields = {
        "share_id": share["id"],
        "user_id": invitee["id"],
        "email": invitee.get("email", ""),
        "role": role,
        **_permission_flags(role),
        "granted_by": granted_by,
    }
    if existing:
        db.update("share_permissions", {"id": existing["id"]},
                  {**fields, "updated_at": core.now()})
        return db.find_one("share_permissions", {"id": existing["id"]}) or {**existing,
                                                                            **fields}
    return db.insert("share_permissions", {**fields, "created_at": core.now()})


def _ensure_user(email: str) -> tuple[dict, bool]:
    """Resolve an email to a user, minting a placeholder account when it is unknown."""
    address = (email or "").strip().lower()
    if "@" not in address:
        raise HTTPException(422, f"'{email}' is not a valid email address")
    user = db.find_one("users", {"email": address})
    if user:
        return user, False
    return db.insert("users", {
        "email": address,
        "name": address.split("@")[0].replace(".", " ").title(),
        "is_demo": False,
        "is_admin": False,
        "is_placeholder": True,  # activates when they accept the invite and set a password
        "password_hash": _hash_password(secrets.token_urlsafe(16)),
        "created_at": core.now(),
    }), True


@router.get("/api/code-shares/{share_id}/permissions")
def list_share_permissions(share_id: str, user: dict = Depends(require_user)):
    share = _get_share(share_id)
    role = assert_share_role(user, share, "viewer")
    owner = _user_by_id(share.get("owner_id", ""))
    return {
        "share_id": share_id,
        "owner": {"user_id": share.get("owner_id", ""), "email": owner.get("email", ""),
                  "name": owner.get("name", ""), "role": "admin", "is_owner": True,
                  **_capabilities("admin")},
        "recipients": _permission_rows(share_id),
        "my_role": role,
        **_capabilities(role),
    }


@router.post("/api/share/assign-roles")
def assign_share_roles(body: AssignRolesIn, request: Request,
                       user: dict = Depends(require_user)):
    """Grant share-level roles by email — admin on the share required (owner counts)."""
    share = _get_share(body.share_id)
    assert_share_role(user, share, "admin")
    if not body.recipients:
        raise HTTPException(422, "supply at least one recipient to assign a role to")

    assigned = []
    for recipient in body.recipients:
        role = _validate_share_role(recipient.role)
        invitee, created = _ensure_user(recipient.email)
        if invitee["id"] == share.get("owner_id"):
            raise HTTPException(400, "the share owner already has admin access")
        row = _upsert_permission(share, invitee, role, user["id"])
        assigned.append({**row, "placeholder_created": created})
        _log_access(share, user, "permission_change",
                    f"granted {role} to {invitee.get('email', '')}", request)
        core.notify(invitee["id"], type="code_share", severity="info",
                    title=f"Shared with you: {share.get('title', 'a snippet')}",
                    message=f"{user.get('email')} gave you the {role} role on this share.",
                    meta={"share_id": share["id"], "role": role,
                          "project_id": share.get("project_id", "")})

    db.update("code_shares", {"id": share["id"]},
              {"status": "shared" if share.get("status") == "validated"
                         else share.get("status", "draft"),
               "updated_at": core.now()})
    return {"share_id": share["id"], "assigned": len(assigned),
            "permissions": _permission_rows(share["id"])}


@router.put("/api/code-shares/{share_id}/permissions/{user_id}")
def update_share_permission(share_id: str, user_id: str, body: ShareRoleIn,
                            request: Request, user: dict = Depends(require_user)):
    share = _get_share(share_id)
    assert_share_role(user, share, "admin")
    role = _validate_share_role(body.role)
    existing = db.find_one("share_permissions", {"share_id": share_id, "user_id": user_id})
    if not existing:
        raise HTTPException(404, "recipient not found on this share")
    db.update("share_permissions", {"id": existing["id"]},
              {"role": role, **_permission_flags(role), "updated_at": core.now()})
    updated = db.find_one("share_permissions", {"id": existing["id"]}) or existing
    _log_access(share, user, "permission_change",
                f"changed {existing.get('email', user_id)} from "
                f"{existing.get('role')} to {role}", request)
    core.notify(user_id, type="code_share", severity="info",
                title="Your share access changed",
                message=f"You are now {role} on '{share.get('title', '')}'.",
                meta={"share_id": share_id, "role": role})
    return {**updated, "role": role, **_capabilities(role)}


@router.delete("/api/code-shares/{share_id}/permissions/{user_id}")
def revoke_share_permission(share_id: str, user_id: str, request: Request,
                            user: dict = Depends(require_user)):
    share = _get_share(share_id)
    assert_share_role(user, share, "admin")
    existing = db.find_one("share_permissions", {"share_id": share_id, "user_id": user_id})
    if not existing:
        raise HTTPException(404, "recipient not found on this share")
    db.delete("share_permissions", {"id": existing["id"]})
    _log_access(share, user, "permission_change",
                f"revoked {existing.get('role', 'viewer')} access from "
                f"{existing.get('email', user_id)}", request)
    return {"revoked": user_id, "share_id": share_id, "role": existing.get("role", "")}


# ================================================================ git adapter (offline)
# A deterministic simulation over the document store: no network, no subprocess, no
# GitPython. Every mutation is a row change, so the UI can exercise the full flow.
# The remote-facing half (branch resolution, conflicts, commits, pushes) lives behind the
# mockable provider adapter in `app.services.git_sync` — these are its local aliases.

GIT_PROVIDERS = tuple(git_sync.PROVIDERS)
_BRANCH_NAME_RE = git_sync.BRANCH_NAME_RE
_default_branch = git_sync.default_branch
_branch_row = git_sync.branch_row
_remote_for = git_sync.remote_url
_make_commit = git_sync.make_commit


def _project(project_id: str) -> dict:
    return core.get_or_404("projects", project_id, "project")


def _working_tree(project: dict) -> dict:
    """The project's working tree row, created on first access."""
    tree = db.find_one("git_working_tree", {"project_id": project["id"]})
    if tree:
        return tree
    return db.insert("git_working_tree", {
        "project_id": project["id"],
        "branch": _default_branch(project),
        "staged": [],
        "unstaged": [],
        "untracked": [],
        "ahead": 0,
        "behind": 0,
        "conflicts": [],
        "updated_at": core.now(),
    })


def _tree_view(tree: dict) -> dict:
    staged = list(tree.get("staged", []))
    unstaged = list(tree.get("unstaged", []))
    untracked = list(tree.get("untracked", []))
    conflicts = list(tree.get("conflicts", []))
    return {
        "branch": tree.get("branch", "main"),
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "conflicts": conflicts,
        "ahead": int(tree.get("ahead", 0)),
        "behind": int(tree.get("behind", 0)),
        "clean": not (staged or unstaged or untracked or conflicts),
        "updated_at": tree.get("updated_at", core.now()),
    }


def _save_tree(tree: dict, **changes) -> dict:
    changes["updated_at"] = core.now()
    db.update("git_working_tree", {"id": tree["id"]}, changes)
    return {**tree, **changes}


def _mask_token(cred: dict) -> dict:
    """Credentials are stored as a sha256 hash — the mask is derived from the hash."""
    digest = cred.get("token_hash", "")
    return {
        "id": cred["id"],
        "project_id": cred.get("project_id", ""),
        "provider": cred.get("provider", ""),
        "username": cred.get("username", ""),
        "scopes": cred.get("scopes", []),
        "masked_token": f"{'•' * 12}{digest[-4:] if digest else ''}",
        "fingerprint": digest[:12],
        "connected_at": cred.get("connected_at", 0),
        "last_used_at": cred.get("last_used_at"),
    }


@router.post("/api/git/credentials")
def connect_git_credentials(body: GitCredentialIn, request: Request,
                            user: dict = Depends(require_user)):
    """Store a personal access token as a sha256 hash — the token itself is discarded."""
    core.assert_role(user, body.project_id, "editor")
    provider = (body.provider or "github").strip().lower()
    if provider not in GIT_PROVIDERS:
        raise HTTPException(422, f"unknown provider '{body.provider}' — choose one of "
                                 f"{', '.join(GIT_PROVIDERS)}")
    username = body.username.strip()
    token = body.token.strip()
    if not username:
        raise HTTPException(422, "git username must not be empty")
    if not token:
        raise HTTPException(422, "personal access token must not be empty")

    digest = hashlib.sha256(token.encode()).hexdigest()
    existing = db.find_one("git_credentials", {"user_id": user["id"],
                                               "project_id": body.project_id,
                                               "provider": provider})
    fields = {"username": username, "token_hash": digest, "scopes": body.scopes,
              "connected_at": core.now(), "last_used_at": None}
    if existing:
        db.update("git_credentials", {"id": existing["id"]}, fields)
        cred = {**existing, **fields}
    else:
        cred = db.insert("git_credentials", {"user_id": user["id"],
                                             "project_id": body.project_id,
                                             "provider": provider, **fields})
    core.audit("git.credentials_connected", user=user, resource_type="git_credential",
               resource_id=cred["id"], project_id=body.project_id,
               changes={"provider": provider, "username": username,
                        "scopes": body.scopes}, category="integration", request=request)
    return _mask_token(cred)


@router.get("/api/git/credentials")
def list_git_credentials(project_id: str = Query(default=""),
                         user: dict = Depends(require_user)):
    rows = db.find("git_credentials", {"user_id": user["id"]}, sort=("connected_at", -1),
                   limit=200)
    if project_id:
        core.assert_role(user, project_id, "viewer")
        rows = [r for r in rows if r.get("project_id") == project_id]
    return [_mask_token(r) for r in rows]


@router.delete("/api/git/credentials/{cred_id}")
def delete_git_credentials(cred_id: str, request: Request,
                           user: dict = Depends(require_user)):
    cred = db.find_one("git_credentials", {"id": cred_id})
    if not cred or cred.get("user_id") != user["id"]:
        raise HTTPException(404, "git credential not found")
    db.delete("git_credentials", {"id": cred_id})
    core.audit("git.credentials_revoked", user=user, resource_type="git_credential",
               resource_id=cred_id, project_id=cred.get("project_id", ""),
               changes={"provider": cred.get("provider", "")}, category="integration",
               request=request)
    return {"deleted": cred_id, "provider": cred.get("provider", "")}


@router.get("/api/git/branches")
def list_branches(project_id: str = Query(...), user: dict = Depends(require_user)):
    core.assert_role(user, project_id, "viewer")
    project = _project(project_id)
    rows = db.find("git_branches", {"project_id": project_id}, sort=("name", 1), limit=500)
    if not rows:
        rows = [db.insert("git_branches", {
            "project_id": project_id, "name": _default_branch(project), "is_default": True,
            "last_commit": "", "last_commit_message": "", "author": "", "ahead": 0,
            "behind": 0, "updated_at": core.now()})]
    return sorted(rows, key=lambda r: (not r.get("is_default"), r.get("name", "")))


@router.post("/api/git/branches")
def create_branch(body: CreateBranchIn, request: Request,
                  user: dict = Depends(require_user)):
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    name = (body.name or "").strip()
    if not _BRANCH_NAME_RE.match(name):
        raise HTTPException(422, "branch names may contain letters, digits, '.', '_', "
                                 "'-' and '/' and must start with a letter or digit")
    if _branch_row(body.project_id, name):
        raise HTTPException(409, f"branch '{name}' already exists")
    source_name = (body.from_branch or "").strip() or _working_tree(project).get(
        "branch", _default_branch(project))
    source = _branch_row(body.project_id, source_name)
    row = db.insert("git_branches", {
        "project_id": body.project_id,
        "name": name,
        "is_default": False,
        "from_branch": source_name,
        "last_commit": (source or {}).get("last_commit", ""),
        "last_commit_message": (source or {}).get("last_commit_message", ""),
        "author": user.get("email", ""),
        "ahead": 0,
        "behind": 0,
        "updated_at": core.now(),
    })
    core.audit("git.branch_created", user=user, resource_type="git_branch",
               resource_id=row["id"], project_id=body.project_id,
               changes={"name": name, "from": source_name}, category="integration",
               request=request)
    return row


@router.post("/api/git/checkout")
def checkout_branch(body: BranchOpIn, request: Request, user: dict = Depends(require_user)):
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    name = (body.branch or "").strip()
    branch = _branch_row(body.project_id, name)
    if not branch:
        raise HTTPException(404, f"branch '{name}' not found")
    tree = _save_tree(_working_tree(project), branch=name,
                      ahead=int(branch.get("ahead", 0)),
                      behind=int(branch.get("behind", 0)),
                      conflicts=[])
    core.audit("git.checkout", user=user, resource_type="git_branch",
               resource_id=branch["id"], project_id=body.project_id,
               changes={"branch": name}, category="integration", request=request)
    return {"checked_out": name, "status": _tree_view(tree)}


@router.get("/api/git/status")
def git_status(project_id: str = Query(...), user: dict = Depends(require_user)):
    core.assert_role(user, project_id, "viewer")
    project = _project(project_id)
    tree = _working_tree(project)
    branch = _branch_row(project_id, tree.get("branch", "")) or {}
    return {**_tree_view(tree), "project_id": project_id,
            "remote": _remote_for(project),
            "last_commit": branch.get("last_commit", ""),
            "last_commit_message": branch.get("last_commit_message", "")}


@router.post("/api/git/stage")
def stage_paths(body: PathsIn, request: Request, user: dict = Depends(require_user)):
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    paths = [p.strip() for p in body.paths if p and p.strip()]
    if not paths:
        raise HTTPException(422, "supply at least one path to stage")
    tree = _working_tree(project)
    staged = list(tree.get("staged", []))
    unstaged = [row for row in tree.get("unstaged", []) if row.get("path") not in paths]
    untracked = [row for row in tree.get("untracked", []) if row not in paths]
    for path in paths:
        if path not in staged:
            staged.append(path)
    tree = _save_tree(tree, staged=staged, unstaged=unstaged, untracked=untracked)
    return {"staged": staged, "status": _tree_view(tree)}


@router.post("/api/git/unstage")
def unstage_paths(body: PathsIn, request: Request, user: dict = Depends(require_user)):
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    paths = [p.strip() for p in body.paths if p and p.strip()]
    if not paths:
        raise HTTPException(422, "supply at least one path to unstage")
    tree = _working_tree(project)
    staged = [p for p in tree.get("staged", []) if p not in paths]
    unstaged = list(tree.get("unstaged", []))
    known = {row.get("path") for row in unstaged}
    for path in paths:
        if path in tree.get("staged", []) and path not in known:
            unstaged.append({"path": path, "status": "modified"})
    tree = _save_tree(tree, staged=staged, unstaged=unstaged)
    return {"staged": staged, "status": _tree_view(tree)}


@router.post("/api/git/commit")
def git_commit(body: CommitIn, request: Request, user: dict = Depends(require_user)):
    """Commit the staged set (or an explicit path list) on the checked-out branch."""
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    message = (body.message or "").strip()
    if not message:
        raise HTTPException(422, "commit message must not be empty")

    tree = _working_tree(project)
    branch = (body.branch or "").strip() or tree.get("branch", _default_branch(project))
    staged = list(tree.get("staged", []))
    if body.paths:
        requested = [p.strip() for p in body.paths if p and p.strip()]
        files = [p for p in requested if p in staged] or requested
    else:
        files = staged
    if not files:
        raise HTTPException(422, "nothing staged — stage files before committing")

    commit = _make_commit(project, branch=branch, message=message, files=files,
                          author=user)
    remaining = [p for p in staged if p not in files]
    tree = _save_tree(tree, staged=remaining, ahead=int(tree.get("ahead", 0)) + 1)
    core.audit("git.committed", user=user, resource_type="git_commit",
               resource_id=commit["id"], project_id=body.project_id,
               changes={"sha": commit["short_sha"], "branch": branch,
                        "files": len(files)}, category="integration", request=request)
    return {**commit, "status": _tree_view(tree)}


@router.post("/api/git/push")
def git_push(body: BranchOpIn, request: Request, user: dict = Depends(require_user)):
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    tree = _working_tree(project)
    branch = (body.branch or "").strip() or tree.get("branch", _default_branch(project))
    pending = [c for c in db.find("git_commits", {"project_id": body.project_id},
                                  sort=("timestamp", 1), limit=100_000)
               if c.get("branch") == branch and not c.get("pushed")]
    for commit in pending:
        db.update("git_commits", {"id": commit["id"]},
                  {"pushed": True, "pushed_at": core.now()})
    row = _branch_row(body.project_id, branch)
    if row:
        db.update("git_branches", {"id": row["id"]}, {"ahead": 0, "updated_at": core.now()})
    if tree.get("branch") == branch:
        _save_tree(tree, ahead=0)
    remote = _remote_for(project)
    core.audit("git.pushed", user=user, resource_type="git_branch",
               resource_id=branch, project_id=body.project_id,
               changes={"branch": branch, "commits": len(pending), "remote": remote},
               category="integration", request=request)
    return {"pushed": len(pending), "branch": branch, "remote": remote,
            "commits": [c["short_sha"] for c in pending]}


@router.post("/api/git/pull")
def git_pull(body: BranchOpIn, request: Request, user: dict = Depends(require_user)):
    """Fast-forward pull. The `conflict-demo` branch always conflicts, by design."""
    core.assert_role(user, body.project_id, "editor")
    project = _project(body.project_id)
    tree = _working_tree(project)
    branch = (body.branch or "").strip() or tree.get("branch", _default_branch(project))
    row = _branch_row(body.project_id, branch)

    if branch == CONFLICT_BRANCH:
        conflicts = [
            {"path": "docker-compose.yml", "reason": "both modified",
             "ours": "image: ghcr.io/demo/api:1.4.0", "theirs": "image: ghcr.io/demo/api:1.5.0"},
            {"path": "app/config.py", "reason": "both modified",
             "ours": "TIMEOUT = 30", "theirs": "TIMEOUT = 60"},
        ]
        if tree.get("branch") == branch:
            _save_tree(tree, conflicts=[c["path"] for c in conflicts])
        core.audit("git.pull_conflict", user=user, resource_type="git_branch",
                   resource_id=branch, project_id=body.project_id,
                   changes={"branch": branch, "conflicts": len(conflicts)},
                   category="integration", request=request)
        return {"pulled": 0, "branch": branch, "conflicts": conflicts,
                "fast_forward": False,
                "message": "merge conflicts — resolve the files above, then commit"}

    pulled = int((row or {}).get("behind", 0))
    if row:
        db.update("git_branches", {"id": row["id"]}, {"behind": 0, "updated_at": core.now()})
    if tree.get("branch") == branch:
        _save_tree(tree, behind=0, conflicts=[])
    core.audit("git.pulled", user=user, resource_type="git_branch", resource_id=branch,
               project_id=body.project_id, changes={"branch": branch, "commits": pulled},
               category="integration", request=request)
    return {"pulled": pulled, "branch": branch, "conflicts": [], "fast_forward": True,
            "message": f"fast-forwarded {branch} by {pulled} commit(s)"}


@router.get("/api/git/commits")
def list_commits(project_id: str = Query(...), branch: str = Query(default=""),
                 limit: int = 50, user: dict = Depends(require_user)):
    core.assert_role(user, project_id, "viewer")
    rows = db.find("git_commits", {"project_id": project_id}, sort=("timestamp", -1),
                   limit=100_000)
    if branch:
        rows = [r for r in rows if r.get("branch") == branch.strip()]
    return rows[:max(1, min(500, int(limit or 50)))]


@router.post("/api/code-shares/{share_id}/sync-to-git")
def sync_share_to_git(share_id: str, body: SyncToGitIn, request: Request,
                      user: dict = Depends(require_user)):
    """Commit + push a validated share into a branch and trigger the deploy pipeline.

    Every git operation is delegated to the provider adapter in `app.services.git_sync`;
    this endpoint owns the share RBAC, the access trail and the mapping from the adapter's
    explicit refusals onto HTTP statuses (409 unvalidated/blocked/conflict, 422 bad branch).
    """
    share = _get_share(share_id)
    assert_share_role(user, share, "editor")
    project = _project(share.get("project_id", ""))

    try:
        result = git_sync.sync_share(share, project, branch=body.branch,
                                     message=body.commit_message, author=user)
    except git_sync.GitSyncError as exc:
        _log_access(share, user, "sync", f"sync refused — {exc.message}", request)
        raise HTTPException(exc.status, exc.detail()) from exc

    updated = _get_share(share_id)
    _log_access(updated, user, "sync",
                f"synced to {result.branch} as {result.short_sha}", request)
    core.notify(share.get("owner_id", ""), type="code_share", severity="success",
                title="Share synced to Git",
                message=f"'{share.get('title', '')}' landed on {result.branch} "
                        f"({result.short_sha}) and triggered the deploy pipeline.",
                meta={"share_id": share_id, "branch": result.branch,
                      "sha": result.commit_sha, "project_id": project["id"]})
    return {
        "synced": result.synced,
        "share_id": share_id,
        "branch": result.branch,
        "commit_sha": result.commit_sha,
        "short_sha": result.short_sha,
        "files": result.files,
        "remote": result.remote,
        "pipeline_triggered": result.pipeline_triggered,
        "message": result.message,
    }


# ================================================================ seed data

_CLEAN_FASTAPI_ROUTE = '''from fastapi import APIRouter, HTTPException

from app.services import queue, storage

router = APIRouter(prefix="/api/health", tags=["health"])


@router.get("")
def health(deep: bool = False) -> dict:
    # Liveness probe polled by the CloudLaunch load balancer every 10 seconds.
    checks = {"api": "ok"}
    if deep:
        checks["database"] = storage.ping()
        checks["queue"] = queue.ping()
    unhealthy = [name for name, state in checks.items() if state != "ok"]
    if unhealthy:
        raise HTTPException(503, "unhealthy dependencies: " + ", ".join(unhealthy))
    return {"status": "ok", "checks": checks}
'''

_ROOT_DOCKERFILE = '''FROM python:3.12-slim

WORKDIR /srv/app

COPY requirements.txt ./
RUN apt-get update && apt-get install -y build-essential curl \\
    && pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
'''

_EVAL_WIDGET_JS = '''export function renderWidget(container, config) {
  const settings = eval("(" + config.raw + ")");
  container.innerHTML = settings.html;

  const apiKey = "sk_live_9f2b71c4a8de4417bd93";
  return fetch("https://api.analytics.inkwell.dev/v1/track", {
    method: "POST",
    headers: { Authorization: "Bearer " + apiKey },
    body: JSON.stringify({ widget: settings.id }),
  });
}
'''

_COMPOSE_YAML = '''version: "3.9"

services:
  api:
    image: ghcr.io/demo/inkwell-api:latest
    restart: unless-stopped
    environment:
      DATABASE_URL: postgres://inkwell:hunter2@db:5432/inkwell
      POSTGRES_PASSWORD: sup3rs3cret-inkwell
    ports:
      - "8000:8000"
    depends_on:
      - db

  db:
    image: postgres:16.3
    volumes:
      - pgdata:/var/lib/postgresql/data

volumes:
  pgdata:
'''

_INFRA_YAML = '''# Relay worker infrastructure values, rendered by the deploy pipeline.
project: relay-worker
region: us-west-2

network:
  vpc_cidr: 10.20.0.0/16
  private_subnets:
    - 10.20.1.0/24
    - 10.20.2.0/24
  allowed_ingress:
    - description: HTTPS from the load balancer
      cidr: 10.20.0.0/16
      port: 443

worker:
  image: ghcr.io/demo/relay-worker:1.8.3
  replicas: 3
  resources:
    cpu: 500m
    memory: 512Mi
  autoscaling:
    min_replicas: 2
    max_replicas: 8
    target_cpu_percent: 65
'''

_REQUIREMENTS_TXT = '''fastapi==0.111.0
uvicorn[standard]==0.30.1
pydantic==2.7.1
requests==2.28.1
django==3.2.9
pyyaml==5.3.1
urllib3==2.2.1
'''

SHARE_BLUEPRINTS = [
    {
        "id": "share-aurora-health", "project": 0, "title": "Aurora health-check route",
        "description": "Clean FastAPI liveness probe — the reference snippet reviewers "
                       "compare new routes against.",
        "language": "python", "filename": "app/routes/health.py",
        "code": _CLEAN_FASTAPI_ROUTE, "visibility": "team", "age_days": 9,
        "recipients": [(0, "admin"), (1, "editor"), (2, "viewer")],
    },
    {
        "id": "share-aurora-dockerfile", "project": 0, "title": "Aurora API container image",
        "description": "Production Dockerfile up for review — the scanner flags the "
                       "missing USER directive.",
        "language": "dockerfile", "filename": "Dockerfile",
        "code": _ROOT_DOCKERFILE, "visibility": "team", "age_days": 7,
        "recipients": [(1, "editor"), (2, "viewer")],
    },
    {
        "id": "share-aurora-requirements", "project": 0,
        "title": "Aurora pinned dependencies",
        "description": "requirements.txt audit — three pins are behind their patched "
                       "releases.",
        "language": "requirements", "filename": "requirements.txt",
        "code": _REQUIREMENTS_TXT, "visibility": "team", "age_days": 5,
        "recipients": [(0, "admin"), (2, "viewer")],
    },
    {
        "id": "share-inkwell-widget", "project": 1, "title": "Inkwell embed widget",
        "description": "Third-party embed snippet — BLOCKED: it evals remote config and "
                       "ships a live API key.",
        "language": "javascript", "filename": "src/widget.js",
        "code": _EVAL_WIDGET_JS, "visibility": "private", "age_days": 4,
        "recipients": [(0, "admin"), (1, "editor")],
    },
    {
        "id": "share-inkwell-compose", "project": 1, "title": "Inkwell local compose stack",
        "description": "docker-compose used by contributors — the database password is "
                       "still in plaintext.",
        "language": "yaml", "filename": "docker-compose.yml",
        "code": _COMPOSE_YAML, "visibility": "link", "age_days": 3,
        "recipients": [(1, "editor"), (2, "viewer")],
    },
    {
        "id": "share-relay-infra", "project": 2, "title": "Relay infrastructure values",
        "description": "Validated infrastructure values file — clean scan, safe to sync "
                       "to the worker branch.",
        "language": "yaml", "filename": "infra/values.yaml",
        "code": _INFRA_YAML, "visibility": "team", "age_days": 2,
        "recipients": [(0, "admin"), (1, "editor"), (2, "viewer")],
    },
]

GIT_BRANCH_BLUEPRINTS = {
    core.DEMO_PROJECTS[0]: [
        ("main", True, "Merge pull request #214 from demo/rate-limit-headers", 0, 0),
        ("feature/rate-limits", False, "Add per-token rate limit buckets", 2, 0),
        (CONFLICT_BRANCH, False, "Bump API image to 1.5.0", 1, 3),
    ],
    core.DEMO_PROJECTS[1]: [
        ("main", True, "Ship the new pricing page hero", 0, 0),
        ("release/2026-08", False, "Cut the August release branch", 0, 2),
        (CONFLICT_BRANCH, False, "Rewrite the compose stack", 2, 4),
    ],
    core.DEMO_PROJECTS[2]: [
        ("develop", True, "Retry failed notification batches", 1, 0),
        ("main", False, "Release relay-worker 1.8.3", 0, 0),
        (CONFLICT_BRANCH, False, "Swap the queue driver", 1, 2),
    ],
}

GIT_COMMIT_BLUEPRINTS = {
    core.DEMO_PROJECTS[0]: [
        ("main", "Merge pull request #214 from demo/rate-limit-headers",
         ["app/middleware/ratelimit.py", "tests/test_ratelimit.py"], 1),
        ("main", "Return X-RateLimit-* headers on every response",
         ["app/middleware/ratelimit.py"], 2),
        ("main", "Pin uvicorn to 0.30.1", ["requirements.txt"], 4),
        ("feature/rate-limits", "Add per-token rate limit buckets",
         ["app/middleware/ratelimit.py", "app/config.py"], 1),
        ("feature/rate-limits", "Sketch the bucket store interface",
         ["app/middleware/ratelimit.py"], 3),
    ],
    core.DEMO_PROJECTS[1]: [
        ("main", "Ship the new pricing page hero",
         ["src/pages/Pricing.tsx", "src/styles/hero.css"], 1),
        ("main", "Lazy-load the embed widget bundle", ["src/widget.js"], 3),
        ("main", "Upgrade vite to 5.3.1", ["package.json", "package-lock.json"], 6),
        ("release/2026-08", "Cut the August release branch", ["CHANGELOG.md"], 2),
    ],
    core.DEMO_PROJECTS[2]: [
        ("develop", "Retry failed notification batches",
         ["worker/retry.go", "worker/retry_test.go"], 1),
        ("develop", "Add a dead-letter queue for poisoned jobs", ["worker/dlq.go"], 2),
        ("main", "Release relay-worker 1.8.3", ["CHANGELOG.md", "infra/values.yaml"], 5),
        ("main", "Tune autoscaling targets", ["infra/values.yaml"], 8),
    ],
}

GIT_TREE_BLUEPRINTS = {
    core.DEMO_PROJECTS[0]: {
        "branch": "feature/rate-limits",
        "staged": ["app/middleware/ratelimit.py"],
        "unstaged": [{"path": "app/config.py", "status": "modified"},
                     {"path": "README.md", "status": "modified"}],
        "untracked": ["notes/rate-limit-design.md"],
        "ahead": 2, "behind": 0, "conflicts": [],
    },
    core.DEMO_PROJECTS[1]: {
        "branch": "main", "staged": [], "unstaged": [], "untracked": [],
        "ahead": 0, "behind": 0, "conflicts": [],
    },
    core.DEMO_PROJECTS[2]: {
        "branch": "develop",
        "staged": ["worker/retry.go"],
        "unstaged": [{"path": "infra/values.yaml", "status": "modified"}],
        "untracked": ["worker/dlq_test.go"],
        "ahead": 1, "behind": 0, "conflicts": [],
    },
}

_SEED_IPS = ("203.0.113.24", "198.51.100.7", "192.0.2.55", "203.0.113.91")
_SEED_LOG_ACTIONS = (
    ("view", "opened the share detail view"),
    ("view", "reviewed the validation report"),
    ("download", "downloaded the snippet as a file"),
    ("validate", "re-ran the security scan"),
    ("edit", "updated the description"),
    ("permission_change", "changed a recipient role"),
    ("share", "sent the share link to a teammate"),
)


def _seed_shares() -> None:
    """Six realistic shares, each carrying a real (freshly computed) validation report."""
    if db.count("code_shares") > 0:
        return
    demo = core.demo_user()
    if not demo:
        return
    for blueprint in SHARE_BLUEPRINTS:
        project_id = core.DEMO_PROJECTS[blueprint["project"]]
        created = core.now() - blueprint["age_days"] * 86400
        code = blueprint["code"]
        language = normalise_language(blueprint["language"], blueprint["filename"])
        report = run_validation(code, language, blueprint["filename"])
        status = "validated" if report["valid"] else "blocked"
        share = db.insert("code_shares", {
            "id": blueprint["id"],
            "project_id": project_id,
            "owner_id": demo["id"],
            "title": blueprint["title"],
            "description": blueprint["description"],
            "language": language,
            "filename": blueprint["filename"],
            "code": code,
            "visibility": blueprint["visibility"],
            "status": status,
            "validation": report_summary(report),
            "validation_report": report,
            "security_score": report["score"],
            "validated_at": report["scanned_at"],
            "expires_at": (created + LINK_TTL_DAYS * 86400
                           if blueprint["visibility"] == "link" else None),
            "link_token": secrets.token_urlsafe(16),
            "view_count": 3 + blueprint["age_days"],
            "synced_to_git": False,
            "git_branch": "",
            "created_at": created,
            "updated_at": created,
        })
        db.insert("validation_runs", {
            "share_id": share["id"], "user_id": demo["id"], "project_id": project_id,
            "language": language, "valid": report["valid"],
            "issue_counts": report["issue_counts"], "score": report["score"],
            "created_at": created, "created_iso": core.iso(created),
        })
        for index, role in blueprint["recipients"]:
            mate = db.find_one("users", {"email": core.TEAMMATE_EMAILS[index]})
            if not mate:
                continue
            db.insert("share_permissions", {
                "share_id": share["id"],
                "user_id": mate["id"],
                "email": mate["email"],
                "role": role,
                **_permission_flags(role),
                "granted_by": demo["id"],
                "created_at": created + 3600,
            })


def _seed_access_logs() -> None:
    """~20 access rows spread over the last 10 days, mirrored into the audit trail."""
    if db.count("code_share_access_logs") > 0:
        return
    shares = db.find("code_shares", limit=100)
    if not shares:
        return
    actors = [core.demo_user()] + [db.find_one("users", {"email": email})
                                   for email in core.TEAMMATE_EMAILS]
    actors = [a for a in actors if a]
    if not actors:
        return

    rng = random.Random(20260822)
    for index in range(21):
        share = shares[index % len(shares)]
        actor = actors[index % len(actors)]
        action, detail = _SEED_LOG_ACTIONS[index % len(_SEED_LOG_ACTIONS)]
        ts = core.now() - int((index / 21) * 10 * 86400) - rng.randint(120, 7200)
        db.insert("code_share_access_logs", {
            "share_id": share["id"],
            "project_id": share.get("project_id", ""),
            "user_id": actor["id"],
            "actor_email": actor.get("email", ""),
            "action": action,
            "detail": detail,
            "ip_address": rng.choice(_SEED_IPS),
            "timestamp": ts,
            "created_at": core.iso(ts),
        })
        db.insert("audit_logs", {
            "user_id": actor["id"],
            "actor_email": actor.get("email", ""),
            "action": f"code_share.{action}",
            "resource_type": "code_share",
            "resource_id": share["id"],
            "project_id": share.get("project_id", ""),
            "category": "code_share",
            "ip_address": rng.choice(_SEED_IPS),
            "changes": {"action": action, "detail": detail,
                        "title": share.get("title", "")},
            "timestamp": ts,
            "created_at": core.iso(ts),
        })


def _seed_git() -> None:
    """Branches, commits and a working tree per demo project (incl. `conflict-demo`)."""
    demo = core.demo_user()
    author = (demo or {}).get("name") or "Demo User"
    author_email = (demo or {}).get("email", core.DEMO_EMAIL)

    if db.count("git_branches") == 0:
        for project_id, branches in GIT_BRANCH_BLUEPRINTS.items():
            for name, is_default, message, ahead, behind in branches:
                sha = hashlib.sha1(f"{project_id}|{name}|{message}".encode()).hexdigest()
                db.insert("git_branches", {
                    "id": f"branch-{project_id}-{name.replace('/', '-')}",
                    "project_id": project_id,
                    "name": name,
                    "is_default": is_default,
                    "last_commit": sha[:7],
                    "last_commit_message": message,
                    "author": author,
                    "ahead": ahead,
                    "behind": behind,
                    "updated_at": core.now() - 3600 * (2 + ahead),
                })

    if db.count("git_commits") == 0:
        for project_id, commits in GIT_COMMIT_BLUEPRINTS.items():
            for order, (branch, message, files, age_days) in enumerate(commits):
                ts = core.now() - age_days * 86400 - order * 5400
                sha = hashlib.sha1(
                    f"{project_id}|{branch}|{message}|{order}".encode()).hexdigest()
                db.insert("git_commits", {
                    "id": f"commit-{sha[:12]}",
                    "project_id": project_id,
                    "sha": sha,
                    "short_sha": sha[:7],
                    "message": message,
                    "author": author,
                    "author_email": author_email,
                    "branch": branch,
                    "files": files,
                    "pushed": True,
                    "timestamp": ts,
                    "created_at": core.iso(ts),
                })

    if db.count("git_working_tree") == 0:
        for project_id, tree in GIT_TREE_BLUEPRINTS.items():
            db.insert("git_working_tree", {"id": f"tree-{project_id}",
                                           "project_id": project_id, **tree,
                                           "updated_at": core.now() - 1800})


def _seed_git_credentials() -> None:
    """Demo Git connections — only the sha256 of each (throwaway) token is persisted."""
    if db.count("git_credentials") > 0:
        return
    demo = core.demo_user()
    if not demo:
        return
    connections = [
        (core.DEMO_PROJECTS[0], "github", "demo-dev", ["repo", "workflow", "read:user"]),
        (core.DEMO_PROJECTS[1], "github", "demo-dev", ["repo", "read:user"]),
        (core.DEMO_PROJECTS[2], "gitlab", "demo.dev", ["api", "read_repository"]),
    ]
    for index, (project_id, provider, username, scopes) in enumerate(connections):
        raw = f"{provider}_pat_{secrets.token_urlsafe(24)}"  # discarded immediately
        db.insert("git_credentials", {
            "id": f"gitcred-{project_id}-{provider}",
            "user_id": demo["id"],
            "project_id": project_id,
            "provider": provider,
            "username": username,
            "token_hash": hashlib.sha256(raw.encode()).hexdigest(),
            "scopes": scopes,
            "connected_at": core.now() - (14 - index) * 86400,
            "last_used_at": core.now() - (index + 1) * 3600,
        })


def seed() -> None:
    """Idempotent boot seeding — guarded per collection so reboots never duplicate rows."""
    _seed_shares()
    _seed_access_logs()
    _seed_git()
    _seed_git_credentials()
