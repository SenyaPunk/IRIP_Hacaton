"""Сквозные проверки «Питания» через общий API с отдельными SQLite и PostgreSQL."""
import json
import os
import re
import runpy
import time
from datetime import datetime, timedelta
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
    flags = ("ORDER_CAMPUS_IDS", "FOOD_TEST_TOOLS", "CAMERA_TEST_ENABLED", "FOOD_OPERATOR_CLOCK")
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)
    defaults = runpy.run_path(config.__file__)
    for flag in flags:
        monkeypatch.setattr(config, flag, defaults[flag])

    client = isolated_client
    health = ok(client.get("/api/health"))
    assert health["test_tools_enabled"] is health["camera_test_enabled"] is False
    assert health["operator_clock_enabled"] is True       # время заказов в окне оператора видно сразу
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


def test_operator_sets_order_time_and_speed_until_moscow_returned(isolated_client, monkeypatch):
    """Окно оператора: время и скорость часов корпуса без остальных инструментов отладки."""
    client = isolated_client
    monkeypatch.setattr(config, "ORDER_CAMPUS_IDS", frozenset({"v78"}))
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", False)
    monkeypatch.setattr(config, "FOOD_OPERATOR_CLOCK", True)
    staff = login(client, "staff")
    url = "/api/operator/clock/v78"
    assert client.get("/services/food").status_code == 200
    assert ok(client.get("/api/health"))["operator_clock_enabled"] is True
    assert client.get(url).status_code == 401
    assert client.post(url, headers=login(client, "student"), json={"time": "11:00"}).status_code == 403
    for body in ({"time": "24:00"}, {"time": "12:00", "speed": 3}, {}):
        assert client.post(url, headers=staff, json=body).status_code == 422
    assert client.get("/api/operator/clock/s20", headers=staff).status_code == 404
    remote = TestClient(app, base_url="http://localhost:8000", client=("192.0.2.1", 50000))
    assert ok(remote.get("/api/health"))["operator_clock_enabled"] is False
    assert remote.post(url, headers=staff, json={"time": "12:00"}).status_code == 404
    admin = staff | {"X-Food-Account": "service-admin"}
    assert client.post(V78 + "/demo/clock", headers=admin, json={"normal": True}).status_code == 404

    selected = ok(client.post(url, headers=staff, json={"time": "11:14", "speed": 2}))
    assert selected["test_time"] is True and selected["clock_speed"] == 2
    assert selected["server_now"][11:16] in ("11:14", "11:15")
    for path in ("/board/panda", "/menu", "/cafes"):
        page = ok(client.get(V78 + path, headers=staff))
        assert page["server_now"][11:16] in ("11:14", "11:15") and page["clock_speed"] == 2
    assert client.get(V78 + "/orders", headers=staff).status_code == 403
    assert ok(client.get(url, headers=staff))["test_time"] is True
    assert ok(client.post(V78 + "/orders", json=checkout(client, V78)), 201)["pickup_from"]

    normal = ok(client.post(url, headers=staff, json={"time": None}))
    assert normal["test_time"] is False and normal["clock_speed"] == 1
    gap = datetime.fromisoformat(normal["server_now"]) - datetime.fromisoformat(normal["real_now"])
    assert abs(gap) < timedelta(seconds=5)
    monkeypatch.setattr(config, "FOOD_OPERATOR_CLOCK", False)
    assert ok(client.get("/api/health"))["operator_clock_enabled"] is False
    assert client.post(url, headers=staff, json={"time": "12:00"}).status_code == 404


