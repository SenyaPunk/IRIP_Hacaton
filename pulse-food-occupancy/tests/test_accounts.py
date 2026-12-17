import pytest
from fastapi.testclient import TestClient

from app import auth, config, database
from app.main import app


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MODE", True)
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", "test-only-private-password")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "web.db")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "web.db")
    monkeypatch.setattr(auth, "_failures", {})
    with TestClient(app, base_url="https://testserver", headers={"X-Food-Session": "cookie"}) as client:
        yield client


STUDENT = {"username": "User@Example.test", "display_name": "Саша", "password": "for-tests-only"}


def test_account_cookie_and_access(web):
    response = web.post("/api/auth/register", json=STUDENT)
    assert response.status_code == 200 and "token" not in response.json()
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    token = web.cookies["__Host-food_session"]
    with database.get_conn() as db:
        assert db.execute("SELECT token FROM sessions").fetchone()[0] == database.session_hash(token)
        assert STUDENT["password"] not in db.execute(
            "SELECT password_hash FROM users WHERE role='student'"
        ).fetchone()[0]
    assert web.get("/api/auth/me").json()["username"] == "user@example.test"
    assert web.get("/api/auth/me", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert web.post("/api/auth/logout", headers={"Origin": "https://other.invalid"}).status_code == 403
    assert web.post("/api/auth/logout").status_code == 200
    assert web.get("/api/auth/me", headers={"Authorization": "Bearer " + token}).status_code == 401
    assert web.post("/api/auth/register", json=STUDENT | {"username": "user@example.test"}).status_code == 409
    login = {k: STUDENT[k] for k in ("username", "password")}
    assert web.post("/api/auth/login", json=login | {"password": "wrong"}).status_code == 401
    assert web.post("/api/auth/login", json=login).status_code == 200
    assert web.cookies["__Host-food_session"] != token


def test_no_demo_logins_or_role_injection(web):
    for login in ("student", "staff"):
        assert web.post("/api/auth/login", json={"username": login, "password": login + "123"}).status_code == 401
    for patch in ({"role": "staff"}, {"password": "short"}, {"username": "bad"}, {"display_name": " "}):
        response = web.post("/api/auth/register", json=STUDENT | patch)
        assert response.status_code == 422 and STUDENT["password"] not in response.text
    assert web.get("/api/health").json()["account"] is None
    assert web.get("/api/auth/me").status_code == 401
