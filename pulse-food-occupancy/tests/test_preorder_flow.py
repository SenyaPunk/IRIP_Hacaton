"""Сквозные проверки «Питания» через общий API с отдельными SQLite и PostgreSQL."""
import re
import runpy
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient

from app import config, database
from app.main import app, orders


V78 = "/api/preorder/v78/api/v1"
S20 = "/api/preorder/s20/api/v1"
MP1 = "/api/preorder/mp1/api/v1"
MORNING = "2026-12-14T11:00:00+03:00"
LUNCH = "2026-12-14T12:30:00+03:00"


@pytest.fixture
def isolated_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert not orders.apps and not orders.urls
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "db.db")
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", None)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "db.db")
    # pytest сохраняет несколько последних запусков. Не копим в них кластеры PostgreSQL.
    with TemporaryDirectory(prefix="preorder-", dir=tmp_path) as directory:
        monkeypatch.setattr(orders, "directory", Path(directory))
        with TestClient(app) as c:
            yield c
        assert not orders.apps and not orders.urls


@pytest.fixture
def client(isolated_client, monkeypatch):
    """Испытания всех корпусов и сценариев с управляемыми часами."""
    monkeypatch.setattr(config, "ORDER_CAMPUS_IDS", frozenset({"v78", "s20", "mp1"}))
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", True)
    assert isolated_client.get("/services/food").status_code == 200
    return isolated_client


def test_pilot_defaults(isolated_client, monkeypatch):
    # Не зависим от переменных, с которыми разработчик запускает свою копию.
    flags = ("ORDER_CAMPUS_IDS", "FOOD_TEST_TOOLS", "CAMERA_TEST_ENABLED")
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)
    defaults = runpy.run_path(config.__file__)
    for flag in flags:
        monkeypatch.setattr(config, flag, defaults[flag])

    client = isolated_client
    health = ok(client.get("/api/health"))
    assert health["test_tools_enabled"] is health["camera_test_enabled"] is False
    campuses = ok(client.get("/api/campuses"))
    assert {c["id"]: c["order_enabled"] for c in campuses} == {"v78": True, "s20": False, "mp1": False}
    for campus in (S20, MP1, "/api/preorder/unknown/api/v1"):
        assert client.get(campus + "/menu").status_code == 404
        assert client.post(campus + "/orders", json={}).status_code == 404
    staff = login(client, "staff") | {"X-Food-Account": "service-admin"}
    for action in ("clock", "reset", "rush"):
        assert client.post(V78 + "/demo/" + action + "/", headers=staff).status_code == 404
    assert client.get(V78 + "/demo/rush", headers=staff).status_code == 404
    assert not orders.apps and not orders.urls and not (orders.directory / "pgdata").exists()
    assert ok(client.get(V78 + "/menu"))["items"]
    assert set(orders.apps) == set(orders.urls) == {"v78"}


def test_custom_pilot_list_and_local_tools(isolated_client, monkeypatch):
    monkeypatch.setenv("ORDER_CAMPUS_IDS", " S20, mp1, unknown, ")
    monkeypatch.setenv("FOOD_TEST_TOOLS", "1")
    custom = runpy.run_path(config.__file__)
    for flag in ("ORDER_CAMPUS_IDS", "FOOD_TEST_TOOLS"):
        monkeypatch.setattr(config, flag, custom[flag])
    campuses = ok(isolated_client.get("/api/campuses"))
    assert {c["id"]: c["order_enabled"] for c in campuses} == {"v78": False, "s20": True, "mp1": True}
    assert isolated_client.get(V78 + "/menu").status_code == 404
    assert isolated_client.get("/api/preorder/unknown/api/v1/menu").status_code == 404
    assert ok(isolated_client.get("/api/health"))["test_tools_enabled"] is True
    remote = TestClient(app, base_url="http://localhost:8000", client=("192.0.2.1", 50000))
    assert ok(remote.get("/api/health"))["test_tools_enabled"] is False
    assert remote.post(S20 + "/demo/reset").status_code == 404
    assert not orders.apps and not orders.urls


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def login(client, username):
    body = {"username": username, "password": username + "123"}
    token = ok(client.post("/api/auth/login", json=body))["token"]
    return {"Authorization": f"Bearer {token}"}


def at(client, campus, staff, moment=MORNING):
    headers = staff | {"X-Food-Account": "service-admin"}
    ok(client.post(campus + "/demo/clock", headers=headers, json={"set": moment}))


