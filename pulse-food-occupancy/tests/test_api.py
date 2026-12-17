import io
from datetime import datetime
from pathlib import Path

from PIL import Image
import pytest
from fastapi.testclient import TestClient

from app import config, database
from app.main import app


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


def test_enable_forecast_example_after_empty_start(tmp_path, monkeypatch):
    db = tmp_path / "history.db"
    monkeypatch.setattr(config, "DEMO_HISTORY", False)
    database.init_db(db)
    count = "SELECT COUNT(*) FROM occupancy_logs WHERE source = 'historical_seed'"
    with database.get_conn(db) as conn:
        assert conn.execute(count).fetchone()[0] == 0
    monkeypatch.setattr(config, "DEMO_HISTORY", True)
    database.init_db(db)
    with database.get_conn(db) as conn:
        rows = conn.execute(count).fetchone()[0]
        assert rows > 0
    database.init_db(db)
    with database.get_conn(db) as conn:
        assert conn.execute(count).fetchone()[0] == rows


def test_health_and_seed_data(client: TestClient):
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    campuses = client.get("/api/campuses").json()
    assert len(campuses) == 3

    canteens = client.get("/api/canteens").json()
    assert len(canteens) == 8
    # В-78: два зала Юника с общим меню, Панадас-кафе, Столовая и столовая корпуса Б — по порядку, как в меню студента.
    v78 = [c["name"] for c in client.get("/api/canteens?campus_id=v78").json()]
    assert v78 == ["Юник (1 этаж)", "Юник (-1 этаж)", "Панадас-кафе", "Столовая", "Столовая (корпус Б)"]
    for point in client.get("/api/canteens?campus_id=v78").json()[2:]:
        forecast = client.get(f"/api/canteens/{point['id']}/forecast?day_of_week=0").json()
        assert forecast["has_enough_data"], point["name"]
    for c in canteens:
        assert 0 <= c["occupied"] <= c["capacity"]
        assert c["free"] == c["capacity"] - c["occupied"]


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


def test_forecast_and_insufficient_data_fallback(client: TestClient, monkeypatch):
    monkeypatch.setattr("app.forecast.now_local", lambda: datetime.fromisoformat("2026-12-14T08:00:00+03:00"))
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


# ---------- очередь, свежесть, московское время, прогноз по 15 минут ----------

from datetime import timedelta  # noqa: E402

from app import auth, cv_counter  # noqa: E402
from app.models import CameraTestOut, now_local  # noqa: E402


def _staff(client: TestClient) -> dict:
    return {"Authorization": f"Bearer {_login(client, 'staff', 'staff123')}"}


