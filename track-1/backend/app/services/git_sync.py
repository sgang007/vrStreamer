"""Git provider adapter for the unified code-to-cloud sync.

`app.routes.codeshare` used to talk to the git document store inline: it minted the commit,
rolled the branch pointer forward and had no notion of a *remote* at all. The advisor
directive is that every Git/AWS/payment call sits behind a mockable adapter, so that work
lives here now, one seam behind a provider registry:

    provider = git_sync.provider_for(project)          # github / gitlab / bitbucket / gitea
    result   = git_sync.sync_share(share, project, branch="main", author=user)

Everything is DETERMINISTIC and OFFLINE — no network, no subprocess, no GitPython. The
"remote" is the set of rows already stored for the project and every synthesised sha is a
sha1 of the ids that produced it, so the same inputs always give the same answer.

Failure paths are explicit, never silent — each maps onto exactly one HTTP status:

    InvalidBranchName   422  the caller asked for a branch git would reject
    ShareNotValidated   409  the snippet never went through the validator
    ShareBlocked        409  the validator blocked it (critical findings)
    MergeConflict       409  the target branch diverged on the same path

Tests substitute a fake provider with `set_provider(FakeProvider())` (or by editing the
`PROVIDERS` registry directly) and restore the shipped adapters with `reset_providers()`.

Collections (all pre-existing — declared in app.routes.codeshare)
    git_branches   {id, project_id, name, is_default, last_commit, last_commit_message,
                    author, ahead, behind, updated_at}
    git_commits    {id, project_id, sha, short_sha, message, author, author_email, branch,
                    files, pushed, timestamp, created_at}
    code_shares    read + write: a sync stamps `synced_to_git`, `git_branch`,
                   `git_commit_sha`, `synced_at` and promotes `validated` -> `shared`
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from app import core, db

BRANCHES = "git_branches"
COMMITS = "git_commits"
SHARES = "code_shares"

BIG_LIMIT = 100_000

#: Branch names every provider accepts (the intersection of their real rule sets).
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/]{0,98}$")

#: Syncing onto this branch always conflicts — the deterministic simulation seam.
CONFLICT_BRANCH = "conflict-demo"

#: Share statuses the adapter refuses to push, and the one it promotes on success.
BLOCKED_STATUS = "blocked"
VALIDATED_STATUS = "validated"
SHARED_STATUS = "shared"


# ================================================================ failure paths

class GitSyncError(Exception):
    """Base class for every refusal — each subclass carries its own HTTP status."""

    status = 409
    code = "git_sync_error"

    def __init__(self, message: str, **context):
        super().__init__(message)
        self.message = message
        self.context = context

    def detail(self):
        """What a route hands to HTTPException — a plain message unless overridden."""
        return self.message

    def as_dict(self) -> dict:
        return {"error": self.code, "message": self.message, **self.context}


class InvalidBranchName(GitSyncError):
    status = 422
    code = "invalid_branch_name"


class ShareNotValidated(GitSyncError):
    code = "share_not_validated"


class ShareBlocked(GitSyncError):
    code = "share_blocked"


class MergeConflict(GitSyncError):
    """Both sides changed the same path — the conflict itself travels with the error."""

    code = "merge_conflict"

    def detail(self) -> dict:
        return self.as_dict()


# ================================================================ result shape

@dataclass
class SyncResult:
    """The outcome of one push, whatever provider produced it."""

    synced: bool = False
    provider: str = ""
    branch: str = ""
    commit_sha: str = ""
    short_sha: str = ""
    files: list[str] = field(default_factory=list)
    remote: str = ""
    message: str = ""
    pipeline_triggered: bool = False
    conflicts: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "synced": self.synced,
            "provider": self.provider,
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "short_sha": self.short_sha,
            "files": list(self.files),
            "remote": self.remote,
            "message": self.message,
            "pipeline_triggered": self.pipeline_triggered,
            "conflicts": list(self.conflicts),
        }


# ================================================================ document helpers
# The rows below are the whole "remote": no other state exists.

def _all(collection: str, flt: dict | None = None) -> list[dict]:
    return db.find(collection, flt, limit=BIG_LIMIT)


def _fingerprint(*parts) -> str:
    """sha1 over the ids that produced a value — the only source of "randomness" here."""
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()


def default_branch(project: dict) -> str:
    """The project's default branch: the flagged row, else whatever the project tracks."""
    for row in db.find(BRANCHES, {"project_id": project["id"]}, limit=500):
        if row.get("is_default"):
            return row["name"]
    return project.get("branch") or "main"