def checkout(client, campus, **preferences):
    cart = {
        "items": [{"dish_id": "sandwich-chicken", "qty": 1}, {"dish_id": "tea-black", "qty": 1}],
        "mode": "asap", "dine": "takeaway", **preferences,
    }
    quote = ok(client.post(campus + "/quotes", json=cart))
    assert quote["options"], quote
    option = quote["options"][0]
    assert option["total_rub"] == 320
    return cart | {
        "cafe_id": option["cafe_id"], "pickup_from": option["pickup_from"],
        "shown_total_rub": option["total_rub"],
    }


def test_guest_isolation(client):
    staff = login(client, "staff")
    at(client, V78, staff)
    profile = ok(client.get(V78 + "/me"))
    assert profile["account"] == ok(client.get("/api/health"))["order_guest"]
    assert profile["account"].startswith("guest-")
    assert client.cookies["food_guest"] not in str(profile)
    order = ok(client.post(V78 + "/orders", headers={"Idempotency-Key": "guest-checkout"},
                           json=checkout(client, V78)), 201)
    url = f"{V78}/orders/{order['order_id']}"
    payment = ok(client.post(url + "/payment", headers={"Idempotency-Key": "pay"}, json={"method": "card"}))
    operation = V78 + "/demo/payments/" + payment["confirmation_url"].rsplit("/", 1)[1]
    assert ok(client.get(operation))["order_id"] == order["order_id"]

    # Второй браузер работает с тем же сервером, собственного ключа ещё нет.
    other = TestClient(app)
    assert other.get(V78 + "/menu").status_code == 200
    for path in (V78 + "/me", V78 + "/orders", url, operation):
        assert other.get(path).status_code == 401
    first = other.get("/services/food")
    assert "HttpOnly" in first.headers["set-cookie"] and "SameSite=strict" in first.headers["set-cookie"]
    assert "no-store" in first.headers["cache-control"]
    assert ok(other.get(V78 + "/me"))["user_id"] != profile["user_id"]
    assert not ok(other.get(V78 + "/orders", headers={"X-Food-Account": "student-1"}))["orders"]
    assert other.get(url).status_code == other.get(operation).status_code == 404
    assert other.post(operation, json={"result": "success"}).status_code == 404
    assert other.post(url + "/cancel", headers={"Idempotency-Key": "cancel"}).status_code == 404
    assert other.get(V78 + "/orders", headers={"X-Food-Account": profile["account"]}).status_code == 401
    assert ok(client.get(url))["status"] == "awaiting_payment"
    assert ok(client.get(V78 + "/orders"))["active"] == 1
    assert "no-store" in client.get(url).headers["cache-control"]


