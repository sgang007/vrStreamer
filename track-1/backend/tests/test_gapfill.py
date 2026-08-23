"""Coverage for the four gap-fill features.

1. POST /api/deployments/validate-config + the deployment_actions monitoring stream
2. POST /api/ai/suggest — the tutor's code-review surface
3. GET /api/runtimes/versions and the custom-runtime CRUD + history
4. WebSocket /ws/chat/{channel_id}
"""

import json

import pytest

# ---------------------------------------------------------------- fixtures

BAD_CONFIG = """\
name: aurora-api
region: us-east-1
runtime: python-3.12
build: pip install -r requirements.txt
start: uvicorn app.main:app --host 0.0.0.0 --port $PORT
image: cloudlaunch/python:latest
database_password: s3cr3t-live-value-9182
env:
  LOG_LEVEL: info
  DSN_TARGET: ${SENTRY_DSN}
"""

GOOD_CONFIG = """\
name: aurora-api
region: us-east-1
runtime: python-3.12
build: pip install -r requirements.txt
start: uvicorn app.main:app --host 0.0.0.0 --port $PORT
image: cloudlaunch/python:3.12-slim
healthcheck:
  path: /healthz
  interval_seconds: 30
resources:
  cpu: 0.5
  memory: 512Mi
dockerignore:
  - .git
env:
  LOG_LEVEL: info
"""

DOCKERFILE = """\
FROM python:latest
COPY . .
RUN pip install fastapi uvicorn
ENV STRIPE_API_KEY=sk_live_51H9a8b7c6d5e4f3g2h
CMD ["python", "main.py"]
"""


@pytest.fixture(scope="module")
def channel_id(client) -> str:
    channels = client.get("/api/chat/channels").json()
    assert channels, "chat channels must be seeded"
    return channels[0]["id"]


@pytest.fixture(scope="module")
def demo_token(client) -> str:
    return client.post("/api/auth/demo").json()["token"]


# ================================================================ 1. validate-config

def test_validate_config_flags_every_rule(client, demo_headers, project_id):
    r = client.post("/api/deployments/validate-config",
                    json={"content": BAD_CONFIG, "format": "yaml", "project_id": project_id},
                    headers=demo_headers)
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["valid"] is False
    assert body["format"] == "yaml"
    assert body["parsed"]["runtime"] == "python-3.12"
    assert 0 <= body["score"] < 100

    codes = {f["code"] for f in body["errors"] + body["warnings"] + body["suggestions"]}
    assert "undeclared_env_var" in codes      # ${SENTRY_DSN} referenced, never declared
    assert "hardcoded_secret" in codes        # database_password: literal
    assert "latest_image_tag" in codes
    assert "missing_healthcheck" in codes
    assert "missing_resource_limits" in codes

    for finding in body["errors"] + body["warnings"] + body["suggestions"]:
        assert set(finding) == {"line", "severity", "code", "message", "suggestion"}
        assert finding["suggestion"].strip(), "every finding needs a concrete fix"
        assert isinstance(finding["line"], int)

    env_error = next(f for f in body["errors"] if f["code"] == "undeclared_env_var")
    assert env_error["line"] == 10          # the ${SENTRY_DSN} line, 1-based


def test_validate_config_missing_required_keys(client, demo_headers):
    r = client.post("/api/deployments/validate-config",
                    json={"content": "name: orphan\n", "format": "auto"},
                    headers=demo_headers)
    body = r.json()
    missing = {f["message"] for f in body["errors"] if f["code"] == "missing_required_key"}
    assert len(missing) == 3                # runtime, build, start
    assert any("`runtime`" in m for m in missing)
    assert body["valid"] is False


def test_validate_config_reports_syntax_error_line(client, demo_headers):
    broken = "runtime: python-3.12\n  build: oops\nstart: x\n"
    body = client.post("/api/deployments/validate-config",
                       json={"content": broken}, headers=demo_headers).json()
    assert body["valid"] is False
    assert body["parsed"] is None
    assert len(body["errors"]) == 1
    assert body["errors"][0]["code"] == "syntax_error"
    assert body["errors"][0]["line"] >= 1


