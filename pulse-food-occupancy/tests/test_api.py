import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image
import pytest
from fastapi.testclient import TestClient

from app import config, database
from app.main import app
from preorder import clock


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    test_db = tmp_path / "test_occupancy.db"
    monkeypatch.setattr(config, "DB_PATH", test_db)
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", None)
    monkeypatch.setattr(database, "DB_PATH", test_db)
    database.init_db(test_db)
    with TestClient(app) as c:
        yield c


def _login(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def test_health_and_seed_data(client: TestClient):
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    campuses = client.get("/api/campuses").json()
    assert len(campuses) == 3

    canteens = client.get("/api/canteens").json()
    assert len(canteens) == 7
    # В-78: два зала Юника с общим меню, Панда-кафе и Столовая — по порядку, как в меню студента.
    v78 = [c["name"] for c in client.get("/api/canteens?campus_id=v78").json()]
    assert v78 == ["Юник (1 этаж)", "Юник (-1 этаж)", "Панда-кафе", "Столовая"]
    for point in client.get("/api/canteens?campus_id=v78").json()[2:]:
        forecast = client.get(f"/api/canteens/{point['id']}/forecast?day_of_week=0").json()
        assert forecast["has_enough_data"], point["name"]
    for c in canteens:
        assert 0 <= c["occupied"] <= c["capacity"]
        assert c["free"] == c["capacity"] - c["occupied"]


def test_moscow_midnight_and_forecast(client, monkeypatch):
    # В UTC ещё воскресенье, в Москве уже начался понедельник.
    monkeypatch.setattr(clock, "real_now", lambda: datetime(2026, 12, 13, 21, 5, tzinfo=UTC))
    stamp = "2026-12-14T00:05:00+03:00"
    assert client.get("/api/health").json()["server_now"] == stamp
    assert database.update_canteen_occupancy(1, 10, "camera")["updated_at"] == stamp
    with database.get_conn() as db:
        row = db.execute("SELECT day_of_week, hour, recorded_at FROM occupancy_logs ORDER BY id DESC LIMIT 1").fetchone()
        assert tuple(row) == (0, 0, stamp)
    forecast = client.get("/api/canteens/1/forecast").json()
    assert (forecast["day_of_week"], forecast["quiet_hour"]) == (0, 0)

    monkeypatch.setattr(clock, "real_now", lambda: datetime(2026, 12, 14, 13, 20, tzinfo=UTC))
    assert client.get("/api/canteens/1/forecast").json()["quiet_hour"] == 16


def test_moscow_seed_and_legacy_timestamps(client):
    with database.get_conn() as db:
        for day, hour, stamp in db.execute("SELECT day_of_week, hour, recorded_at FROM occupancy_logs"):
            when = datetime.fromisoformat(stamp)
            assert when.utcoffset() == timedelta(hours=3)
            assert (when.weekday(), when.hour) == (day, hour)
        db.execute("UPDATE canteens SET updated_at='2026-12-14T00:05:00' WHERE id=1")
        db.execute("UPDATE canteens SET updated_at='2026-12-13T21:05:00Z' WHERE id=2")
    for hall in (1, 2):
        assert client.get(f"/api/canteens/{hall}").json()["updated_at"] == "2026-12-14T00:05:00+03:00"
    with database.get_conn() as db:
        assert db.execute("SELECT updated_at FROM canteens WHERE id=1").fetchone()[0] == "2026-12-14T00:05:00"


def test_upgrade_partial_v78_preserves_existing_hall_and_restores_missing_one(client: TestClient):
    with database.get_conn() as db:
        db.execute("DELETE FROM canteens WHERE name = 'Юник (1 этаж)'")
        db.execute("UPDATE canteens SET name = 'Столовая №1', occupied = 17 WHERE name = 'Юник (-1 этаж)'")
        original = db.execute("SELECT id FROM canteens WHERE name = 'Столовая №1'").fetchone()[0]

    database.init_db()
    halls = client.get("/api/canteens?campus_id=v78").json()
    assert [c["name"] for c in halls] == ["Юник (1 этаж)", "Юник (-1 этаж)", "Панда-кафе", "Столовая"]
    assert (halls[1]["id"], halls[1]["occupied"]) == (original, 17)
    forecast = f"/api/canteens/{halls[0]['id']}/forecast?day_of_week=0"
    assert client.get(forecast).json()["total_samples"] == 20
    with database.get_conn() as db:
        db.execute("UPDATE canteens SET name = 'Юник · 1 этаж' WHERE id = ?", (halls[0]["id"],))
        db.execute("UPDATE canteens SET name = 'Юник · −1 этаж' WHERE id = ?", (halls[1]["id"],))
    database.init_db()
    assert client.get("/api/canteens?campus_id=v78").json() == halls
    assert client.get(forecast).json()["total_samples"] == 20


def test_guest_cookie_and_same_origin_only(client: TestClient):
    response = client.get("/api/health", headers={"Origin": "https://example.org"})
    assert "access-control-allow-origin" not in response.headers
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["order_guest"] == client.get("/api/health").json()["order_guest"]
    secure = TestClient(app, base_url="https://testserver").get("/services/food")
    assert "__Host-food_guest=" in secure.headers["set-cookie"]
    assert "Secure" in secure.headers["set-cookie"]


def test_auth_roles_and_invalid_login(client: TestClient):
    # Неверный пароль
    bad = client.post("/api/auth/login", json={"username": "student", "password": "wrong"})
    assert bad.status_code == 401

    # Пустой ввод
    empty = client.post("/api/auth/login", json={"username": " ", "password": " "})
    assert empty.status_code == 422

    # Студент не может менять вместимость (вторая роль защищена)
    student_token = _login(client, "student", "student123")
    r_forbidden = client.patch(
        "/api/canteens/1/capacity",
        headers={"Authorization": f"Bearer {student_token}"},
        json={"capacity": 100},
    )
    assert r_forbidden.status_code == 403

    # Оператор может
    staff_token = _login(client, "staff", "staff123")
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {staff_token}"})
    assert me.status_code == 200
    assert me.json()["role"] == "staff"


def test_staff_password_rotation(client, monkeypatch):
    old_token = _login(client, "staff", "staff123")
    student_token = _login(client, "student", "student123")
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", "Новый пароль оператора")
    database.init_db()
    assert database.get_user_by_token(old_token) is None
    assert database.get_user_by_token(student_token)["role"] == "student"
    assert client.post("/api/auth/login", json={"username": "staff", "password": "staff123"}).status_code == 401
    new_token = _login(client, "staff", "Новый пароль оператора")
    database.init_db()
    assert database.get_user_by_token(new_token)["role"] == "staff"

    # Удаление переменной не должно открывать доступ старым паролем.
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", None)
    database.init_db()
    assert database.authenticate_user("staff", "staff123") is None
    assert _login(client, "staff", "Новый пароль оператора")


def test_staff_password_on_first_start(tmp_path, monkeypatch):
    path = tmp_path / "staff.db"
    monkeypatch.setattr(config, "FOOD_STAFF_PASSWORD", "Пароль при создании базы")
    database.init_db(path)
    assert database.authenticate_user("staff", "staff123", path) is None
    assert database.authenticate_user("staff", "Пароль при создании базы", path)["user"]["role"] == "staff"


def test_occupancy_boundaries_and_invalid_input(client: TestClient):
    token = _login(client, "staff", "staff123")
    headers = {"Authorization": f"Bearer {token}"}

    # Отрицательное число людей -> 422
    neg = client.post("/api/canteens/1/count/manual", headers=headers, json={"detected_people": -5})
    assert neg.status_code == 422

    # Больше вместимости (120) -> аккуратно ограничивается вместимостью (120), free = 0
    over = client.post("/api/canteens/1/count/manual", headers=headers, json={"detected_people": 500})
    assert over.status_code == 200
    data = over.json()
    assert data["clamped_occupied"] == 120
    assert data["free"] == 0
    assert data["status"] == "busy"

    # Уменьшение вместимости подрезает occupied <= new_capacity
    cap_res = client.patch("/api/canteens/1/capacity", headers=headers, json={"capacity": 80})
    assert cap_res.status_code == 200
    assert cap_res.json()["capacity"] == 80
    assert cap_res.json()["occupied"] == 80
    assert cap_res.json()["free"] == 0

    # Неверная вместимость -> 422
    bad_cap = client.patch("/api/canteens/1/capacity", headers=headers, json={"capacity": 0})
    assert bad_cap.status_code == 422


def test_forecast_and_insufficient_data_fallback(client: TestClient):
    # Точка #1 имеет достаточно исторических данных -> график + пик + тихое окно
    ok = client.get("/api/canteens/1/forecast?day_of_week=0")
    assert ok.status_code == 200
    f1 = ok.json()
    assert f1["has_enough_data"] is True
    assert len(f1["hours"]) > 0
    assert f1["peak_hour"] is not None
    assert f1["quiet_hour"] is not None
    assert any(h["is_peak"] for h in f1["hours"])
    assert any(h["is_quiet_recommended"] for h in f1["hours"])

    # Точка #4 («новая») имеет всего 2 замера -> понятная заглушка вместо пустого графика
    sparse = client.get("/api/canteens/4/forecast?day_of_week=0")
    assert sparse.status_code == 200
    f4 = sparse.json()
    assert f4["has_enough_data"] is False
    assert f4["hours"] == []
    assert f4["message"] and "Недостаточно данных" in f4["message"]

    # Некорректный день недели -> 422
    bad_day = client.get("/api/canteens/1/forecast?day_of_week=9")
    assert bad_day.status_code == 422


def test_media_upload_image_and_invalid_format(client: TestClient):
    token = _login(client, "staff", "staff123")
    headers = {"Authorization": f"Bearer {token}"}

    # Неподдерживаемый формат (.txt) -> 400
    bad = client.post(
        "/api/canteens/1/count/media",
        headers=headers,
        files={"file": ("hack.txt", b"not an image", "text/plain")},
    )
    assert bad.status_code == 400

    # Валидное тестовое изображение в памяти (без сохранения на диск)
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), color=(240, 240, 240)).save(buf, format="JPEG")
    buf.seek(0)
    good = client.post(
        "/api/canteens/1/count/media",
        headers=headers,
        files={"file": ("hall_test.jpg", buf, "image/jpeg")},
    )
    assert good.status_code == 200
    body = good.json()
    assert body["frames_processed"] == 1
    assert 0 <= body["clamped_occupied"] <= body["capacity"]
    assert "Персональные данные" in body["privacy_note"]


