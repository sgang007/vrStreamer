"""Environment + environment-version types.

These match the documents `app.routes.environments` already writes (see its module
docstring): `environments`, `environment_versions` and `environment_git_links`. Shared here
so other modules can type the payloads without importing the router.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

ENVIRONMENTS = "environments"
ENVIRONMENT_VERSIONS = "environment_versions"
ENVIRONMENT_GIT_LINKS = "environment_git_links"

CONFIG_STATUSES = ("valid", "warning", "invalid", "unknown")
ENVIRONMENT_STATUSES = ("draft", "ready", "provisioning", "active", "archived")


class EnvVar(BaseModel):
    """One environment variable. Secret values are masked for viewers by the router."""

    key: str = ""
    value: str = ""
    secret: bool = False


class Library(BaseModel):
    """A pinned dependency inside a runtime environment."""

    name: str = ""
    version: str = ""
    source: str = ""


class EnvironmentVersion(BaseModel):
    """An immutable snapshot of an environment (collection: environment_versions).

    Versions carry the git coordinates they were cut from (`git_branch`,
    `git_commit_hash`) plus the custom overrides applied on top of the base runtime
    (`libraries`, `env_vars`, `build_command`, `start_command`, `dockerfile`).
    """

    id: str = ""
    environment_id: str = ""
    project_id: str = ""
    version_number: int = 1
    label: str = ""
    base_runtime_id: str = ""
    runtime_label: str = ""
    libraries: list[dict] = Field(default_factory=list)
    env_vars: list[dict] = Field(default_factory=list)
    build_command: str = ""
    start_command: str = ""
    dockerfile: str = ""
    change_summary: str = ""
    git_branch: str = ""
    git_commit_hash: str = ""
    rolled_back_from: str = ""
    created_at: int = 0
    created_by: str = ""
    created_by_email: str = ""
    is_current: bool = False

    @property
    def custom_overrides(self) -> dict:
        """The non-base half of the snapshot — what this version changes on top of the runtime."""
        return {
            "libraries": self.libraries,
            "env_vars": self.env_vars,
            "build_command": self.build_command,
            "start_command": self.start_command,
            "dockerfile": self.dockerfile,
        }


class Environment(BaseModel):
    """A project's runtime environment (collection: environments)."""

    id: str = ""
    project_id: str = ""
    name: str = ""
    base_runtime_id: str = ""
    runtime_label: str = ""
    template_id: str = ""
    service_type: str = ""
    libraries: list[dict] = Field(default_factory=list)
    env_vars: list[dict] = Field(default_factory=list)
    build_command: str = ""
    start_command: str = ""
    dockerfile: str = ""
    status: str = "ready"
    config_status: str = "unknown"
    current_version_id: str = ""
    version_number: int = 1
    git_branch: str = ""
    git_commit_hash: str = ""
    last_synced_at: int = 0
    created_at: int = 0
    updated_at: int = 0
    created_by: str = ""


class EnvironmentGitLink(BaseModel):
    """Ties an environment version to the commit it was built from."""

    id: str = ""
    environment_id: str = ""
    version_id: str = ""
    project_id: str = ""
    git_branch: str = ""
    git_commit_hash: str = ""
    linked_by: str = ""
    linked_at: int = 0