def test_validate_config_json_format(client, demo_headers):
    payload = json.dumps({"name": "x", "region": "eu-west-1", "runtime": "node-20",
                          "build": "npm ci", "start": "node server.js --port $PORT",
                          "healthcheck": {"path": "/healthz"},
                          "resources": {"cpu": 0.5, "memory": "512Mi"},
                          "dockerignore": [".git"],
                          "env": {"LOG_LEVEL": "info"}})
    body = client.post("/api/deployments/validate-config",
                       json={"content": payload, "format": "json"},
                       headers=demo_headers).json()
    assert body["format"] == "json"
    assert body["valid"] is True
    assert body["errors"] == []
    assert body["score"] == 100

    bad = client.post("/api/deployments/validate-config",
                      json={"content": '{"runtime": "node-20",}', "format": "json"},
                      headers=demo_headers).json()
    assert bad["errors"][0]["code"] == "syntax_error"
    assert bad["errors"][0]["line"] >= 1


def test_validate_config_clean_yaml_scores_full_marks(client, demo_headers):
    body = client.post("/api/deployments/validate-config",
                       json={"content": GOOD_CONFIG}, headers=demo_headers).json()
    assert body["valid"] is True
    assert body["errors"] == []
    assert body["warnings"] == []
    assert body["score"] == 100


def test_validate_config_rejects_unknown_format(client, demo_headers):
    r = client.post("/api/deployments/validate-config",
                    json={"content": "runtime: x", "format": "toml"}, headers=demo_headers)
    assert r.status_code == 422


def test_validate_config_requires_auth(client):
    assert client.post("/api/deployments/validate-config",
                       json={"content": "runtime: x"}).status_code == 401


# ================================================================ 1b. action monitoring

def test_actions_roundtrip_and_filters(client, demo_headers, project_id):
    created = client.post("/api/deployments/actions",
                          json={"action": "opened_log_panel", "project_id": project_id,
                                "context": "logs", "target": "error-filter",
                                "metadata": {"level": "error"}},
                          headers=demo_headers)
    assert created.status_code == 200, created.text
    row = created.json()
    for key in ("id", "user_id", "project_id", "deployment_id", "action", "context",
                "target", "metadata", "timestamp"):
        assert key in row
    assert row["action"] == "opened_log_panel"
    assert row["metadata"] == {"level": "error"}

    listing = client.get("/api/deployments/actions",
                         params={"project_id": project_id, "action": "opened_log_panel"},
                         headers=demo_headers).json()
    assert listing["total"] >= 1
    assert all(a["action"] == "opened_log_panel" for a in listing["items"])
    assert {"items", "total", "page", "page_size", "pages"} <= set(listing)

    stamps = [a["timestamp"] for a in listing["items"]]
    assert stamps == sorted(stamps, reverse=True), "newest first"


def test_validate_config_records_a_config_validated_action(client, demo_headers, project_id):
    before = client.get("/api/deployments/actions",
                        params={"project_id": project_id, "action": "config_validated"},
                        headers=demo_headers).json()["total"]
    client.post("/api/deployments/validate-config",
                json={"content": GOOD_CONFIG, "project_id": project_id},
                headers=demo_headers)
    after = client.get("/api/deployments/actions",
                       params={"project_id": project_id, "action": "config_validated"},
                       headers=demo_headers).json()
    assert after["total"] == before + 1
    newest = after["items"][0]
    assert newest["context"] == "deployment_config"
    assert newest["metadata"]["valid"] is True
    assert newest["metadata"]["score"] == 100


def test_actions_route_is_not_shadowed_by_the_id_route(client, demo_headers):
    """GET /api/deployments/actions must not be matched as /api/deployments/{id}."""
    r = client.get("/api/deployments/actions", headers=demo_headers)
    assert r.status_code == 200
    assert "items" in r.json()
    assert client.get("/api/deployments/does-not-exist",
                      headers=demo_headers).status_code == 404


# ================================================================ 2. /api/ai/suggest

