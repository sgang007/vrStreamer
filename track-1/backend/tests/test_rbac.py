"""Role-based access control — the permission matrix, end to end.

Everything here is built through the REAL API: fixture users are created with
`POST /api/auth/signup` and their project roles are granted with the real member
endpoints, so the tests exercise the actual `core.assert_role` / `core.require_role`
wiring rather than hand-written `project_members` rows.

Coverage
    1. the project-resource matrix (viewer / deployer / admin x 10 actions)
    2. shared code repos by role (+ no snippet leak to unauthorised callers)
    3. deployment-config access by role (read = viewer, write = deployer)
    4. platform-admin and project-admin only operations
    5. unit-level `assert_role` / `require_role` / `rank` behaviour
    6. unauthenticated + garbage-token access to protected endpoints

Notes on two deliberate application behaviours the matrix pins down:
    * `DELETE /api/environments/{id}` needs **admin**, not deployer — app/routes/
      environments.py documents "reads need viewer, writes need editor/deployer,
      deletes need admin".
    * `editor` and `deployer` are the same rank (2), so a deployer clears every
      `editor`-gated endpoint and vice versa.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from app import core

# ---------------------------------------------------------------- constants

PASSWORD = "rbac-pass-123"
RANKS = {"viewer": 1, "deployer": 2, "admin": 3}
ROLES = ("viewer", "deployer", "admin")

# A distinctive string that must never appear in a response to someone without access.
SNIPPET_MARKER = "RBAC-SNIPPET-MARKER-DO-NOT-LEAK"
SNIPPET = f"def add(a, b):\n    return a + b  # {SNIPPET_MARKER}\n"

RUNTIME_ID = "python-3.12"


# ---------------------------------------------------------------- helpers

def _account(client, slug: str) -> dict:
    """Sign a fixture user up through the real endpoint (409-tolerant on re-runs)."""
    email = f"rbac-{slug}@rbac.test"
    response = client.post("/api/auth/signup",
                           json={"email": email, "password": PASSWORD, "name": f"RBAC {slug}"})
    if response.status_code == 409:  # persistent sqlite file — the user already exists
        response = client.post("/api/auth/signin",
                               json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    body = response.json()
    return {
        "slug": slug,
        "email": email,
        "id": body["user"]["id"],
        "token": body["token"],
        "headers": {"Authorization": f"Bearer {body['token']}"},
    }


@pytest.fixture(scope="module")
def actors(client) -> dict:
    """Six real accounts reused by the whole module (roles are granted per project)."""
    return {slug: _account(client, slug)
            for slug in ("owner", "viewer", "deployer", "admin", "target", "outsider")}


@pytest.fixture
def ctx(client, actors) -> dict:
    """A throwaway project owned by `owner`, with one member per role and one environment.

    Function-scoped so every test — including the destructive ones — starts from an
    identical, isolated world and the suite stays order-independent.
    """
    owner = actors["owner"]
    name = f"rbac-{uuid.uuid4().hex[:10]}"
    created = client.post("/api/projects",
                          json={"name": name, "repo_url": "https://github.com/acme/rbac",
                                "branch": "main", "region": "us-east-1",
                                "runtime": RUNTIME_ID},
                          headers=owner["headers"])
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]

    for slug, role in (("viewer", "viewer"), ("deployer", "deployer"),
                       ("admin", "admin"), ("target", "viewer")):
        granted = client.post(f"/api/projects/{project_id}/members",
                              json={"email": actors[slug]["email"], "role": role},
                              headers=owner["headers"])
        assert granted.status_code == 200, granted.text
        assert granted.json()["role"] == role

    env = client.post("/api/environments",
                      json={"project_id": project_id, "name": "staging",
                            "base_runtime_id": RUNTIME_ID},
                      headers=owner["headers"])
    assert env.status_code == 200, env.text

    share = client.post("/api/code-shares",
                        json={"project_id": project_id, "title": "rbac snippet",
                              "language": "python", "filename": "adder.py",
                              "code": SNIPPET, "visibility": "team"},
                        headers=owner["headers"])
    assert share.status_code == 200, share.text

    world = {
        "project_id": project_id,
        "project_name": name,
        "env_id": env.json()["id"],
        "share_id": share.json()["id"],
        "owner": owner,
        "actors": actors,
    }
    yield world

    client.delete(f"/api/code-shares/{world['share_id']}", headers=owner["headers"])
    client.delete(f"/api/environments/{world['env_id']}", headers=owner["headers"])
    client.delete(f"/api/projects/{project_id}", headers=owner["headers"])


def headers_for(ctx: dict, role: str) -> dict:
    return ctx["actors"][role]["headers"]


# ================================================================ 1. project matrix

def _read_project(client, ctx, headers):
    return client.get(f"/api/projects/{ctx['project_id']}", headers=headers)


def _update_project(client, ctx, headers):
    return client.put(f"/api/projects/{ctx['project_id']}",
                      json={"description": "renamed by the matrix test"}, headers=headers)


def _create_environment(client, ctx, headers):
    return client.post("/api/environments",
                       json={"project_id": ctx["project_id"],
                             "name": f"matrix-{uuid.uuid4().hex[:6]}",
                             "base_runtime_id": RUNTIME_ID}, headers=headers)


def _update_environment(client, ctx, headers):
    return client.put(f"/api/environments/{ctx['env_id']}",
                      json={"build_command": "pip install -r requirements.txt",
                            "change_summary": "matrix test"}, headers=headers)


def _delete_environment(client, ctx, headers):
    return client.delete(f"/api/environments/{ctx['env_id']}", headers=headers)


def _create_deployment(client, ctx, headers):
    return client.post("/api/deployments",
                       json={"project_id": ctx["project_id"], "trigger": "manual"},
                       headers=headers)


def _add_member(client, ctx, headers):
    return client.post(f"/api/projects/{ctx['project_id']}/members",
                       json={"email": f"invited-{uuid.uuid4().hex[:8]}@rbac.test",
                             "role": "viewer"}, headers=headers)


def _change_member_role(client, ctx, headers):
    target = ctx["actors"]["target"]["id"]
    return client.put(f"/api/projects/{ctx['project_id']}/members/{target}",
                      json={"role": "deployer"}, headers=headers)


def _remove_member(client, ctx, headers):
    target = ctx["actors"]["target"]["id"]
    return client.delete(f"/api/projects/{ctx['project_id']}/members/{target}",
                         headers=headers)


def _delete_project(client, ctx, headers):
    return client.delete(f"/api/projects/{ctx['project_id']}", headers=headers)


# (action name, callable, minimum role the application requires)
PROJECT_MATRIX = [
    ("read_project", _read_project, "viewer"),
    ("update_project", _update_project, "admin"),
    ("create_environment", _create_environment, "deployer"),
    ("update_environment", _update_environment, "deployer"),
    # documented in app/routes/environments.py: "deletes need admin"
    ("delete_environment", _delete_environment, "admin"),
    ("create_deployment", _create_deployment, "deployer"),
    ("add_member", _add_member, "admin"),
    ("change_member_role", _change_member_role, "admin"),
    ("remove_member", _remove_member, "admin"),
    ("delete_project", _delete_project, "admin"),
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("action,call,minimum",
                         PROJECT_MATRIX, ids=[row[0] for row in PROJECT_MATRIX])
def test_project_role_matrix(client, ctx, role, action, call, minimum):
    """Every project action, for every role: exactly allowed or exactly 403."""
    response = call(client, ctx, headers_for(ctx, role))
    allowed = RANKS[role] >= RANKS[minimum]
    if allowed:
        assert response.status_code == 200, (
            f"{role} should be able to {action}: {response.status_code} {response.text}")
    else:
        assert response.status_code == 403, (
            f"{role} must be refused {action}: {response.status_code} {response.text}")
        # the message names the required role — `editor` and `deployer` are synonyms,
        # so compare by rank rather than by spelling
        detail = response.json()["detail"]
        assert f"({role})" in detail
        required = detail.rsplit("—", 1)[-1].replace("required", "").strip()
        assert core.rank(required) == RANKS[minimum], detail


def test_viewer_is_refused_every_write(client, ctx):
    """The viewer row of the matrix, asserted as a whole rather than per cell."""
    refused = [action for action, call, minimum in PROJECT_MATRIX
               if minimum != "viewer"
               and call(client, ctx, headers_for(ctx, "viewer")).status_code == 403]
    assert refused == [action for action, _c, minimum in PROJECT_MATRIX
                       if minimum != "viewer"]


def test_owner_keeps_admin_rights_without_a_membership_row(client, ctx, actors):
    """The owner is never in `project_members` yet still clears every admin gate."""
    members = client.get(f"/api/projects/{ctx['project_id']}/members",
                         headers=actors["owner"]["headers"]).json()
    owner_rows = [m for m in members if m["user_id"] == actors["owner"]["id"]]
    assert owner_rows and owner_rows[0]["is_owner"] is True
    assert owner_rows[0]["role"] == "admin"
    assert _update_project(client, ctx, actors["owner"]["headers"]).status_code == 200


def test_non_member_gets_403_on_every_project_action(client, ctx, actors):
    outsider = actors["outsider"]["headers"]
    for action, call, _minimum in PROJECT_MATRIX:
        response = call(client, ctx, outsider)
        assert response.status_code == 403, f"{action} leaked to a non-member"
        assert "none" in response.json()["detail"]
    assert ctx["project_name"] not in client.get("/api/projects",
                                                 headers=outsider).text


def test_deployer_can_deploy_but_not_manage_the_team(client, ctx):
    """The headline deployer promise, spelled out."""
    deployer = headers_for(ctx, "deployer")
    assert _create_deployment(client, ctx, deployer).status_code == 200
    assert _update_environment(client, ctx, deployer).status_code == 200
    assert _add_member(client, ctx, deployer).status_code == 403
    assert _change_member_role(client, ctx, deployer).status_code == 403
    assert _remove_member(client, ctx, deployer).status_code == 403
    assert _delete_project(client, ctx, deployer).status_code == 403


def test_role_change_takes_effect_immediately(client, ctx, actors):
    """Promoting a viewer through the real endpoint really grants the new capability."""
    viewer = headers_for(ctx, "viewer")
    assert _create_deployment(client, ctx, viewer).status_code == 403
    promoted = client.put(
        f"/api/projects/{ctx['project_id']}/members/{actors['viewer']['id']}",
        json={"role": "deployer"}, headers=actors["owner"]["headers"])
    assert promoted.status_code == 200
    assert _create_deployment(client, ctx, viewer).status_code == 200
    demoted = client.put(
        f"/api/projects/{ctx['project_id']}/members/{actors['viewer']['id']}",
        json={"role": "viewer"}, headers=actors["owner"]["headers"])
    assert demoted.status_code == 200
    assert _create_deployment(client, ctx, viewer).status_code == 403


def test_removed_member_loses_access(client, ctx, actors):
    viewer = headers_for(ctx, "viewer")
    assert _read_project(client, ctx, viewer).status_code == 200
    removed = client.delete(
        f"/api/projects/{ctx['project_id']}/members/{actors['viewer']['id']}",
        headers=actors["owner"]["headers"])
    assert removed.status_code == 200
    assert _read_project(client, ctx, viewer).status_code == 403


# ================================================================ 2. shared code repos

@pytest.mark.parametrize("role,can_edit", [("viewer", False), ("deployer", True),
                                           ("admin", True)])
def test_code_share_mutation_by_role(client, ctx, role, can_edit):
    """Project viewers may read a share; editor rank (deployer) and up may mutate it."""
    headers = headers_for(ctx, role)
    read = client.get(f"/api/code-shares/{ctx['share_id']}", headers=headers)
    assert read.status_code == 200
    assert read.json()["code"] == SNIPPET

    edit = client.put(f"/api/code-shares/{ctx['share_id']}",
                      json={"description": f"edited by {role}"}, headers=headers)
    revalidate = client.post(f"/api/code-shares/{ctx['share_id']}/revalidate",
                             headers=headers)
    if can_edit:
        assert edit.status_code == 200, edit.text
        assert edit.json()["description"] == f"edited by {role}"
        assert revalidate.status_code == 200
    else:
        assert edit.status_code == 403
        assert "editor required" in edit.json()["detail"]
        assert revalidate.status_code == 403


@pytest.mark.parametrize("role,can_delete", [("viewer", False), ("deployer", False),
                                             ("admin", True)])
def test_code_share_delete_requires_share_admin(client, ctx, role, can_delete):
    response = client.delete(f"/api/code-shares/{ctx['share_id']}",
                             headers=headers_for(ctx, role))
    assert response.status_code == (200 if can_delete else 403)


@pytest.mark.parametrize("role,can_assign", [("viewer", False), ("deployer", False),
                                             ("admin", True)])
def test_share_assign_roles_requires_share_admin(client, ctx, actors, role, can_assign):
    response = client.post("/api/share/assign-roles",
                           json={"share_id": ctx["share_id"],
                                 "recipients": [{"email": actors["outsider"]["email"],
                                                 "role": "viewer"}]},
                           headers=headers_for(ctx, role))
    assert response.status_code == (200 if can_assign else 403)


def test_unauthorised_user_never_sees_the_snippet_body(client, ctx, actors):
    """A non-member gets 403 (existing share) or 404 (unknown id) — never the code."""
    outsider = actors["outsider"]["headers"]
    for path in (f"/api/code-shares/{ctx['share_id']}",
                 f"/api/code-shares/{ctx['share_id']}/validation",
                 f"/api/shared-code/{ctx['share_id']}/audit",
                 f"/api/code-shares/{ctx['share_id']}/permissions"):
        response = client.get(path, headers=outsider)
        assert response.status_code == 403, f"{path} -> {response.status_code}"
        assert SNIPPET_MARKER not in response.text

    mutations = (
        client.put(f"/api/code-shares/{ctx['share_id']}", json={"description": "x"},
                   headers=outsider),
        client.delete(f"/api/code-shares/{ctx['share_id']}", headers=outsider),
        client.post("/api/share/assign-roles",
                    json={"share_id": ctx["share_id"],
                          "recipients": [{"email": actors["outsider"]["email"],
                                          "role": "admin"}]}, headers=outsider),
    )
    for response in mutations:
        assert response.status_code == 403
        assert SNIPPET_MARKER not in response.text

    listing = client.get("/api/code-shares", headers=outsider)
    assert listing.status_code == 200
    assert SNIPPET_MARKER not in listing.text
    assert all(s["id"] != ctx["share_id"] for s in listing.json())

    unknown = client.get(f"/api/code-shares/does-not-exist-{uuid.uuid4().hex}",
                         headers=outsider)
    assert unknown.status_code == 404
    assert SNIPPET_MARKER not in unknown.text


def test_share_recipient_role_is_independent_of_the_project_role(client, ctx, actors):
    """An explicit share grant lets a non-member read exactly that share, nothing more."""
    outsider = actors["outsider"]
    granted = client.post("/api/share/assign-roles",
                          json={"share_id": ctx["share_id"],
                                "recipients": [{"email": outsider["email"],
                                                "role": "editor"}]},
                          headers=actors["owner"]["headers"])
    assert granted.status_code == 200

    read = client.get(f"/api/code-shares/{ctx['share_id']}", headers=outsider["headers"])
    assert read.status_code == 200
    assert read.json()["role"] == "editor"
    assert client.put(f"/api/code-shares/{ctx['share_id']}",
                      json={"description": "recipient edit"},
                      headers=outsider["headers"]).status_code == 200
    # the share grant must NOT bleed into the project itself
    assert _read_project(client, ctx, outsider["headers"]).status_code == 403
    assert client.delete(f"/api/code-shares/{ctx['share_id']}",
                         headers=outsider["headers"]).status_code == 403


def test_creating_a_share_requires_editor_on_the_project(client, ctx, actors):
    for role, expected in (("viewer", 403), ("deployer", 200), ("admin", 200)):
        response = client.post("/api/code-shares",
                               json={"project_id": ctx["project_id"],
                                     "title": f"share by {role}", "language": "python",
                                     "filename": "x.py", "code": SNIPPET},
                               headers=headers_for(ctx, role))
        assert response.status_code == expected, response.text
        if expected == 200:
            client.delete(f"/api/code-shares/{response.json()['id']}",
                          headers=actors["owner"]["headers"])
    outsider = client.post("/api/code-shares",
                           json={"project_id": ctx["project_id"], "title": "sneaky",
                                 "language": "python", "filename": "x.py",
                                 "code": SNIPPET},
                           headers=actors["outsider"]["headers"])
    assert outsider.status_code == 403


# ================================================================ 3. deployment config

@pytest.mark.parametrize("role,can_write", [("viewer", False), ("deployer", True),
                                            ("admin", True)])
def test_environment_config_read_is_viewer_write_is_deployer(client, ctx, role, can_write):
    headers = headers_for(ctx, role)
    read = client.get(f"/api/environments/{ctx['env_id']}/config", headers=headers)
    assert read.status_code == 200, "reading deployment config is a viewer capability"
    assert "files" in read.json() and "drift" in read.json()

    write = client.put(f"/api/environments/{ctx['env_id']}/config",
                       json={"path": "Dockerfile",
                             "content": "FROM python:3.12-slim\nUSER app\nCMD [\"true\"]\n"},
                       headers=headers)
    imported = client.post(f"/api/environments/{ctx['env_id']}/config/import",
                           json={"paths": ["Dockerfile"], "apply": False}, headers=headers)
    sync = client.post(f"/api/environments/{ctx['env_id']}/sync-env", headers=headers)
    if can_write:
        assert write.status_code == 200, write.text
        assert imported.status_code == 200, imported.text
        assert sync.status_code == 200, sync.text
    else:
        for response in (write, imported, sync):
            assert response.status_code == 403
            assert "editor required" in response.json()["detail"]


@pytest.mark.parametrize("role", ROLES)
def test_validate_deployment_config_needs_viewer_on_the_project(client, ctx, role):
    response = client.post("/api/deployments/validate-config",
                           json={"project_id": ctx["project_id"],
                                 "content": "name: rbac\nruntime: python-3.12\n",
                                 "format": "yaml"}, headers=headers_for(ctx, role))
    assert response.status_code == 200


def test_validate_deployment_config_rejects_non_members(client, ctx, actors):
    response = client.post("/api/deployments/validate-config",
                           json={"project_id": ctx["project_id"], "content": "name: rbac\n",
                                 "format": "yaml"},
                           headers=actors["outsider"]["headers"])
    assert response.status_code == 403


@pytest.mark.parametrize("role,can_write", [("viewer", False), ("deployer", True),
                                            ("admin", True)])
def test_git_surface_follows_the_same_read_write_split(client, ctx, role, can_write):
    headers = headers_for(ctx, role)
    assert client.get(f"/api/git/status?project_id={ctx['project_id']}",
                      headers=headers).status_code == 200
    assert client.get(f"/api/git/branches?project_id={ctx['project_id']}",
                      headers=headers).status_code == 200

    created = client.post("/api/git/branches",
                          json={"project_id": ctx["project_id"],
                                "name": f"feature/{uuid.uuid4().hex[:8]}"}, headers=headers)
    credential = client.post("/api/git/credentials",
                             json={"project_id": ctx["project_id"], "provider": "github",
                                   "username": f"rbac-{role}", "token": "ghp_" + "a" * 20},
                             headers=headers)
    assert created.status_code == (200 if can_write else 403)
    assert credential.status_code == (200 if can_write else 403)


# ================================================================ 4. admin-only surface

PLATFORM_ADMIN_ENDPOINTS = [
    ("GET", "/api/auth/logs", None),
    ("GET", "/api/auth-logs", None),
    ("GET", "/api/analytics/system-health", None),
    ("GET", "/api/chat/moderation/flags", None),
    ("PUT", "/api/sla/thresholds/sla-uptime", {"enabled": True}),
    ("POST", "/api/plugins", {"name": "rbac probe", "type": "webhook",
                              "config_schema": {"fields": [{"key": "url", "type": "text"}]}}),
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("method,path,body", PLATFORM_ADMIN_ENDPOINTS,
                         ids=[f"{m}-{p}" for m, p, _b in PLATFORM_ADMIN_ENDPOINTS])
def test_platform_admin_endpoints_reject_project_roles(client, ctx, role, method, path,
                                                       body):
    """A project admin is NOT a platform admin — these must still 403."""
    response = client.request(method, path, json=body, headers=headers_for(ctx, role))
    assert response.status_code == 403, f"{method} {path} -> {response.status_code}"
    assert "admin" in response.json()["detail"].lower()


def test_platform_admin_endpoints_accept_the_demo_platform_admin(client, demo_headers):
    for path in ("/api/auth/logs", "/api/auth-logs", "/api/analytics/system-health",
                 "/api/chat/moderation/flags"):
        assert client.get(path, headers=demo_headers).status_code == 200, path


@pytest.mark.parametrize("role", ROLES)
def test_project_admin_only_operations(client, ctx, actors, role):
    """Member management + project deletion are gated on project admin, not deployer."""
    headers = headers_for(ctx, role)
    listing = client.get(f"/api/projects/{ctx['project_id']}/members", headers=headers)
    assert listing.status_code == 200, "every member may read the roster"

    add = _add_member(client, ctx, headers)
    change = _change_member_role(client, ctx, headers)
    remove = _remove_member(client, ctx, headers)
    if role == "admin":
        assert [add.status_code, change.status_code, remove.status_code] == [200, 200, 200]
    else:
        assert [add.status_code, change.status_code, remove.status_code] == [403, 403, 403]


def test_a_project_must_keep_at_least_one_admin(client, ctx, actors):
    """Admin gating is enforced *and* the last admin cannot be demoted away."""
    admin_id = actors["admin"]["id"]
    # the owner also counts as an admin, so demoting the admin member is allowed here
    assert client.put(f"/api/projects/{ctx['project_id']}/members/{admin_id}",
                      json={"role": "viewer"},
                      headers=actors["owner"]["headers"]).status_code == 200
    # ... and the demoted member immediately loses admin powers
    assert _add_member(client, ctx, actors["admin"]["headers"]).status_code == 403
    # the owner can never be demoted or removed
    owner_id = actors["owner"]["id"]
    assert client.put(f"/api/projects/{ctx['project_id']}/members/{owner_id}",
                      json={"role": "viewer"},
                      headers=actors["owner"]["headers"]).status_code == 400
    assert client.delete(f"/api/projects/{ctx['project_id']}/members/{owner_id}",
                         headers=actors["owner"]["headers"]).status_code == 400


# ================================================================ 5. the primitive

@pytest.fixture(scope="module")
def raw_users(client, actors) -> dict:
    """The stored user documents, as `assert_role` receives them."""
    return {slug: client.get("/api/auth/me", headers=actor["headers"]).json()
            for slug, actor in actors.items()}


def test_rank_ordering_and_synonyms():
    assert core.rank("viewer") == 1
    assert core.rank("deployer") == core.rank("editor") == 2
    assert core.rank("admin") == core.rank("owner") == 3
    assert core.rank("viewer") < core.rank("deployer") < core.rank("admin")
    assert core.rank(None) == core.rank("") == core.rank("bogus-role") == 0
    assert core.ROLE_RANK["deployer"] == core.ROLE_RANK["editor"]


def test_assert_role_unknown_project_is_404_not_403(ctx, raw_users):
    with pytest.raises(HTTPException) as excinfo:
        core.assert_role(raw_users["outsider"], f"no-such-project-{uuid.uuid4().hex}",
                         "viewer")
    assert excinfo.value.status_code == 404
    assert "project not found" in str(excinfo.value.detail)


def test_assert_role_missing_project_beats_the_permission_check(ctx, raw_users):
    """Even an admin-level requirement reports 404 first — no project existence oracle."""
    with pytest.raises(HTTPException) as excinfo:
        core.assert_role(raw_users["viewer"], "definitely-not-a-project", "admin")
    assert excinfo.value.status_code == 404


def test_owner_always_resolves_to_admin(ctx, raw_users):
    project_id = ctx["project_id"]
    assert core.role_for(raw_users["owner"]["id"], project_id) == "admin"
    assert core.assert_role(raw_users["owner"], project_id, "admin") == "admin"
    assert core.assert_role(raw_users["owner"], project_id, "viewer") == "admin"


def test_user_without_a_membership_gets_403(ctx, raw_users):
    project_id = ctx["project_id"]
    assert core.role_for(raw_users["outsider"]["id"], project_id) is None
    with pytest.raises(HTTPException) as excinfo:
        core.assert_role(raw_users["outsider"], project_id, "viewer")
    assert excinfo.value.status_code == 403
    assert "(none)" in str(excinfo.value.detail)


@pytest.mark.parametrize("slug,expected", [("viewer", "viewer"), ("deployer", "deployer"),
                                           ("admin", "admin")])
def test_role_for_reflects_the_granted_membership(ctx, raw_users, slug, expected):
    assert core.role_for(raw_users[slug]["id"], ctx["project_id"]) == expected


@pytest.mark.parametrize("slug,minimum,allowed", [
    ("viewer", "viewer", True), ("viewer", "deployer", False), ("viewer", "admin", False),
    ("deployer", "viewer", True), ("deployer", "editor", True),
    ("deployer", "deployer", True), ("deployer", "admin", False),
    ("admin", "viewer", True), ("admin", "deployer", True), ("admin", "admin", True),
])
def test_assert_role_matrix(ctx, raw_users, slug, minimum, allowed):
    if allowed:
        assert core.rank(core.assert_role(raw_users[slug], ctx["project_id"], minimum)) \
            >= core.rank(minimum)
    else:
        with pytest.raises(HTTPException) as excinfo:
            core.assert_role(raw_users[slug], ctx["project_id"], minimum)
        assert excinfo.value.status_code == 403


def test_require_role_dependency_mirrors_assert_role(ctx, raw_users):
    dependency = core.require_role("admin")
    assert dependency(project_id=ctx["project_id"], user=raw_users["admin"]) \
        == raw_users["admin"]
    with pytest.raises(HTTPException) as forbidden:
        dependency(project_id=ctx["project_id"], user=raw_users["deployer"])
    assert forbidden.value.status_code == 403
    with pytest.raises(HTTPException) as missing:
        dependency(project_id="nope-nope-nope", user=raw_users["admin"])
    assert missing.value.status_code == 404


def test_platform_admin_falls_back_to_admin_without_a_membership(ctx, demo_user):
    assert core.is_platform_admin(demo_user) is True
    assert core.role_for(demo_user["id"], ctx["project_id"]) is None
    assert core.assert_role(demo_user, ctx["project_id"], "admin") == "admin"
    assert core.is_platform_admin({"id": "x", "email": "x@y.z"}) is False


def test_visible_projects_is_scoped_to_membership(ctx, raw_users):
    project_id = ctx["project_id"]
    assert project_id in {p["id"] for p in core.visible_projects(raw_users["owner"])}
    assert project_id in {p["id"] for p in core.visible_projects(raw_users["viewer"])}
    assert project_id not in {p["id"] for p in core.visible_projects(raw_users["outsider"])}


# ================================================================ 6. unauthenticated

PROTECTED_ENDPOINTS = [
    ("GET", "/api/auth/me", None),
    ("GET", "/api/projects", None),
    ("POST", "/api/projects", {"name": "anon project"}),
    ("GET", "/api/environments", None),
    ("POST", "/api/environments", {"project_id": "x", "name": "anon"}),
    ("POST", "/api/deployments", {"project_id": "x"}),
    ("GET", "/api/code-shares", None),
    ("POST", "/api/share/assign-roles", {"share_id": "x", "recipients": []}),
    ("GET", "/api/deployments", None),
    ("GET", "/api/auth/api-keys", None),
]


@pytest.mark.parametrize("method,path,body", PROTECTED_ENDPOINTS,
                         ids=[f"{m}-{p}" for m, p, _b in PROTECTED_ENDPOINTS])
def test_protected_endpoints_require_a_bearer_token(client, method, path, body):
    response = client.request(method, path, json=body)
    assert response.status_code == 401, f"{method} {path} -> {response.status_code}"
    assert response.json()["detail"] == "missing bearer token"


@pytest.mark.parametrize("method,path,body", PROTECTED_ENDPOINTS,
                         ids=[f"{m}-{p}" for m, p, _b in PROTECTED_ENDPOINTS])
@pytest.mark.parametrize("token", ["garbage", "Bearer", "a.b.c", ""])
def test_protected_endpoints_reject_invalid_tokens(client, method, path, body, token):
    response = client.request(method, path, json=body,
                              headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401, f"{method} {path} -> {response.status_code}"
    assert response.json()["detail"] == "invalid or expired token"


def test_project_scoped_endpoints_are_unauthenticated_before_they_are_unauthorised(
        client, ctx):
    """No token must never leak project existence: 401 before any 403/404 decision."""
    project_id = ctx["project_id"]
    for method, path, body in (
            ("GET", f"/api/projects/{project_id}", None),
            ("PUT", f"/api/projects/{project_id}", {"name": "anon"}),
            ("DELETE", f"/api/projects/{project_id}", None),
            ("GET", f"/api/projects/{project_id}/members", None),
            ("POST", f"/api/projects/{project_id}/members",
             {"email": "anon@rbac.test", "role": "admin"}),
            ("GET", f"/api/environments/{ctx['env_id']}", None),
            ("GET", f"/api/code-shares/{ctx['share_id']}", None)):
        assert client.request(method, path, json=body).status_code == 401
        assert client.request(method, path, json=body,
                              headers={"Authorization": "Bearer nonsense"}
                              ).status_code == 401


def test_a_malformed_authorization_header_is_not_a_bearer_token(client):
    for header in ("Basic dXNlcjpwYXNz", "token abc", "Bearer", ""):
        response = client.get("/api/auth/me", headers={"Authorization": header})
        assert response.status_code == 401