def branch_row(project_id: str, name: str) -> dict | None:
    for row in db.find(BRANCHES, {"project_id": project_id}, limit=500):
        if row.get("name") == name:
            return row
    return None


def ensure_branch(project: dict, name: str, *, author_email: str = "") -> dict:
    """The branch row for `name`, created empty on first use."""
    row = branch_row(project["id"], name)
    if row:
        return row
    return db.insert(BRANCHES, {
        "project_id": project["id"], "name": name, "is_default": False,
        "last_commit": "", "last_commit_message": "", "author": author_email,
        "ahead": 0, "behind": 0, "updated_at": core.now()})


def commits_on(project_id: str, branch: str) -> list[dict]:
    """Commits recorded on one branch, newest first."""
    rows = [c for c in _all(COMMITS, {"project_id": project_id})
            if c.get("branch") == branch]
    return sorted(rows, key=lambda c: int(c.get("timestamp") or 0), reverse=True)


def make_commit(project: dict, *, branch: str, message: str, files: list[str],
                author: dict, pushed: bool = False, ts: int | None = None) -> dict:
    """Insert a commit row and roll the branch pointer forward."""
    stamp = ts if ts is not None else core.now()
    seed_text = f"{project['id']}|{branch}|{message}|{'|'.join(files)}|{stamp}|" \
                f"{db.count(COMMITS)}"
    sha = hashlib.sha1(seed_text.encode()).hexdigest()
    commit = db.insert(COMMITS, {
        "project_id": project["id"],
        "sha": sha,
        "short_sha": sha[:7],
        "message": message,
        "author": author.get("name") or author.get("email", "CloudLaunch"),
        "author_email": author.get("email", ""),
        "branch": branch,
        "files": files,
        "pushed": pushed,
        "timestamp": stamp,
        "created_at": core.iso(stamp),
    })
    row = branch_row(project["id"], branch)
    if row:
        db.update(BRANCHES, {"id": row["id"]},
                  {"last_commit": sha[:7], "last_commit_message": message,
                   "author": commit["author"],
                   "ahead": int(row.get("ahead", 0)) + (0 if pushed else 1),
                   "updated_at": stamp})
    else:
        db.insert(BRANCHES, {
            "project_id": project["id"], "name": branch, "is_default": False,
            "last_commit": sha[:7], "last_commit_message": message,
            "author": commit["author"], "ahead": 0 if pushed else 1, "behind": 0,
            "updated_at": stamp})
    return commit


# ================================================================ the provider seam