def test_ai_suggest_reviews_a_dockerfile(client, demo_headers, project_id):
    r = client.post("/api/ai/suggest",
                    json={"content": DOCKERFILE, "language": "dockerfile",
                          "context": "deployment_config", "project_id": project_id,
                          "error_text": "the build failed with exit code 1"},
                    headers=demo_headers)
    assert r.status_code == 200, r.text
    body = r.json()

    assert set(body) >= {"suggestions", "summary", "corrective_actions", "sources"}
    codes = {s["code"] for s in body["suggestions"]}
    assert {"missing-expose", "runs-as-root", "unpinned-pip-install", "latest-tag",
            "missing-dockerignore", "hardcoded-secret",
            "missing-healthcheck"} <= codes

    for suggestion in body["suggestions"]:
        assert {"id", "line", "severity", "title", "explanation", "current", "proposed",
                "confidence", "category"} <= set(suggestion)
        assert len(suggestion["explanation"]) > 60, "every suggestion must teach"
        assert 0 < suggestion["confidence"] <= 1
        assert suggestion["severity"] in ("critical", "warning", "info")

    assert body["suggestions"][0]["severity"] == "critical", "worst first"
    assert body["corrective_actions"], "the tutor must offer something to do"
    assert all("label" in a and "description" in a for a in body["corrective_actions"])
    assert body["sources"], "answers are backed by doc slugs"
    assert all(isinstance(s, str) for s in body["sources"])
    assert body["summary"]


def test_ai_suggest_flags_npm_install_and_unguarded_deploy(client, demo_headers):
    js = ("const cloudlaunch = require('cloudlaunch');\n"
          "// build step: npm install --production\n"
          "await cloudlaunch.deploy({ project: 'aurora' });\n")
    body = client.post("/api/ai/suggest", json={"content": js, "language": "javascript"},
                       headers=demo_headers).json()
    codes = {s["code"] for s in body["suggestions"]}
    assert "npm-install-not-ci" in codes
    assert "unhandled-deploy-call" in codes
    npm = next(s for s in body["suggestions"] if s["code"] == "npm-install-not-ci")
    assert "npm ci" in npm["proposed"]


def test_ai_suggest_is_quiet_on_clean_code(client, demo_headers):
    clean = ("FROM python:3.12-slim\n"
             "RUN adduser --system appuser\n"
             "USER appuser\n"
             "COPY requirements.txt .\n"
             "RUN pip install --no-cache-dir -r requirements.txt\n"
             "EXPOSE 8080\n"
             "HEALTHCHECK CMD curl -f http://localhost:8080/healthz || exit 1\n"
             'CMD ["python", "main.py"]\n')
    body = client.post("/api/ai/suggest", json={"content": clean, "language": "dockerfile"},
                       headers=demo_headers).json()
    assert body["suggestions"] == []
    assert "nothing to flag" in body["summary"]


def test_ai_suggest_detects_language_and_validates_input(client, demo_headers):
    body = client.post("/api/ai/suggest",
                       json={"content": "DATABASE_PASSWORD=prod-postgres-9182aa\n"},
                       headers=demo_headers).json()
    assert body["language"] == "env"
    assert any(s["code"] == "hardcoded-secret" for s in body["suggestions"])
    assert client.post("/api/ai/suggest", json={"content": "   "},
                       headers=demo_headers).status_code == 422


def test_ai_suggest_feeds_engagement_metrics(client, demo_headers):
    before = client.get("/api/tutor/engagement", headers=demo_headers).json()["interactions"]
    client.post("/api/ai/suggest", json={"content": DOCKERFILE}, headers=demo_headers)
    after = client.get("/api/tutor/engagement", headers=demo_headers).json()["interactions"]
    assert after == before + 1


# ================================================================ 3. runtime versions

def test_runtime_versions_listing_and_filters(client):
    body = client.get("/api/runtimes/versions").json()
    assert body["total"] > 0
    for row in body["items"]:
        assert {"id", "base_runtime_id", "version_number", "libraries", "changelog",
                "released_at", "is_latest", "created_at"} <= set(row)

    released = [r["released_at"] for r in body["items"]]
    assert released == sorted(released, reverse=True), "newest first"

    scoped = client.get("/api/runtimes/versions",
                        params={"base_runtime_id": "python-3.12"}).json()
    assert scoped["total"] >= 1
    assert {r["base_runtime_id"] for r in scoped["items"]} == {"python-3.12"}
    assert sum(1 for r in scoped["items"] if r["is_latest"]) == 1

    by_language = client.get("/api/runtimes/versions", params={"language": "node"}).json()
    assert by_language["total"] >= 1
    assert {r["language"] for r in by_language["items"]} == {"node"}