def test_order_payment_kitchen_and_one_time_pickup(client, monkeypatch):
    staff = login(client, "staff")
    at(client, V78, staff)
    body = checkout(client, V78)
    cart = {key: body[key] for key in ("items", "mode", "dine")}
    scheduled = ok(client.post(V78 + "/quotes?schedule=true", json=cart))
    assert scheduled["options"]
    assert all(o["pickup_from"] in scheduled["available_slots"] for o in scheduled["options"])
    headers = {"Idempotency-Key": "checkout"}
    order = ok(client.post(V78 + "/orders", headers=headers, json=body), 201)
    assert order["status"] == "awaiting_payment"
    assert re.fullmatch(r"PF1[A-Z2-7]{26}", order["pickup_token"])
    assert re.fullmatch(r"\d{6}", order["short_code"])
    replay = ok(client.post(V78 + "/orders", headers=headers, json=body), 201)
    for field in ("order_id", "number", "pickup_token", "short_code"):
        assert replay[field] == order[field]
    changed = body | {"shown_total_rub": 1}
    assert client.post(V78 + "/orders", headers=headers, json=changed).status_code == 422
    history = ok(client.get(V78 + "/orders"))
    assert history["active"] == len(history["orders"]) == 1

    oid = order["order_id"]
    url = f"{V78}/orders/{oid}"
    cook = staff | {"X-Food-Account": "cook-" + order["cafe_id"]}
    cashier = staff | {"X-Food-Account": "cashier-" + order["cafe_id"]}
    details = ok(client.get(url))
    assert details["mode"] == "asap" and details["dine"] == "takeaway"
    assert "pickup_token" not in details and "short_code" not in details
    scan = V78 + "/pickup/scan"
    old = {"code": order["pickup_token"]}
    assert ok(client.post(scan, headers=cashier, json=old), 409)["error"]["code"] == "not_paid"

    payment = ok(client.post(url + "/payment", headers={"Idempotency-Key": "pay"}, json={"method": "sbp"}))
    operation = payment["confirmation_url"].rsplit("/", 1)[1]
    with monkeypatch.context() as pilot:
        pilot.setattr(config, "FOOD_TEST_TOOLS", False)
        ok(client.post(f"{V78}/demo/payments/{operation}", json={"result": "success"}))
    paid = ok(client.get(url))
    assert paid["status"] == "paid"
    assert paid["payments"][0]["status"] == "succeeded"
    assert paid["receipts"][0]["amount_rub"] == 320

    kitchen = f"{V78}/kitchen/orders/{oid}"
    started = ok(client.post(kitchen + "/start", headers=cook | {"Idempotency-Key": "start"}))
    assert started["status"] == "cooking"
    assert ok(client.post(scan, headers=cashier, json=old), 409)["error"]["code"] == "not_ready"
    shelf = order["counter"] + "-1"
    ok(client.post(kitchen + "/shelf", headers=cook | {"Idempotency-Key": "shelf"}, json={"shelf_code": shelf}))
    ready = ok(client.post(kitchen + "/ready", headers=cook | {"Idempotency-Key": "ready"}))
    assert ready["status"] == "ready" and ready["shelf_code"] == shelf
    at(client, V78, staff, body["pickup_from"])
    assert ok(client.get(url))["status"] == "ready"

    ticket = ok(client.post(url + "/pickup-token", headers={"Idempotency-Key": "replace"}))
    assert ticket["ticket_version"] == order["ticket_version"] + 1
    assert ok(client.post(scan, headers=cashier, json=old), 409)["error"]["code"] == "token_revoked"
    qr = {"code": ticket["pickup_token"]}
    manual = {"number": order["number"], "short_code": ticket["short_code"]}
    assert ok(client.post(scan, headers=cashier, json=qr))["order_id"] == oid
    assert ok(client.post(scan, headers=cashier, json=manual))["shelf_code"] == shelf
    issue = f"{V78}/pickup/{oid}/issue"
    headers = cashier | {"Idempotency-Key": "issue"}
    result = ok(client.post(issue, headers=headers, json=manual))
    assert result["status"] == "issued"
    assert ok(client.post(issue, headers=headers, json=manual)) == result
    again = client.post(issue, headers=cashier | {"Idempotency-Key": "again"}, json=qr)
    assert ok(again, 409)["error"]["code"] == "already_issued"
    assert ok(client.get(url))["status"] == "issued"
    assert ok(client.get(V78 + "/orders"))["active"] == 0


def test_distinct_campus_menus_orders_codes_and_cancellation(client):
    staff = login(client, "staff")
    headers = {"Idempotency-Key": "same-key-in-three-campuses"}
    created = {}
    for campus, expected in ((V78, {"pizza", "plov"}), (S20, {"coffee", "plov"}), (MP1, {"coffee"})):
        at(client, campus, staff)
        ids = {item["dish_id"] for item in ok(client.get(campus + "/menu"))["items"]}
        assert ids & {"pizza", "coffee", "plov"} == expected
        assert ok(client.get(campus + "/orders"))["orders"] == []
        if created:
            other = created[V78]
            assert client.get(f"{campus}/orders/{other['order_id']}").status_code == 404
            cashier = staff | {"X-Food-Account": "cashier-floor-1"}
            scan = client.post(campus + "/pickup/scan", headers=cashier, json={"code": other["pickup_token"]})
            assert ok(scan, 404)["error"]["code"] == "token_not_found"
        body = checkout(client, campus, mode="scheduled", wanted=LUNCH, dine="dine_in")
        order = ok(client.post(campus + "/orders", headers=headers, json=body), 201)
        created[campus] = order
        detail = ok(client.get(f"{campus}/orders/{order['order_id']}"))
        assert detail["mode"] == "scheduled" and detail["dine"] == "dine_in"
        assert detail["pickup_from"] == LUNCH

    assert len({order["pickup_token"] for order in created.values()}) == 3
    cancel = f"{S20}/orders/{created[S20]['order_id']}/cancel"
    for _ in range(2):
        assert ok(client.post(cancel, headers={"Idempotency-Key": "cancel"}))["status"] == "cancelled"
    assert ok(client.get(S20 + "/orders"))["active"] == 0
    for campus in (V78, MP1):
        assert ok(client.get(campus + "/orders"))["active"] == 1