def test_logout_and_persistence_after_relogin(client: TestClient):
    token = _login(client, "staff", "staff123")
    headers = {"Authorization": f"Bearer {token}"}

    # Меняем вместимость и число занятых мест
    r1 = client.patch("/api/canteens/2/capacity", headers=headers, json={"capacity": 60})
    assert r1.status_code == 200
    r2 = client.post("/api/canteens/2/count/manual", headers=headers, json={"detected_people": 33})
    assert r2.status_code == 200

    # Выходим из системы -> старый токен больше не действителен
    out = client.post("/api/auth/logout", headers=headers)
    assert out.status_code == 200
    after_logout = client.get("/api/auth/me", headers=headers)
    assert after_logout.status_code == 401

    # Повторный вход (проверка сохранения состояния после перезагрузки/повторного входа)
    token2 = _login(client, "student", "student123")
    canteen = client.get("/api/canteens/2", headers={"Authorization": f"Bearer {token2}"}).json()
    assert canteen["capacity"] == 60
    assert canteen["occupied"] == 33
    assert canteen["free"] == 27


def test_simulator_unavailable_without_test_tools(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", False)
    token = _login(client, "staff", "staff123")
    headers = {"Authorization": f"Bearer {token}"}
    for payload in ({}, {"mode": "simulator"}):
        assert client.post("/api/canteens/1/stream/start", headers=headers, json=payload).status_code == 404
    assert not client.get("/api/canteens/1").json()["stream_active"]


def test_simulator_stream_start_and_stop(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", True)
    token = _login(client, "staff", "staff123")
    headers = {"Authorization": f"Bearer {token}"}

    start = client.post("/api/canteens/1/stream/start", headers=headers, json={"mode": "simulator"})
    assert start.status_code == 200
    assert start.json()["stream"] == "simulator"

    detail = client.get("/api/canteens/1").json()
    assert detail["stream_active"] is True

    stop = client.post("/api/canteens/1/stream/stop", headers=headers)
    assert stop.status_code == 200
    assert stop.json()["was_running"] is True

    detail_after = client.get("/api/canteens/1").json()
    assert detail_after["stream_active"] is False