class GitProvider:
    """One provider's slice of the code-to-cloud flow — GitHub-shaped by default.

    Subclass, relabel and override whatever genuinely differs, then install the instance
    with `set_provider()` to fake a remote in a test. Every method is a pure function of
    the stored rows, so two identical calls always agree.
    """

    key = "github"
    label = "GitHub"
    host = "github.com"
    review_label = "pull request"

    # ------------------------------------------------------------ remote

    def remote_url(self, project: dict) -> str:
        """Where a push lands — the configured repository, else a synthetic origin."""
        return project.get("repo_url") or f"origin/{project.get('name', 'project')}"

    # ------------------------------------------------------------ branches

    def validate_branch_name(self, name: str) -> str:
        """Return the branch name, or refuse it the way the provider's API would."""
        candidate = (name or "").strip()
        if not BRANCH_NAME_RE.match(candidate):
            raise InvalidBranchName("invalid branch name", branch=candidate,
                                    provider=self.key)
        return candidate

    def resolve_branch(self, project: dict, branch: str = "") -> dict:
        """{name, exists, row, ahead, behind} for the branch a sync would target."""
        name = self.validate_branch_name((branch or "").strip()
                                         or default_branch(project))
        row = branch_row(project["id"], name) or {}
        return {
            "name": name,
            "exists": bool(row),
            "row": row,
            "ahead": int(row.get("ahead") or 0),
            "behind": int(row.get("behind") or 0),
        }

    # ------------------------------------------------------------ conflicts

    def detect_conflict(self, project: dict, branch: str, path: str,
                        content: str = "") -> dict | None:
        """The remote side of `path` when the target branch diverged, else None.

        Two deterministic triggers, both readable straight off the stored rows: the branch
        is `behind` the remote AND a commit on it already touched `path`, or the branch is
        the `conflict-demo` simulation branch, which always conflicts.
        """
        target = self.resolve_branch(project, branch)
        divergent = next((c for c in commits_on(project["id"], target["name"])
                          if path in (c.get("files") or [])), None)
        if target["name"] != CONFLICT_BRANCH and not (target["behind"] > 0 and divergent):
            return None
        remote_sha = (divergent or {}).get("sha") or _fingerprint(
            project["id"], target["name"], path, "remote")
        ours = next((line.strip() for line in (content or "").splitlines() if line.strip()),
                    f"the shared snippet for {path}")
        return {
            "path": path,
            "branch": target["name"],
            "reason": "both modified",
            "ours": ours[:120],
            "theirs": (divergent or {}).get("message")
            or f"a remote commit rewrote {path} on {target['name']}",
            "remote_commit": remote_sha[:7],
            "behind": target["behind"] or 1,
            "provider": self.key,
        }

    # ------------------------------------------------------------ push

    def push_snippet(self, project: dict, branch: str, path: str, content: str,
                     message: str, author: dict | None = None) -> dict:
        """Commit `content` at `path` and push it — raises MergeConflict when it cannot."""
        target = self.resolve_branch(project, branch)
        author = author or {}
        conflict = self.detect_conflict(project, target["name"], path, content)
        if conflict:
            raise MergeConflict(
                f"merge conflict on {target['name']}: {path} also changed on the remote "
                f"({conflict['remote_commit']}) — pull the branch and resolve it, or land "
                f"the change through a {self.review_label}",
                branch=target["name"], path=path, conflicts=[conflict],
                provider=self.key)
        ensure_branch(project, target["name"], author_email=author.get("email", ""))
        return make_commit(project, branch=target["name"], message=message, files=[path],
                           author=author, pushed=True)


class GitLabProvider(GitProvider):
    key = "gitlab"
    label = "GitLab"
    host = "gitlab.com"
    review_label = "merge request"


class BitbucketProvider(GitProvider):
    key = "bitbucket"
    label = "Bitbucket"
    host = "bitbucket.org"
    review_label = "pull request"


class GiteaProvider(GitProvider):
    key = "gitea"
    label = "Gitea"
    host = "gitea.com"
    review_label = "pull request"


DEFAULT_PROVIDER = "github"
_BUILTIN = (GitProvider, GitLabProvider, BitbucketProvider, GiteaProvider)

#: The mockable registry — swap an entry (or call `set_provider`) to fake a remote.
PROVIDERS: dict[str, GitProvider] = {cls.key: cls() for cls in _BUILTIN}


def provider_for(project: dict | None) -> GitProvider:
    """The adapter serving a project, chosen by its `provider` field (github by default)."""
    key = str((project or {}).get("provider") or "").strip().lower()
    return PROVIDERS.get(key) or PROVIDERS.get(DEFAULT_PROVIDER) or GitProvider()


def set_provider(provider: GitProvider, key: str = "") -> GitProvider:
    """Install (or replace) one adapter — the seam tests inject a fake through."""
    PROVIDERS[(key or provider.key).strip().lower()] = provider
    return provider


def reset_providers() -> dict[str, GitProvider]:
    """Restore the shipped adapters (undo whatever a test installed)."""
    PROVIDERS.clear()
    PROVIDERS.update({cls.key: cls() for cls in _BUILTIN})
    return PROVIDERS