def test_runtimes_catalogue_is_not_shadowed(client):
    """/api/runtimes/versions and /api/runtimes/custom must not be eaten by a param route."""
    catalogue = client.get("/api/runtimes").json()
    assert isinstance(catalogue, list) and catalogue
    assert client.get("/api/runtimes/versions").json()["total"] > 0


def test_custom_runtime_lifecycle_and_history(client, demo_headers, project_id):
    version = client.get("/api/runtimes/versions",
                         params={"base_runtime_id": "python-3.12"}).json()["items"][0]

    created = client.post("/api/runtimes/custom",
                          json={"project_id": project_id, "name": "aurora-ml",
                                "base_version_id": version["id"],
                                "custom_libraries": ["numpy==2.1.0", "pandas==2.2.2"],
                                "notes": "adds the analytics stack"},
                          headers=demo_headers)
    assert created.status_code == 200, created.text
    row = created.json()
    assert row["revision"] == 1
    assert row["base_version_id"] == version["id"]
    assert row["base_runtime_id"] == "python-3.12"
    assert len(row["custom_libraries"]) == 2
    custom_id = row["id"]

    dup = client.post("/api/runtimes/custom",
                      json={"project_id": project_id, "name": "aurora-ml",
                            "base_version_id": version["id"]}, headers=demo_headers)
    assert dup.status_code == 409

    missing_version = client.post("/api/runtimes/custom",
                                  json={"project_id": project_id, "name": "nope",
                                        "base_version_id": "rtv-does-not-exist"},
                                  headers=demo_headers)
    assert missing_version.status_code == 404

    fresh = client.get(f"/api/runtimes/custom/{custom_id}/history",
                       headers=demo_headers).json()
    assert fresh["total"] == 0, "history holds superseded revisions, not the current one"

    updated = client.put(f"/api/runtimes/custom/{custom_id}",
                         json={"custom_libraries": ["numpy==2.1.0", "pandas==2.2.2",
                                                    "scikit-learn==1.5.1"],
                               "change_summary": "added scikit-learn"},
                         headers=demo_headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] == 2
    assert len(updated.json()["custom_libraries"]) == 3

    client.put(f"/api/runtimes/custom/{custom_id}",
               json={"name": "aurora-ml-gpu"}, headers=demo_headers)

    history = client.get(f"/api/runtimes/custom/{custom_id}/history",
                         headers=demo_headers).json()
    assert history["current_revision"] == 3
    assert history["total"] == 2          # one archived snapshot per edit
    revisions = [h["revision"] for h in history["items"]]
    assert revisions == [2, 1], "newest revision first"
    assert history["items"][0]["change_summary"] == "updated name"
    assert len(history["items"][0]["custom_libraries"]) == 3   # state at revision 2
    assert len(history["items"][1]["custom_libraries"]) == 2   # state at revision 1
    assert history["items"][1]["change_summary"] == "added scikit-learn"

    listing = client.get("/api/runtimes/custom", params={"project_id": project_id},
                         headers=demo_headers).json()
    assert any(item["id"] == custom_id for item in listing["items"])
    assert client.put(f"/api/runtimes/custom/{custom_id}", json={},
                      headers=demo_headers).status_code == 422
    assert client.get("/api/runtimes/custom/nope/history",
                      headers=demo_headers).status_code == 404