def _ago(seconds: int) -> str:
    return (now_local() - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def test_queue_is_recorded_separately_and_expires(client: TestClient):
    headers = _staff(client)
    before = client.get("/api/canteens/1").json()
    res = client.post("/api/canteens/1/count/manual", headers=headers, json={"detected_people": 6, "target": "queue"})
    assert res.status_code == 200
    assert res.json()["target"] == "queue" and res.json()["queue"] == 6
    after = client.get("/api/canteens/1").json()
    assert after["queue"] == 6 and after["queue_age_sec"] <= 2
    assert after["occupied"] == before["occupied"]          # очередь не меняет занятые места
    with database.get_conn() as conn:
        conn.execute("UPDATE canteens SET queue_updated_at = ? WHERE id = 1", (_ago(11 * 60),))
    stale = client.get("/api/canteens/1").json()
    assert stale["queue"] is None and stale["queue_age_sec"] is None


def test_card_freshness_and_moscow_time(client: TestClient):
    fresh = client.get("/api/canteens/1").json()
    assert fresh["updated_at"].endswith("+03:00") and fresh["stale"] is False
    with database.get_conn() as conn:
        conn.execute("UPDATE canteens SET updated_at = ? WHERE id = 1", (_ago(25 * 60),))
        # Базы прошлых стендов хранили время без пояса: оно московское.
        naive = (now_local() - timedelta(minutes=3)).replace(tzinfo=None).isoformat(timespec="seconds")
        conn.execute("UPDATE canteens SET updated_at = ? WHERE id = 2", (naive,))
    stale = client.get("/api/canteens/1").json()
    assert stale["stale"] is True and stale["age_sec"] >= 25 * 60
    legacy = client.get("/api/canteens/2").json()
    assert legacy["stale"] is False and 170 <= legacy["age_sec"] <= 200
    client.post("/api/canteens/1/count/manual", headers=_staff(client), json={"detected_people": 10})
    assert client.get("/api/canteens/1").json()["stale"] is False
    # Смена числа мест не делает старый замер свежим.
    with database.get_conn() as conn:
        conn.execute("UPDATE canteens SET updated_at = ? WHERE id = 1", (_ago(25 * 60),))
    client.patch("/api/canteens/1/capacity", headers=_staff(client), json={"capacity": 100})
    assert client.get("/api/canteens/1").json()["stale"] is True


def test_forecast_uses_quarter_hours_and_marks_demo_history(client: TestClient):
    data = client.get("/api/canteens/1/forecast?day_of_week=0").json()
    assert data["slot_minutes"] == 15 and data["demo_data"] is True and data["has_enough_data"]
    labels = [h["label"] for h in data["hours"]]
    assert labels[:3] == ["09:00", "09:15", "09:30"] and "12:15" in labels
    by_label = {h["label"]: h["avg_pct"] for h in data["hours"]}
    # Большая перемена 12:10–12:40 загружена сильнее, чем середина пары.
    assert by_label["12:15"] > by_label["11:15"]
    assert data["peak_label"] in {"12:15", "12:30", "16:00"}


def _real_logs(canteen_id: int, rows: list[tuple[str, int, int, int]]) -> None:
    """rows: (дата, минута дня, занято, вместимость)."""
    with database.get_conn() as conn:
        for day, minute, occupied, capacity in rows:
            stamp = f"{day}T{minute // 60:02d}:{minute % 60:02d}:00+03:00"
            dow = now_local().fromisoformat(stamp).weekday()
            conn.execute(
                "INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, minute, source, "
                "recorded_at) VALUES (?, ?, ?, ?, ?, ?, 'live_onnx', ?)",
                (canteen_id, occupied, capacity, dow, minute // 60, minute % 60, stamp),
            )


@pytest.mark.parametrize(("when", "expected"), [
    ("2026-12-14T12:00", "12:00"),  # начало отрезка
    ("2026-12-14T12:07", "12:15"),  # 12:00 уже прошло
    ("2026-12-14T12:16", None),     # остался только пик
    ("2026-12-14T21:15", None),     # все отрезки прошли
    ("2026-12-15T21:15", "12:00"),  # другой день недели
])
def test_forecast_recommends_only_available_times(client, monkeypatch, when, expected):
    monkeypatch.setattr("app.forecast.now_local", lambda: datetime.fromisoformat(when + ":00+03:00"))
    _real_logs(1, [("2026-12-14", 12 * 60 + m, n, 100) for m, n in [(0, 10), (15, 20), (30, 95)]] * 7)
    data = client.get("/api/canteens/1/forecast?day_of_week=0").json()
    assert data["has_enough_data"] and data["peak_label"] == "12:30"
    assert [h["label"] for h in data["hours"]] == ["12:00", "12:15", "12:30"]
    assert data["quiet_label"] == expected
    recommended = [h["label"] for h in data["hours"] if h["is_quiet_recommended"]]
    assert recommended == ([expected] if expected else [])
    if expected is None:
        assert data["quiet_hour"] is None and data["quiet_pct"] is None
        assert data["message"]


def test_real_measurements_replace_demo_history_and_days_weigh_equally(client: TestClient):
    # 2026-12-13 и 2026-12-06 — воскресенья, придуманной истории на воскресенье нет.
    busy_day = [("2026-12-13", 12 * 60 + 20, 90, 120)] * 40      # камера работала весь обед
    quiet_day = [("2026-12-06", 12 * 60 + 20, 30, 120)]          # один замер за другой день
    _real_logs(1, busy_day + quiet_day)
    data = client.get("/api/canteens/1/forecast?day_of_week=6").json()
    assert data["has_enough_data"] and data["demo_data"] is False and data["days_observed"] == 2
    [slot] = data["hours"]
    assert slot["label"] == "12:15"
    # Среднее по дням (75 % и 25 %), а не по замерам, где первый день перевесил бы в 40 раз.
    assert slot["avg_pct"] == 50.0
    # Понедельник: 20 настоящих замеров — придуманная история больше не используется.
    _real_logs(1, [("2026-12-14", 10 * 60 + m, 60, 120) for m in range(20)])
    monday = client.get("/api/canteens/1/forecast?day_of_week=0").json()
    assert monday["demo_data"] is False and [h["label"] for h in monday["hours"]] == ["10:00", "10:15"]


def test_demo_history_can_be_switched_off(tmp_path, monkeypatch):
    path = tmp_path / "nodemo.db"
    monkeypatch.setattr(config, "DEMO_HISTORY", False)
    database.init_db(path)
    with database.get_conn(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM occupancy_logs WHERE source = 'historical_seed'").fetchone()[0] == 0


def test_old_hourly_demo_history_is_replaced_once(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    database.init_db(path)
    with database.get_conn(path) as conn:
        conn.execute("DELETE FROM meta")
        conn.execute("UPDATE occupancy_logs SET minute = 15 WHERE source = 'historical_seed'")
        real = conn.execute("INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, minute, "
                            "source, recorded_at) VALUES (1, 5, 120, 0, 9, 0, 'manual_test', ?)", (_ago(60),)).lastrowid
    database.init_db(path)
    database.init_db(path)
    with database.get_conn(path) as conn:
        minutes = {r[0] for r in conn.execute("SELECT DISTINCT minute % 15 FROM occupancy_logs WHERE source = 'historical_seed'")}
        assert minutes == {7}                                   # новая история с шагом 15 минут
        assert conn.execute("SELECT 1 FROM occupancy_logs WHERE id = ?", (real,)).fetchone()  # настоящий замер цел


def test_operator_device_camera_records_smoothed_count(client: TestClient, monkeypatch):
    seen = iter([5, 0, 5, 2])
    monkeypatch.setattr(cv_counter.stream_manager._detector, "preview_camera_frame",
                        lambda data, live, crowded: CameraTestOut(count=next(seen), detector="test", boxes=[]))
    headers = _staff(client)
    frame = {"file": ("frame.jpg", _jpeg(), "image/jpeg")}
    assert client.post("/api/canteens/2/count/frame", files=frame).status_code == 401
    recorded = []
    for _ in range(3):
        res = client.post("/api/canteens/2/count/frame", headers=headers, files={"file": ("f.jpg", _jpeg(), "image/jpeg")})
        assert res.status_code == 200, res.text
        recorded.append(res.json()["recorded"])
    assert recorded == [5, 5, 5]                               # одиночный пропуск не обнулил число
    point = client.get("/api/canteens/2").json()
    assert point["occupied"] == 5 and point["stream_active"] and point["source"] == "live_device_test"
    queue = client.post("/api/canteens/2/count/frame?target=queue", headers=headers,
                        files={"file": ("f.jpg", _jpeg(), "image/jpeg")})
    assert queue.status_code == 200 and queue.json()["target"] == "queue"
    cv_counter.stream_manager.stop_stream(2)


def test_camera_blocks_manual_entry_and_device_camera(client: TestClient, monkeypatch):
    monkeypatch.setattr(config, "FOOD_TEST_TOOLS", True)
    headers = _staff(client)
    assert client.post("/api/canteens/3/stream/start", headers=headers, json={"mode": "simulator"}).status_code == 200
    try:
        busy = client.post("/api/canteens/3/count/manual", headers=headers, json={"detected_people": 1})
        assert busy.status_code == 409
        frame = client.post("/api/canteens/3/count/frame", headers=headers,
                            files={"file": ("f.jpg", _jpeg(), "image/jpeg")})
        assert frame.status_code == 409
        assert set(client.get("/api/canteens/3").json()["streams"]) == {"hall", "queue"}
    finally:
        assert client.post("/api/canteens/3/stream/stop", headers=headers).json()["was_running"] is True
    assert client.post("/api/canteens/3/count/manual", headers=headers, json={"detected_people": 1}).status_code == 200


def test_stream_start_validates_source_and_point(client: TestClient):
    headers = _staff(client)
    for source in ("/etc/passwd", "0; rm -rf /", "", "rtsp://bad host/x"):
        res = client.post("/api/canteens/1/stream/start", headers=headers, json={"mode": "camera", "camera_source": source})
        assert res.status_code == 400, source
    assert client.post("/api/canteens/999/stream/stop", headers=headers).status_code == 404
    assert client.post("/api/canteens/999/stream/start", headers=headers, json={"mode": "camera", "camera_source": "0"}).status_code == 404


def test_media_upload_can_count_the_queue(client: TestClient):
    res = client.post("/api/canteens/1/count/media?target=queue", headers=_staff(client),
                      files={"file": ("queue.jpg", _jpeg(), "image/jpeg")})
    assert res.status_code == 200 and res.json()["target"] == "queue" and res.json()["queue"] == 0
    assert client.get("/api/canteens/1").json()["queue"] == 0


def test_login_is_throttled_after_repeated_failures(client: TestClient, monkeypatch):
    monkeypatch.setattr(auth, "_failures", {})
    for _ in range(config.LOGIN_MAX_FAILURES):
        assert client.post("/api/auth/login", json={"username": "staff", "password": "wrong"}).status_code == 401
    blocked = client.post("/api/auth/login", json={"username": "staff", "password": "staff123"})
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    # Другой логин с того же адреса не блокируется.
    assert client.post("/api/auth/login", json={"username": "student", "password": "student123"}).status_code == 200


def test_sessions_expire(client: TestClient):
    token = _login(client, "staff", "staff123")
    with database.get_conn() as conn:
        conn.execute("UPDATE sessions SET created_at = ? WHERE token = ?",
                     (_ago(config.SESSION_TTL_HOURS * 3600 + 60), database.session_hash(token)))
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_health_reports_video_support(client: TestClient):
    assert client.get("/api/health").json()["video_enabled"] is (cv_counter.cv2 is not None)


def test_camera_writes_history_once_a_minute(client: TestClient):
    manager = cv_counter.CameraStreamManager(cv_counter.detector)
    with database.get_conn() as conn:
        before = conn.execute("SELECT COUNT(*) FROM occupancy_logs WHERE canteen_id = 5").fetchone()[0]
    for value in (10, 11, 12, 13):
        manager._record(5, "hall", value, "live_test", force=True)
    with database.get_conn() as conn:
        after = conn.execute("SELECT COUNT(*) FROM occupancy_logs WHERE canteen_id = 5").fetchone()[0]
    assert after == before + 1
    assert client.get("/api/canteens/5").json()["occupied"] == 13   # на карточке — каждый замер


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=(200, 200, 200)).save(buf, format="JPEG")
    return buf.getvalue()
