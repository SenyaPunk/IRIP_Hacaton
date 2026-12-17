import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import auth, config, database, preferences

CAMPUS = "/api/preferences/campus"
CARTS = "/api/preferences/carts"
TEA = {"dish_id": "tea-black", "name": "Чай", "qty": 2, "halal": False}
FIRST = {"revision": 0, "cart": {"items": [TEA]}}


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "preferences.sqlite")
    monkeypatch.setattr(config, "PUBLIC_MODE", True)
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", "test-staff-password")
    monkeypatch.setattr(config, "DEMO_HISTORY", False)
    monkeypatch.setattr(config, "ORDER_CAMPUS_IDS", frozenset({"v78", "s20"}))
    database.init_db()
    preferences.init_preferences()
    app = FastAPI()
    app.include_router(preferences.router)
    return app


def device(api, session):
    return TestClient(api, base_url="https://testserver", cookies={"__Host-food_session": session["token"]})


def test_restore_profile_on_another_device(api):
    session = database.register_student("a@example.org", "first-password", "Анна")
    first = device(api, session)
    first.headers["X-Expected-Account"] = auth.account_id(session["user"])
    assert first.get(CAMPUS).json() == {"campus": None}
    assert first.put(CAMPUS, json={"campus": "unknown"}).status_code == 404
    assert first.put(CAMPUS, json={"campus": "s20"}).json() == {"campus": "s20"}
    assert first.put(CAMPUS, json={"campus": "mp1"}).json() == {"campus": "mp1"}
    assert first.put(CARTS + "/v78/unik", json=FIRST).json() == {"revision": 1}
    soup = {"dish_id": "st-borscht", "name": "Борщ", "qty": 1, "halal": False}
    second = {"revision": 0, "cart": {"items": [soup], "mode": "scheduled", "wanted": "2026-12-17T09:10:00Z"}}
    assert first.put(CARTS + "/v78/canteen", json=second).json() == {"revision": 1}
    assert first.put(CARTS + "/s20/s20", json=FIRST).json() == {"revision": 1}
    database.delete_session(session["token"])
    assert first.get(CARTS + "/v78").status_code == 401

    preferences.init_preferences()
    phone = device(api, database.authenticate_user("a@example.org", "first-password"))
    assert phone.get(CAMPUS).json() == {"campus": "mp1"}
    response = phone.get(CARTS + "/v78")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["point"] == "canteen"
    carts = response.json()["carts"]
    assert set(carts) == {"unik", "canteen"}
    assert carts["unik"]["cart"]["items"] == [TEA]
    assert carts["canteen"]["cart"]["items"] == [soup]
    assert carts["canteen"]["cart"]["wanted"] == second["cart"]["wanted"]
    assert set(phone.get(CARTS + "/s20").json()["carts"]) == {"s20"}


def test_only_session_owner_can_read_or_write(api):
    guest = TestClient(api)
    assert guest.get(CAMPUS).status_code == 401
    assert guest.get(CARTS + "/v78").status_code == 401
    assert guest.put(CARTS + "/v78/unik", json=FIRST).status_code == 401
    staff = device(api, database.authenticate_user("staff", "test-staff-password"))
    assert staff.get(CARTS + "/v78").status_code == 403
    assert staff.put(CARTS + "/v78/unik", json=FIRST).status_code == 403

    session = database.register_student("a@example.org", "first-password", "Анна")
    first = device(api, session)
    other = device(api, database.register_student("b@example.org", "second-password", "Борис"))
    assert first.put(CAMPUS, json={"campus": "v78"}).status_code == 200
    assert first.put(CARTS + "/v78/unik", json=FIRST).status_code == 200
    stale = {"X-Expected-Account": auth.account_id(session["user"])}
    assert other.get(CARTS + "/v78", headers=stale).status_code == 403
    assert other.put(CARTS + "/v78/unik", json=FIRST, headers=stale).status_code == 403
    assert other.put(CAMPUS, json={"campus": "mp1"}, headers=stale).status_code == 403
    assert other.get(CAMPUS).json() == {"campus": None}
    assert other.get(CARTS + "/v78?username=a@example.org").json()["carts"] == {}
    assert other.put(CARTS + "/v78/unik", json=FIRST | {"username": "a@example.org"}).status_code == 422
    assert other.put(CARTS + "/v78/unik", headers={"Origin": "https://example.org"}, json=FIRST).status_code == 403


def test_stale_writes_cannot_replace_or_reopen_cart(api):
    client = device(api, database.register_student("a@example.org", "first-password", "Анна"))
    url = CARTS + "/v78/unik"
    assert client.put(url, json=FIRST).json() == {"revision": 1}
    assert client.put(url, json=FIRST).json() == {"revision": 1}  # потерянный ответ
    updated = {"revision": 1, "cart": {"items": [TEA | {"qty": 4}]}}
    assert client.put(url, json=updated).json() == {"revision": 2}
    clear = {"revision": 1, "cart": {"items": []}}
    assert client.put(url, json=clear).status_code == 409
    assert client.get(CARTS + "/v78").json()["carts"]["unik"]["cart"]["items"] == updated["cart"]["items"]
    assert client.put(url, json=clear | {"revision": 2}).json() == {"revision": 3}
    assert client.put(url, json=FIRST).status_code == 409
    result = client.get(CARTS + "/v78").json()
    assert result["point"] is None
    assert result["carts"]["unik"]["cart"]["items"] == []


def test_validate_point_and_cart_contents(api):
    client = device(api, database.register_student("a@example.org", "first-password", "Анна"))
    assert client.put(CARTS + "/mp1/mp1", json=FIRST).status_code == 404
    assert client.put(CARTS + "/s20/unik", json=FIRST).status_code == 404
    url = CARTS + "/v78/unik"
    for items in ([TEA, TEA], [TEA | {"qty": 21}], [TEA | {"qty": True}], [TEA | {"price_rub": 1}]):
        assert client.put(url, json={"revision": 0, "cart": {"items": items}}).status_code == 422
    invalid = {"items": [TEA], "exclude": ["milk"]}
    assert client.put(url, json={"revision": 0, "cart": invalid}).status_code == 422
    assert client.get(CARTS + "/v78").json()["carts"] == {}
