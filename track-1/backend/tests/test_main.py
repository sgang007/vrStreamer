from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _demo_headers():
    token = client.post("/api/auth/demo").json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_health():
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_auth_roundtrip():
    signup = client.post("/api/auth/signup",
                         json={"email": "founder@test.dev", "password": "hunter22", "name": "F"})
    assert signup.status_code in (200, 409)  # 409 when re-run against a persistent db
    signin = client.post("/api/auth/signin",
                         json={"email": "founder@test.dev", "password": "hunter22"})
    assert signin.status_code == 200
    token = signin.json()["token"]
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == "founder@test.dev"
    assert client.post("/api/auth/signin",
                       json={"email": "founder@test.dev", "password": "wrong"}).status_code == 401


def test_demo_signin_and_me():
    session = client.post("/api/auth/demo")
    assert session.status_code == 200
    me = client.get("/api/auth/me",
                    headers={"Authorization": f"Bearer {session.json()['token']}"})
    assert me.status_code == 200
    assert me.json()["is_demo"] is True


def test_item_workflow():
    headers = _demo_headers()
    created = client.post("/api/items", json={"title": "hello"}, headers=headers)
    assert created.status_code == 200
    iid = created.json()["id"]
    assert any(i["id"] == iid for i in client.get("/api/items").json())
    assert client.delete(f"/api/items/{iid}", headers=headers).status_code == 200
    assert not any(i["id"] == iid for i in client.get("/api/items").json())


def test_write_requires_auth():
    assert client.post("/api/items", json={"title": "nope"}).status_code == 401


def test_rejects_empty_title():
    assert client.post("/api/items", json={"title": "  "}, headers=_demo_headers()).status_code == 422