def test_cancel_paid_order_refunds_once_and_issues_receipt(client, monkeypatch):
    staff = login(client, "staff")
    at(client, MP1, staff)
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", False)
    order = ok(client.post(MP1 + "/orders", headers={"Idempotency-Key": "order"},
                           json=checkout(client, MP1)), 201)
    url = f"{MP1}/orders/{order['order_id']}"
    payment = ok(client.post(url + "/payment", headers={"Idempotency-Key": "pay"}, json={"method": "card"}))
    operation = payment["confirmation_url"].rsplit("/", 1)[1]
    ok(client.post(f"{MP1}/demo/payments/{operation}", json={"result": "success"}))
    for _ in range(2):
        assert ok(client.post(url + "/cancel", headers={"Idempotency-Key": "cancel"}))["status"] == "cancelled"
    deadline = time.monotonic() + 15
    while True:
        result = ok(client.get(url))
        refunds = result["payments"][0]["refunds"]
        if refunds and refunds[0]["status"] == "succeeded":
            break
        assert time.monotonic() < deadline, refunds
        time.sleep(0.25)
    assert len(refunds) == 1 and refunds[0]["amount_rub"] == 320
    assert [r["amount_rub"] for r in result["receipts"] if r["kind"] == "refund"] == [320]
    assert ok(client.get(MP1 + "/orders"))["active"] == 0


def test_order_uses_hall_readings_and_pickup_preferences(client):
    staff = login(client, "staff")
    at(client, V78, staff)
    for point, occupied in ((1, 120), (2, 3)):
        ok(client.post(f"/api/canteens/{point}/count/manual", headers=staff,
                       json={"detected_people": occupied, "source": "manual_test"}))

    cafes = ok(client.get(V78 + "/cafes"))["cafes"]
    halls = {c["id"]: c["hall"] for c in cafes}
    assert halls["floor-minus-1"]["free"] == 0
    assert halls["floor-1"]["free"] == 42
    body = {"items": [{"dish_id": "tea-black", "qty": 1}], "dine": "dine_in"}
    options = ok(client.post(V78 + "/quotes", json=body))["options"]
    assert {o["floor"]: o["hall_crowded"] for o in options} == {1: False, -1: True}
    ok(client.patch(V78 + "/me", json={"floor1_only": True, "consent": True}))
    options = ok(client.post(V78 + "/quotes", json=body))["options"]
    assert [o["floor"] for o in options] == [1]
    body["items"] = [{"dish_id": "soup-day", "qty": 1}]
    quote = ok(client.post(V78 + "/quotes", json=body))
    assert not quote["options"] and quote["blocking_items"][0]["item"] == "soup-day"
    assert ok(client.get(S20 + "/me"))["floor1_only"] is False


def test_staff_session_required_and_demo_login_closed(client):
    queue = V78 + "/kitchen/queue"
    role = {"X-Food-Account": "cook-floor-1"}
    assert client.get("/api/preorder/unknown/api/v1/menu").status_code == 404
    assert client.post(V78 + "/demo/login", json={"account": "service-admin"}).status_code == 404
    assert client.post(V78 + "/me/token").status_code == 404
    assert client.get(V78 + "/orders", headers={"Origin": "https://example.org"}).status_code == 403
    assert client.get(queue).status_code == 403
    assert client.get(queue, headers=role).status_code == 401
    assert client.get(queue, headers=login(client, "student") | role).status_code == 403
    staff = login(client, "staff")
    assert client.get(queue, headers=staff | role).status_code == 200
    # По правилам кухни кассир видит очередь, но не может менять квоты повара.
    cashier = staff | {"X-Food-Account": "cashier-floor-1"}
    assert client.get(queue, headers=cashier).status_code == 200
    assert client.patch(V78 + "/kitchen/menu/tea-black", headers=cashier,
                        json={"daily_quota": 10}).status_code == 403
    assert client.get(queue, headers=staff | {"X-Food-Account": "service-admin"}).status_code == 403
    assert client.get(queue, headers=staff | {"X-Food-Account": "student-2"}).status_code == 403
