"""Сквозные проверки «Питания» через общий API с отдельными SQLite и PostgreSQL."""
import json
import os
import re
import runpy
import time
from datetime import UTC, datetime, timedelta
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
    before = datetime.now(UTC)
    menu = ok(client.get(V78 + "/menu"))
    assert menu["items"]
    for page in [menu, ok(client.get(V78 + "/board/panda")), ok(client.get(V78 + "/cafes")),
                 ok(client.get("/api/health"))]:
        stamp = datetime.fromisoformat(page["server_now"])
        assert before <= stamp <= datetime.now(UTC)
        assert stamp.utcoffset() == timedelta(hours=3)
        assert page.get("clock_speed", 1) == 1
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


def test_local_operator_clock_changes_only_orders_and_resets(isolated_client, monkeypatch):
    client = isolated_client
    monkeypatch.setattr(config, "ORDER_CAMPUS_IDS", frozenset({"v78"}))
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", False)
    monkeypatch.setattr(config, "FOOD_OPERATOR_CLOCK", True)
    staff = login(client, "staff")
    url = "/api/operator/clock/v78"
    assert client.get("/services/food").status_code == 200
    assert ok(client.get("/api/health"))["operator_clock_enabled"]
    assert client.get(url).status_code == 401
    assert client.post(url, headers=login(client, "student"), json={"time": "11:00"}).status_code == 403
    assert client.post(url, headers=staff, json={"time": "24:00"}).status_code == 422
    assert client.get("/api/operator/clock/s20", headers=staff).status_code == 404
    remote = TestClient(app, base_url="http://localhost:8000", client=("192.0.2.1", 50000))
    assert not ok(remote.get("/api/health"))["operator_clock_enabled"]
    assert remote.post(url, headers=staff, json={"time": "12:00"}).status_code == 404
    assert ok(client.get(url, headers=staff))["temporary_until"] is None
    start = datetime.now(UTC)
    selected = ok(client.post(url, headers=staff, json={"time": "11:14"}))
    assert datetime.fromisoformat(selected["temporary_until"]) - start >= timedelta(hours=1)
    assert selected["clock_speed"] == 1
    for path in (url, V78 + "/board/panda", V78 + "/menu", V78 + "/cafes"):
        page = ok(client.get(path, headers=staff))
        assert page["server_now"][11:16] == "11:14"
    assert datetime.fromisoformat(ok(client.get("/api/health"))["server_now"]) >= start
    assert checkout(client, V78)["pickup_from"]
    normal = ok(client.post(url, headers=staff, json={"time": None}))
    assert normal["temporary_until"] is None
    assert start <= datetime.fromisoformat(normal["server_now"]) <= datetime.now(UTC)
    monkeypatch.setattr(config, "FOOD_OPERATOR_CLOCK", False)
    assert client.post(url, headers=staff, json={"time": "12:00"}).status_code == 404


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
    for path in (V78 + "/me", V78 + "/orders", url, url + "/pickup-token", operation):
        assert other.get(path).status_code == 401
    first = other.get("/services/food")
    assert "HttpOnly" in first.headers["set-cookie"] and "SameSite=strict" in first.headers["set-cookie"]
    assert "no-store" in first.headers["cache-control"]
    assert ok(other.get(V78 + "/me"))["user_id"] != profile["user_id"]
    assert not ok(other.get(V78 + "/orders", headers={"X-Food-Account": "student-1"}))["orders"]
    assert other.get(url).status_code == other.get(operation).status_code == 404
    assert other.get(url + "/pickup-token").status_code == 404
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
    assert "pickup_token" not in history["orders"][0] and "short_code" not in history["orders"][0]
    code_url = url + "/pickup-token"
    assert client.get(code_url, headers=cashier).status_code == 403
    expected = {key: order[key] for key in ("order_id", "number", "ticket_version", "short_code", "pickup_token")}
    saved = client.get(code_url)
    assert "no-store" in saved.headers["cache-control"]
    assert ok(saved) == expected
    scan = V78 + "/pickup/scan"
    qr = {"code": order["pickup_token"]}
    assert ok(client.post(scan, headers=cashier, json=qr), 409)["error"]["code"] == "not_paid"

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
    assert ok(client.post(scan, headers=cashier, json=qr), 409)["error"]["code"] == "not_ready"
    shelf = order["counter"] + "-1"
    ok(client.post(kitchen + "/shelf", headers=cook | {"Idempotency-Key": "shelf"}, json={"shelf_code": shelf}))
    ready = ok(client.post(kitchen + "/ready", headers=cook | {"Idempotency-Key": "ready"}))
    assert ready["status"] == "ready" and ready["shelf_code"] == shelf
    at(client, V78, staff, body["pickup_from"])
    assert ok(client.get(url))["status"] == "ready"

    assert client.post(code_url, headers={"Idempotency-Key": "replace"}).status_code == 405
    assert ok(client.get(code_url)) == expected
    manual = {"number": order["number"], "short_code": order["short_code"]}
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
    assert client.get(code_url).status_code == 409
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
    # Клиент без Idempotency-Key тоже может открыть тот же билет повторно.
    order = ok(client.post(MP1 + "/orders", json=checkout(client, MP1)), 201)
    url = f"{MP1}/orders/{order['order_id']}"
    assert ok(client.get(url + "/pickup-token"))["pickup_token"] == order["pickup_token"]
    payment = ok(client.post(url + "/payment", headers={"Idempotency-Key": "pay"}, json={"method": "card"}))
    operation = payment["confirmation_url"].rsplit("/", 1)[1]
    ok(client.post(f"{MP1}/demo/payments/{operation}", json={"result": "success"}))
    for _ in range(2):
        assert ok(client.post(url + "/cancel", headers={"Idempotency-Key": "cancel"}))["status"] == "cancelled"
    assert client.get(url + "/pickup-token").status_code == 409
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
    # У двух залов Юника меню общее: суп дня теперь продаётся и на этаже 1.
    body["items"] = [{"dish_id": "soup-day", "qty": 1}]
    quote = ok(client.post(V78 + "/quotes", json=body | {"point": "unik"}))
    assert [o["floor"] for o in quote["options"]] == [1] and not quote["blocking_items"]
    # Столовая есть только на этаже −1: с отметкой «Только 1-й этаж» заказ в ней не оформить.
    body |= {"items": [{"dish_id": "canteen-borscht", "qty": 1}], "point": "canteen"}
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
    at(client, V78, staff, "2026-12-13T23:59:00+03:00")
    after_close = ok(client.get(V78 + "/cafes"))
    assert len(after_close["cafes"]) == 4
    for counter in after_close["cafes"]:
        assert not counter["open"] and counter["nearest_pickup"] is None
        assert counter["next_open_at"] == "2026-12-14T08:00:00+03:00"
    at(client, V78, staff)
    cafes = ok(client.get(V78 + "/cafes"))
    points = {p["id"]: p for p in cafes["points"]}
    assert [p["name"] for p in cafes["points"]] == ["Юник", "Панда-кафе", "Столовая"]
    assert points["unik"]["cafes"] == ["floor-1", "floor-minus-1"] and points["unik"]["floors"] == [1, -1]
    assert points["panda"]["floors"] == [1] and points["canteen"]["floors"] == [-1]
    names = {c["id"]: c["name"] for c in cafes["cafes"]}
    assert names == {"floor-1": "Юник (1 этаж)", "floor-minus-1": "Юник (-1 этаж)",
                     "panda": "Панда-кафе", "canteen": "Столовая"}

    menu = ok(client.get(V78 + "/menu"))["items"]
    by_point = {}
    for dish in menu:
        for offer in dish["offers"]:
            by_point.setdefault(offer["point_id"], {}).setdefault(offer["cafe_id"], set()).add(dish["dish_id"])
    # У залов Юника одинаковое меню, у Панда-кафе и Столовой — своё, без пересечений.
    assert by_point["unik"]["floor-1"] == by_point["unik"]["floor-minus-1"]
    menus = [by_point["unik"]["floor-1"], by_point["panda"]["panda"], by_point["canteen"]["canteen"]]
    assert all(not (a & b) for i, a in enumerate(menus) for b in menus[i + 1:])
    assert all(d["category"] for d in menu)

    # Корзина точки уходит только в её кафе.
    cart = {"items": [{"dish_id": "panda-wok", "qty": 1}], "point": "panda"}
    quote = ok(client.post(V78 + "/quotes", json=cart))
    assert [o["cafe_id"] for o in quote["options"]] == ["panda"]
    mixed = ok(client.post(V78 + "/quotes", json={"items": [{"dish_id": "panda-wok", "qty": 1}], "point": "unik"}))
    assert not mixed["options"] and mixed["blocking_items"][0]["item"] == "panda-wok"
    assert client.post(V78 + "/quotes", json=cart | {"point": "nowhere"}).status_code == 404
    option = quote["options"][0]
    order = cart | {"cafe_id": "floor-1", "pickup_from": option["pickup_from"], "shown_total_rub": 320}
    assert client.post(V78 + "/orders", json=order).status_code == 422          # кафе другой точки
    order = ok(client.post(V78 + "/orders", json=order | {"cafe_id": "panda"}), 201)
    assert order["cafe_name"] == "Панда-кафе" and order["counter"] == "В"

    # Табло открывается без входа у каждой стойки, в том числе новых точек.
    assert ok(client.get(V78 + "/board/panda"))["counter"] == "В"
    assert ok(client.get(V78 + "/board/canteen"))["floor"] == -1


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

    path = V78 + "/admin/menu/" + dish["dish_id"]
    for field in ("name", "category", "price_rub", "item_kind", "work_min", "lead_min",
                  "ready_hold_min", "allergens", "halal", "in_menu"):
        assert client.patch(path, headers=admin, json={field: None}).status_code == 422, field
    for name in ("", "   ", " а "):
        assert client.patch(path, headers=admin, json={"name": name}).status_code == 422
    cleared = ok(client.patch(path, headers=admin, json={"description": None, "daily_quota": None}))
    assert cleared["name"] == new["name"] and cleared["price_rub"] == 230
    assert cleared["description"] is None and cleared["daily_quota"] is None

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