# ---------------------------------------------------------------- module-level shortcuts
# Callers that only have a project never need to hold on to the adapter itself.

def remote_url(project: dict) -> str:
    return provider_for(project).remote_url(project)


def validate_branch_name(name: str, project: dict | None = None) -> str:
    return provider_for(project).validate_branch_name(name)


def resolve_branch(project: dict, branch: str = "") -> dict:
    return provider_for(project).resolve_branch(project, branch)


def detect_conflict(project: dict, branch: str, path: str,
                    content: str = "") -> dict | None:
    return provider_for(project).detect_conflict(project, branch, path, content)


def push_snippet(project: dict, branch: str, path: str, content: str, message: str,
                 author: dict | None = None) -> dict:
    return provider_for(project).push_snippet(project, branch, path, content, message,
                                              author)


# ================================================================ share sync

def assert_syncable(share: dict) -> None:
    """Refuse anything the validator has not cleared — the gate before any git work."""
    if not share.get("validation_report"):
        raise ShareNotValidated(
            "this share has not been validated yet — run "
            "/api/code-shares/{id}/revalidate before syncing to Git",
            share_id=share.get("id", ""))
    if share.get("status") == BLOCKED_STATUS:
        critical = share.get("validation", {}).get("issue_counts", {}).get("critical", 0)
        raise ShareBlocked(
            f"cannot sync a blocked share — resolve the {critical} critical finding(s) "
            "and revalidate first",
            share_id=share.get("id", ""), critical=critical)


def snippet_path(share: dict) -> str:
    """Where the snippet lands in the repository — its filename, else a shares/ slug."""
    return share.get("filename") or f"shares/{share.get('title', 'snippet')}".replace(
        " ", "-").lower()


def commit_message(share: dict, message: str = "") -> str:
    return (message or "").strip() or \
        f"Add {share.get('title', 'shared snippet')} from CloudLaunch code share"


def mark_synced(share: dict, *, branch: str, commit: dict) -> None:
    """Stamp the share with the commit it landed as (a validated share becomes shared)."""
    status = share.get("status", "draft")
    db.update(SHARES, {"id": share.get("id", "")}, {
        "synced_to_git": True,
        "git_branch": branch,
        "git_commit_sha": commit["sha"],
        "synced_at": core.now(),
        "status": SHARED_STATUS if status == VALIDATED_STATUS else status,
        "updated_at": core.now(),
    })


def sync_share(share: dict, project: dict, *, branch: str = "", message: str = "",
               author: dict | None = None) -> SyncResult:
    """Push one validated share into a branch. Raises `GitSyncError` on every refusal.

    The caller keeps the surrounding bookkeeping (access log, notification, audit) —
    everything between the validation gate and the branch pointer belongs here.
    """
    assert_syncable(share)
    provider = provider_for(project)
    author = author or {}
    target = provider.resolve_branch(project, branch)
    path = snippet_path(share)
    text = commit_message(share, message)
    commit = provider.push_snippet(project, target["name"], path, share.get("code", ""),
                                   text, author)
    mark_synced(share, branch=target["name"], commit=commit)
    return SyncResult(synced=True, provider=provider.key, branch=target["name"],
                      commit_sha=commit["sha"], short_sha=commit["short_sha"],
                      files=[path], remote=provider.remote_url(project), message=text,
                      pipeline_triggered=True)


__all__ = ["BRANCH_NAME_RE", "CONFLICT_BRANCH", "GitSyncError", "InvalidBranchName",
           "ShareNotValidated", "ShareBlocked", "MergeConflict", "SyncResult",
           "GitProvider", "GitLabProvider", "BitbucketProvider", "GiteaProvider",
           "PROVIDERS", "provider_for", "set_provider", "reset_providers", "remote_url",
           "validate_branch_name", "resolve_branch", "detect_conflict", "push_snippet",
           "default_branch", "branch_row", "ensure_branch", "commits_on", "make_commit",
           "assert_syncable", "snippet_path", "commit_message", "mark_synced",
           "sync_share"]
