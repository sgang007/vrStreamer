"""Test bootstrap — pin the suite to a throwaway embedded sqlite database.

Must run before `app.db` is imported (pytest imports conftest first), so clearing
MONGO_URL here keeps tests off any shared MongoDB instance and makes runs deterministic.
"""

import os
import tempfile
from pathlib import Path

os.environ["MONGO_URL"] = ""
os.environ.setdefault("APP_SECRET_KEY", "test-secret")

_TEST_DB = Path(tempfile.gettempdir()) / "cloudlaunch_test.db"
if _TEST_DB.exists():
    _TEST_DB.unlink()

from app import db  # noqa: E402  (import order is deliberate)

db.DB_PATH = _TEST_DB
db.init_db()

import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(scope="session")
def client() -> TestClient:
    from app.main import app

    return TestClient(app)


@pytest.fixture(scope="session")
def demo_headers(client: TestClient) -> dict:
    token = client.post("/api/auth/demo").json()["token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="session")
def demo_user(client: TestClient, demo_headers: dict) -> dict:
    return client.get("/api/auth/me", headers=demo_headers).json()


@pytest.fixture(scope="session")
def project_id(client: TestClient, demo_headers: dict) -> str:
    projects = client.get("/api/projects", headers=demo_headers).json()
    items = projects["items"] if isinstance(projects, dict) else projects
    return items[0]["id"]