def test_public_clock_only_for_staff_when_enabled(isolated_client, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MODE", True)
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", "clock-test-only")
    monkeypatch.setattr(config, "FOOD_OPERATOR_CLOCK", True)
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", False)
    monkeypatch.setattr(config, "ORDER_CAMPUS_IDS", frozenset({"v78"}))
    remote = TestClient(app, base_url="https://food.example.test", client=("192.0.2.1", 50000))
    database.init_db()
    staff_token = ok(remote.post("/api/auth/login", json={"username": "staff", "password": "clock-test-only"}))["token"]
    student_token = ok(remote.post("/api/auth/register", json={
        "username": "clock@example.test", "display_name": "Ира", "password": "clock-test-only",
    }))["token"]
    staff = {"Authorization": f"Bearer {staff_token}"}
    student = {"Authorization": f"Bearer {student_token}"}
    url = "/api/operator/clock/v78"
    change = {"time": "11:14", "speed": 2}
    for headers, status in (({}, 401), (student, 403)):
        assert not ok(remote.get("/api/health", headers=headers))["operator_clock_enabled"]
        assert remote.get(url, headers=headers).status_code == status
        assert remote.post(url, headers=headers, json=change).status_code == status
    flags = ok(remote.get("/api/health", headers=staff))
    assert flags["operator_clock_enabled"] and not flags["test_tools_enabled"]
    assert remote.post(url, headers=staff | {"Origin": "https://other.invalid"}, json=change).status_code == 403
    assert remote.get("/api/operator/clock/s20", headers=staff).status_code == 404
    assert ok(remote.post(url, headers=staff, json=change))["clock_speed"] == 2
    assert ok(remote.get(url, headers=staff))["test_time"]
    assert not ok(remote.post(url, headers=staff, json={"time": None}))["test_time"]
    monkeypatch.setattr(config, "FOOD_OPERATOR_CLOCK", False)
    assert not ok(remote.get("/api/health", headers=staff))["operator_clock_enabled"]
    assert remote.post(url, headers=staff, json=change).status_code == 404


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
    assert option["total_rub"] == (230 if campus == V78 else 320)       # в В-78 цены Unifood: 184 + 46 ₽
    return cart | {
        "cafe_id": option["cafe_id"], "pickup_from": option["pickup_from"],
        "shown_total_rub": option["total_rub"],
    }


def test_large_cart_uses_available_kitchen_and_pickup_capacity(client):
    at(client, V78, login(client, "staff"))
    menu = ok(client.get(V78 + "/menu"))["items"]
    pizzas = [d["dish_id"] for d in menu if d["dish_id"].startswith("uf-pizza-")][:6]
    stock = [d["dish_id"] for d in menu if d["item_kind"] == "stock" and d["dish_id"].startswith("uf-")][:15]
    assert len(pizzas) == 6 and len(stock) == 15
    cart = {"point": "unik", "items": [{"dish_id": dish, "qty": 1} for dish in pizzas + stock]}

    # Шесть приготовленных блюд и пятнадцать готовых помещаются в шесть пакетов одного интервала.
    quote = ok(client.post(V78 + "/quotes?schedule=true", json=cart))
    option = quote["options"][0]
    assert option["pickup_from"] in quote["available_slots"]
    body = cart | {"cafe_id": option["cafe_id"], "pickup_from": option["pickup_from"],
                   "shown_total_rub": option["total_rub"]}
    order = ok(client.post(V78 + "/orders", headers={"Idempotency-Key": "large-cart"}, json=body), 201)
    detail = ok(client.get(f"{V78}/orders/{order['order_id']}"))
    assert detail["bags"] == 6
    assert {item["dish_id"] for item in detail["items"]} == set(pizzas + stock)
    assert detail["total_rub"] == sum(i["price_rub"] for i in detail["items"])

    # Седьмой пакет уже не поместится ни в одном из интервалов этой кухни.
    cart["items"][-1]["qty"] = 5
    full = ok(client.post(V78 + "/quotes?schedule=true", json=cart))
    assert full["options"] == [] and full["available_slots"] == []


def test_student_orders_follow_account_without_cross_account_access(client, monkeypatch):
    staff = login(client, "staff")
    at(client, V78, staff)
    monkeypatch.setattr(config, "PUBLIC_MODE", True)
    headers = {"X-Food-Session": "cookie"}
    student = {"username": "student.one@example.test", "password": "for-tests-only"}
    assert client.get(V78 + "/orders").status_code == 401
    result = ok(client.post("/api/auth/register", headers=headers, json=student | {"display_name": "Ира"}))
    assert result["user"]["role"] == "student" and "token" not in result
    identity = ok(client.get(V78 + "/me"))["account"]
    assert identity == ok(client.get("/api/health"))["account"] and identity.startswith("user-")
    assert client.get(V78 + "/orders", headers={"X-Food-Account": "service-admin"}).status_code == 403
    order = ok(client.post(V78 + "/orders", headers={"Idempotency-Key": "personal-cart"},
                           json=checkout(client, V78)), 201)
    path = f"{V78}/orders/{order['order_id']}"
    other = TestClient(app, headers=headers)
    ok(other.post("/api/auth/login", json=student))
    assert ok(other.get(path))["order_id"] == order["order_id"]
    assert ok(other.get(path + "/pickup-token"))["pickup_token"] == order["pickup_token"]
    ok(client.post("/api/auth/logout", headers=headers))
    assert client.get(path).status_code == 401
    ok(client.post("/api/auth/register", headers=headers, json=student | {
        "username": "student.two@example.test", "display_name": "Кирилл",
    }))
    assert client.get(path).status_code == client.get(path + "/pickup-token").status_code == 404
    assert client.get(V78 + "/orders", headers={"X-Expected-Account": identity}).status_code == 401
    assert not ok(client.get(V78 + "/orders"))["orders"]
    assert ok(other.get(path))["status"] == "awaiting_payment"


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
    assert paid["receipts"][0]["amount_rub"] == 230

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

    # Код выдачи не меняется: повторный запрос возвращает тот же QR и те же шесть цифр, сменить код нельзя.
    ticket = ok(client.get(url + "/pickup-token"))
    assert "no-store" in client.get(url + "/pickup-token").headers["cache-control"]
    assert ticket == {key: order[key] for key in ("order_id", "number", "ticket_version", "pickup_token", "short_code")}
    assert client.post(url + "/pickup-token", headers={"Idempotency-Key": "replace"}).status_code == 405
    assert client.get(url + "/pickup-token", headers=cashier).status_code == 403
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

    # Жалоба после выдачи: вернуть можно один раз, потом кнопка «Вернуть деньги» не предлагается.
    admin = staff | {"X-Food-Account": "admin-" + order["cafe_id"]}
    find = V78 + "/admin/orders?number=" + str(order["number"])
    assert ok(client.get(find, headers=admin))["can_refund"] is True
    complaint = f"{V78}/admin/orders/{oid}/refund"
    refund = ok(client.post(complaint, headers=admin | {"Idempotency-Key": "complaint"}, json={"reason": "Пересолено"}))
    assert [c["amount_rub"] for c in refund["compensations"]] == [230]
    found = ok(client.get(find, headers=admin))
    assert found["can_refund"] is False and found["money"]["compensations"][0]["reason"] == "Пересолено"
    again = client.post(complaint, headers=admin | {"Idempotency-Key": "again"}, json={"reason": "Пересолено"})
    assert ok(again, 409)["error"]["code"] == "invalid_transition"


def test_queue_alone_lowers_preorder_limit(client):
    """Своя камера у кассы: очередь без нового замера мест всё равно снижает лимит предзаказа и снимает его."""
    staff = login(client, "staff")
    at(client, V78, staff)
    admin = staff | {"X-Food-Account": "service-admin"}

    def caps():
        load = ok(client.get(V78 + "/admin/load", headers=admin))
        cafe = next(c for c in load["cafes"] if c["cafe_id"] == "floor-1")
        now = datetime.fromisoformat(load["server_now"])
        return {lane["cap_min"] for w in cafe["windows"] if datetime.fromisoformat(w["starts_at"]) > now
                for lane in w["lanes"]}

    count = "/api/canteens/2/count/manual"       # точка 2 — Юник (1 этаж)
    ok(client.post(count, headers=staff, json={"detected_people": 10, "source": "manual_test"}))
    normal = caps()
    assert len(normal) == 1
    ok(client.post(count, headers=staff, json={"detected_people": 12, "source": "camera", "target": "queue"}))
    assert caps() == {min(normal) - 1}
    ok(client.post(count, headers=staff, json={"detected_people": 2, "source": "camera", "target": "queue"}))
    assert caps() == normal


def test_distinct_campus_menus_orders_codes_and_cancellation(client):
    staff = login(client, "staff")
    headers = {"Idempotency-Key": "same-key-in-three-campuses"}
    created = {}
    for campus, expected in ((V78, {"uf-pizza-pepperoni"}), (S20, {"coffee", "plov"}), (MP1, {"coffee"})):
        at(client, campus, staff)
        ids = {item["dish_id"] for item in ok(client.get(campus + "/menu"))["items"]}
        assert ids & {"uf-pizza-pepperoni", "pizza", "coffee", "plov"} == expected
        assert ok(client.get(campus + "/orders"))["orders"] == []
        if created:
            other = created[V78]
            assert client.get(f"{campus}/orders/{other['order_id']}").status_code == 404
            cashier = staff | {"X-Food-Account": "cashier-floor-1"}
            scan = client.post(campus + "/pickup/scan", headers=cashier, json={"code": other["pickup_token"]})
            assert ok(scan, 404)["error"]["code"] == "token_not_found"
        body = checkout(client, campus, mode="scheduled", wanted=LUNCH)
        order = ok(client.post(campus + "/orders", headers=headers, json=body), 201)
        created[campus] = order
        detail = ok(client.get(f"{campus}/orders/{order['order_id']}"))
        assert detail["mode"] == "scheduled" and detail["dine"] == "takeaway"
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
    # Заказ только на вынос: вариант «В зале» сервер не принимает.
    refused = client.post(V78 + "/quotes", json={"items": [{"dish_id": "tea-black", "qty": 1}], "dine": "dine_in"})
    assert refused.status_code == 422
    body = {"items": [{"dish_id": "tea-black", "qty": 1}]}
    options = ok(client.post(V78 + "/quotes", json=body))["options"]
    assert {o["floor"] for o in options} == {1, -1} and not any(o["hall_crowded"] for o in options)
    ok(client.patch(V78 + "/me", json={"floor1_only": True, "consent": True}))
    options = ok(client.post(V78 + "/quotes", json=body))["options"]
    assert [o["floor"] for o in options] == [1]
    # У двух залов Юника меню общее: грибной крем-суп продаётся на обоих этажах.
    body["items"] = [{"dish_id": "uf-mushroom-soup", "qty": 1}]
    quote = ok(client.post(V78 + "/quotes", json=body | {"point": "unik"}))
    assert [o["floor"] for o in quote["options"]] == [1] and not quote["blocking_items"]
    # Столовая есть только на этаже -1: с отметкой «Только 1-й этаж» заказ в ней не оформить.
    body |= {"items": [{"dish_id": "st-borscht", "qty": 1}], "point": "canteen"}
    closed = client.post(V78 + "/quotes", json=body)
    assert closed.status_code == 409 and "только на этаже -1" in closed.json()["error"]["message"]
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


def tiny_jpeg(color=(200, 60, 40)) -> bytes:
    import io
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(out, "JPEG")
    return out.getvalue()


def test_points_have_own_menus_and_unik_halls_share_one(client):
    staff = login(client, "staff")
    at(client, V78, staff)
    cafes = ok(client.get(V78 + "/cafes"))
    points = {p["id"]: p for p in cafes["points"]}
    assert [p["name"] for p in cafes["points"]] == ["Юник", "Панадас-кафе", "Столовая", "Столовая (корпус Б)"]
    assert points["unik"]["cafes"] == ["floor-1", "floor-minus-1"] and points["unik"]["floors"] == [1, -1]
    assert points["panda"]["floors"] == [1] and points["canteen"]["floors"] == [-1]
    assert points["korpus-b"]["cafes"] == ["korpus-b"] and points["korpus-b"]["floors"] == [1]
    names = {c["id"]: c["name"] for c in cafes["cafes"]}
    assert names == {"floor-1": "Юник (1 этаж)", "floor-minus-1": "Юник (-1 этаж)",
                     "panda": "Панадас-кафе", "canteen": "Столовая", "korpus-b": "Столовая (корпус Б)"}

    menu = ok(client.get(V78 + "/menu"))["items"]
    by_point = {}
    for dish in menu:
        for offer in dish["offers"]:
            by_point.setdefault(offer["point_id"], {}).setdefault(offer["cafe_id"], set()).add(dish["dish_id"])
    # У залов Юника одинаковое меню, у Панадас-кафе, Столовой и Корпуса Б — своё, без пересечений.
    assert by_point["unik"]["floor-1"] == by_point["unik"]["floor-minus-1"]
    menus = [by_point["unik"]["floor-1"], by_point["panda"]["panda"], by_point["canteen"]["canteen"],
             by_point["korpus-b"]["korpus-b"]]
    assert len(by_point["unik"]["floor-1"]) == 74 and len(by_point["panda"]["panda"]) == 28
    assert all(not (a & b) for i, a in enumerate(menus) for b in menus[i + 1:])
    assert all(d["category"] for d in menu)
    # Две столовые — отдельные точки с одинаковым меню: позиции у каждой свои, названия совпадают.
    names = {d["dish_id"]: d["name"] for d in menu}
    canteen, korpus_b = ({names[i] for i in by_point[p][p]} for p in ("canteen", "korpus-b"))
    assert canteen == korpus_b and len(canteen) == len(by_point["korpus-b"]["korpus-b"]) == 15
    # У каждой позиции есть фото из меню точки, и файл отдаётся.
    assert all(d["photo_url"].startswith("/static/menu/") for d in menu)
    assert client.get(next(d["photo_url"] for d in menu if d["dish_id"] == "stb-borscht")).status_code == 200
    prices = {d["dish_id"]: d["offers"][0]["price_rub"] for d in menu}
    assert (prices["uf-burger-beef"], prices["tea-black"], prices["pd-sichuan-beef"]) == (265, 46, 476)

    # Корзина точки уходит только в её кафе.
    cart = {"items": [{"dish_id": "pd-udon-chicken", "qty": 1}], "point": "panda"}
    quote = ok(client.post(V78 + "/quotes", json=cart))
    assert [o["cafe_id"] for o in quote["options"]] == ["panda"]
    mixed = ok(client.post(V78 + "/quotes", json={"items": [{"dish_id": "pd-udon-chicken", "qty": 1}], "point": "unik"}))
    assert not mixed["options"] and mixed["blocking_items"][0]["item"] == "pd-udon-chicken"
    assert client.post(V78 + "/quotes", json=cart | {"point": "nowhere"}).status_code == 404
    option = quote["options"][0]
    order = cart | {"cafe_id": "floor-1", "pickup_from": option["pickup_from"], "shown_total_rub": 351}
    assert client.post(V78 + "/orders", json=order).status_code == 422          # кафе другой точки
    order = ok(client.post(V78 + "/orders", json=order | {"cafe_id": "panda"}), 201)
    assert order["cafe_name"] == "Панадас-кафе" and order["counter"] == "В"

    # Табло открывается без входа у каждой стойки, в том числе новых точек.
    assert ok(client.get(V78 + "/board/panda"))["counter"] == "В"
    assert ok(client.get(V78 + "/board/canteen"))["floor"] == -1
    assert ok(client.get(V78 + "/board/korpus-b"))["counter"] == "Д"

    # Столовая корпуса Б: своя корзина, своя кухня и выдача, на табло стойка Д. Неоплаченный резерв у студента один.
    ok(client.post(f"{V78}/orders/{order['order_id']}/cancel", headers={"Idempotency-Key": "cancel-panda"}))
    cart = {"items": [{"dish_id": "stb-cutlet-mash", "qty": 1}, {"dish_id": "stb-tea-lemon", "qty": 1}],
            "point": "korpus-b"}
    quote = ok(client.post(V78 + "/quotes", json=cart))
    assert [o["cafe_id"] for o in quote["options"]] == ["korpus-b"] and quote["options"][0]["total_rub"] == 258
    option = quote["options"][0]
    order = ok(client.post(V78 + "/orders", json=cart | {"cafe_id": "korpus-b", "pickup_from": option["pickup_from"],
                                                          "shown_total_rub": 258}), 201)
    assert order["cafe_name"] == "Столовая (корпус Б)" and order["counter"] == "Д"
    cook = staff | {"X-Food-Account": "cook-korpus-b"}
    assert ok(client.get(V78 + "/kitchen/queue", headers=cook))["cafe_id"] == "korpus-b"
    load = ok(client.get(V78 + "/admin/load", headers=staff | {"X-Food-Account": "service-admin"}))
    assert "korpus-b" in {c["cafe_id"] for c in load["cafes"]}


def test_cafe_admin_adds_and_edits_menu_items(client):
    staff = login(client, "staff")
    at(client, V78, staff)
    admin = staff | {"X-Food-Account": "admin-floor-1"}
    other = staff | {"X-Food-Account": "admin-panda"}
    cook = staff | {"X-Food-Account": "cook-floor-1"}
    new = {"name": "Сырный суп", "description": "Сливочный суп с гренками", "category": "soup", "price_rub": 210,
           "item_kind": "cook", "work_min": 2, "lead_min": 5, "allergens": ["milk", "gluten"], "halal": False}

    assert client.post(V78 + "/admin/menu", json=new).status_code == 403            # гость — студент
    assert client.post(V78 + "/admin/menu", headers=cook, json=new).status_code == 403
    assert client.post(V78 + "/admin/menu", headers=admin, json=new | {"work_min": 25}).status_code == 422
    assert client.post(V78 + "/admin/menu", headers=admin, json=new | {"allergens": ["dust"]}).status_code == 422
    key = {"Idempotency-Key": "add-cheese-soup"}
    dish = ok(client.post(V78 + "/admin/menu", headers=admin | key, json=new), 201)
    again = ok(client.post(V78 + "/admin/menu", headers=admin | key, json=new), 201)
    assert again["dish_id"] == dish["dish_id"] and dish["dish_id"].startswith("unik-")
    duplicate = client.post(V78 + "/admin/menu", headers=admin, json=new)
    assert duplicate.status_code == 422 and "уже есть" in duplicate.json()["error"]["message"]

    # Позиция появилась в обоих залах Юника и в меню студента, но не в других точках.
    offers = next(d for d in ok(client.get(V78 + "/menu"))["items"] if d["dish_id"] == dish["dish_id"])
    assert {o["cafe_id"] for o in offers["offers"]} == {"floor-1", "floor-minus-1"}
    assert offers["category"] == "soup" and offers["description"] == "Сливочный суп с гренками"
    assert dish["dish_id"] not in {i["dish_id"] for i in ok(client.get(V78 + "/admin/menu", headers=other))["items"]}
    quote = ok(client.post(V78 + "/quotes", json={"items": [{"dish_id": dish["dish_id"], "qty": 1}], "point": "unik"}))
    assert quote["options"] and quote["options"][0]["total_rub"] == 210

    # Чужую позицию администратор другой точки не меняет.
    assert client.patch(V78 + "/admin/menu/" + dish["dish_id"], headers=other, json={"price_rub": 1}).status_code == 404
    changed = ok(client.patch(V78 + "/admin/menu/" + dish["dish_id"], headers=admin,
                              json={"price_rub": 230, "item_kind": "stock", "daily_quota": 12}))
    assert (changed["price_rub"], changed["item_kind"], changed["work_min"], changed["daily_quota"]) == (230, "stock", 0, 12)

    photo = tiny_jpeg()
    assert client.put(V78 + f"/admin/menu/{dish['dish_id']}/photo", headers=admin | {"Content-Type": "image/jpeg"},
                      content=b"not an image").status_code == 422
    with_photo = ok(client.put(V78 + f"/admin/menu/{dish['dish_id']}/photo",
                               headers=admin | {"Content-Type": "image/jpeg"}, content=photo))
    image = client.get(V78 + with_photo["photo_url"])
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert image.content.startswith(b"\xff\xd8") and "public" in image.headers["cache-control"]
    student_view = next(d for d in ok(client.get(V78 + "/menu"))["items"] if d["dish_id"] == dish["dish_id"])
    assert student_view["photo_url"] == with_photo["photo_url"]

    removed = ok(client.patch(V78 + "/admin/menu/" + dish["dish_id"], headers=admin, json={"in_menu": False}))
    assert removed["in_menu"] is False
    assert dish["dish_id"] not in {d["dish_id"] for d in ok(client.get(V78 + "/menu"))["items"]}
    listing = ok(client.get(V78 + "/admin/menu", headers=admin))
    assert listing["point"]["name"] == "Юник" and len(listing["point"]["cafes"]) == 2
    assert listing["items"][-1]["dish_id"] == dish["dish_id"]                       # снятые — в конце списка
    service = staff | {"X-Food-Account": "service-admin"}
    assert client.get(V78 + "/admin/menu", headers=service).status_code == 422       # админу сервиса нужно кафе
    assert ok(client.get(V78 + "/admin/menu?cafe=canteen", headers=service))["point"]["name"] == "Столовая"


def test_web_push_keys_are_created_once_and_subscription_is_saved(client, monkeypatch):
    """«Включить уведомления» из исходной версии: ключ VAPID стенда, подписка студента и Service Worker."""
    monkeypatch.delenv("FOOD_WEB_PUSH", raising=False)
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    key = ok(client.get(V78 + "/push/key"))["public_key"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{87}", key)
    stored = Path(orders.directory) / "vapid.json"
    assert stored.is_file()
    assert json.loads(stored.read_text(encoding="ascii"))["public"] == key
    if os.name == "posix":  # Windows не поддерживает POSIX-биты доступа к файлу.
        assert (stored.stat().st_mode & 0o777) == 0o600
    assert ok(client.get(MP1 + "/push/key"))["public_key"] == key       # одна подписка браузера на весь стенд
    subscription = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "x" * 87, "auth": "y" * 22}}
    assert client.post(V78 + "/me/push-subscriptions", json=subscription).status_code == 201
    foreign = {**subscription, "endpoint": "https://evil.example/push"}
    assert client.post(V78 + "/me/push-subscriptions", json=foreign).status_code == 422
    worker = client.get("/sw.js")
    assert worker.status_code == 200 and "showNotification" in worker.text
    assert worker.headers["content-type"].startswith("text/javascript")