def test_custom_runtime_requires_deployer_role(client, demo_headers, project_id):
    signup = client.post("/api/auth/signup",
                         json={"email": "outsider@test.dev", "password": "hunter22"})
    token = (signup.json() if signup.status_code == 200 else
             client.post("/api/auth/signin",
                         json={"email": "outsider@test.dev",
                               "password": "hunter22"}).json())["token"]
    r = client.post("/api/runtimes/custom",
                    json={"project_id": project_id, "name": "sneaky",
                          "base_version_id": "rtv-python-3.12-1"},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403


# ================================================================ 4. websocket chat

def test_websocket_history_send_and_broadcast(client, channel_id, demo_token):
    with client.websocket_connect(f"/ws/chat/{channel_id}?token={demo_token}") as author:
        history = author.receive_json()
        assert history["type"] == "history"
        assert history["channel_id"] == channel_id
        assert history["authenticated"] is True
        assert history["read_only"] is False
        assert isinstance(history["messages"], list)
        assert len(history["messages"]) <= 50

        with client.websocket_connect(f"/ws/chat/{channel_id}") as guest:
            guest_history = guest.receive_json()
            assert guest_history["type"] == "history"
            assert guest_history["read_only"] is True

            author.send_json({"type": "message", "content": "deploying now"})

            own = author.receive_json()
            assert own["type"] == "message"
            assert own["message"]["content"] == "deploying now"
            assert own["message"]["channel_id"] == channel_id

            peer = guest.receive_json()
            assert peer["type"] == "message"
            assert peer["message"]["id"] == own["message"]["id"], "broadcast to every peer"

            # the guest is read-only until it presents a token
            guest.send_json({"type": "message", "content": "let me in"})
            denied = guest.receive_json()
            assert denied["type"] == "error"
            assert denied["code"] == "read_only"

    # the message went through the same collection the REST route writes to
    rest = client.get(f"/api/chat/{channel_id}/messages").json()
    assert any(m["content"] == "deploying now" for m in rest["messages"])


def test_websocket_ping_typing_and_bad_frames(client, channel_id, demo_token):
    with client.websocket_connect(f"/ws/chat/{channel_id}?token={demo_token}") as ws:
        assert ws.receive_json()["type"] == "history"

        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"
        assert isinstance(pong["timestamp"], int)

        ws.send_json({"type": "nonsense"})
        assert ws.receive_json()["code"] == "unknown_type"

        ws.send_json({"type": "message", "content": "   "})
        assert ws.receive_json()["code"] == "invalid_message"

        with client.websocket_connect(f"/ws/chat/{channel_id}?token={demo_token}") as peer:
            assert peer.receive_json()["type"] == "history"
            ws.send_json({"type": "typing"})
            typing = peer.receive_json()
            assert typing["type"] == "typing"
            assert typing["channel_id"] == channel_id


def test_websocket_authenticates_from_a_frame(client, channel_id, demo_token):
    with client.websocket_connect(f"/ws/chat/{channel_id}") as ws:
        assert ws.receive_json()["read_only"] is True
        ws.send_json({"type": "auth", "token": demo_token})
        assert ws.receive_json()["type"] == "authenticated"
        ws.send_json({"type": "message", "content": "authenticated over the socket"})
        frame = ws.receive_json()
        assert frame["type"] == "message"
        assert frame["message"]["content"] == "authenticated over the socket"


def test_websocket_rejects_unknown_channel_and_bad_token(client, channel_id):
    with client.websocket_connect("/ws/chat/no-such-channel") as ws:
        frame = ws.receive_json()
        assert frame["type"] == "error"
        assert frame["code"] == "unknown_channel"

    with client.websocket_connect(f"/ws/chat/{channel_id}?token=not-a-jwt") as ws:
        history = ws.receive_json()
        assert history["type"] == "history"
        assert history["read_only"] is True, "a bad token degrades to guest, never crashes"


def test_websocket_registry_is_cleaned_up(client, channel_id, demo_token):
    from app.routes.onboarding import ws_peer_count

    with client.websocket_connect(f"/ws/chat/{channel_id}?token={demo_token}") as ws:
        ws.receive_json()
        assert ws_peer_count(channel_id) == 1
    assert ws_peer_count(channel_id) == 0


# ================================================================ supporting seed data
# The websocket needs seeded channels and the tutor needs seeded docs to resolve slugs —
# app.routes.onboarding had no seed() at all, so both were empty. Guard the regression.

def test_onboarding_seed_populates_community_and_docs(client, demo_headers):
    channels = client.get("/api/chat/channels").json()
    assert len(channels) >= 3
    assert sum(c["message_count"] for c in channels) > 0

    assert len(client.get("/api/docs").json()["items"]) >= 10
    assert len(client.get("/api/tutorials").json()) >= 3
    assert len(client.get("/api/coaching/coaches").json()) >= 3
    assert client.get("/api/forum/threads").json()["total"] >= 3


def test_contextual_docs_resolve_to_seeded_docs(client):
    body = client.get("/api/docs/context/deployment_config").json()
    assert body["context_key"] == "deployment_config"
    assert body["title"] and body["body"] and body["tooltip"]
    assert body["links"], "contextual help links into the seeded doc library"
    assert client.get("/api/docs/context/no-such-surface").status_code == 404