def test_pickup_code_shown_again_without_key_and_closed_after_cancel(client):
    staff = login(client, "staff")
    at(client, MP1, staff)
    # Оформление без Idempotency-Key: тот же код всё равно можно открыть повторно, но не заменить.
    order = ok(client.post(MP1 + "/orders", json=checkout(client, MP1)), 201)
    url = f"{MP1}/orders/{order['order_id']}"
    for _ in range(2):
        assert ok(client.get(url + "/pickup-token"))["short_code"] == order["short_code"]
    assert ok(client.post(url + "/cancel", headers={"Idempotency-Key": "cancel"}))["status"] == "cancelled"
    assert client.get(url + "/pickup-token").status_code == 409


def test_old_stand_gets_new_menu_and_keeps_admin_edits(client):
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from preorder import clock
    from preorder.seed import seed

    ok(client.get(V78 + "/menu"))
    api = orders.apps["v78"]

    def reseed(*statements):
        with clock.use(api.state.clock), Session(api.state.engine) as db, db.begin():
            for sql in statements:
                db.execute(text(sql))
            seed(db, campus_id="v78")

    # В прежней базе ещё нет позиций v3. У вока администратор менял название и цену.
    reseed("DELETE FROM cafe_menu WHERE dish_id NOT IN ('tea-black', 'sandwich-chicken')",
           "INSERT INTO dishes (id, name, category) VALUES ('panda-wok', 'Вок терияки', 'hot')",
           "INSERT INTO cafe_menu (cafe_id, dish_id, price_rub, item_kind, work_min, lead_min, ready_hold_min) "
           "VALUES ('panda', 'panda-wok', 333, 'cook', 4, 6, 10)",
           "UPDATE dishes SET name = 'Чай', description = 'Чёрный чай, 300 мл' WHERE id = 'tea-black'",
           "UPDATE cafe_menu SET price_rub = 60 WHERE dish_id = 'tea-black'")
    menu = {d["dish_id"]: d for d in ok(client.get(V78 + "/menu"))["items"]}
    assert "panda-wok" not in menu
    tea = menu["tea-black"]
    assert (tea["name"], tea["description"], tea["photo_url"]) == ("Чай, 200 мл", "Чёрный чай",
                                                                  "/static/menu/unifood/tea-200.jpg")
    assert {o["price_rub"] for o in tea["offers"]} == {46}

    # Администратор возвращает вок в продажу и задаёт чаю цену, совпадающую со старой.
    admin = login(client, "staff") | {"X-Food-Account": "admin-panda"}
    wok = ok(client.patch(V78 + "/admin/menu/panda-wok", headers=admin, json={"in_menu": True}))
    assert wok["name"] == "Вок терияки" and wok["price_rub"] == 333
    reseed("UPDATE dishes SET name = 'Чай чёрный', description = NULL WHERE id = 'tea-black'",
           "UPDATE cafe_menu SET price_rub = 60 WHERE dish_id = 'tea-black' AND cafe_id = 'floor-1'")
    menu = {d["dish_id"]: d for d in ok(client.get(V78 + "/menu"))["items"]}
    assert "panda-wok" in menu
    tea = menu["tea-black"]
    assert tea["name"] == "Чай чёрный" and not tea["description"]
    assert {o["price_rub"] for o in tea["offers"]} == {46, 60}
