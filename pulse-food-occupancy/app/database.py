import hashlib
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator, Optional

from app import config
from app.config import DB_PATH
from app.models import compute_status, utc_now_iso


def _hash_password(password: str, *, salt: str | None = None, rounds: int = 600_000) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), rounds)
    return f"pbkdf2_sha256${rounds}${salt}${digest.hex()}"


def _password_matches(password: str, stored: str) -> bool:
    if stored.startswith("pbkdf2_sha256$"):
        _, rounds, salt, _ = stored.split("$")
        candidate = _hash_password(password, salt=salt, rounds=int(rounds))
    else:
        # Пароли, созданные ранними локальными сборками.
        candidate = hashlib.sha256(f"dynasty_demo_salt_v1:{password}".encode()).hexdigest()
    return secrets.compare_digest(candidate, stored)


def _configure_staff(conn: sqlite3.Connection) -> None:
    """Пароль оператора сохраняется при перезапуске без переменной окружения."""
    if config.FOOD_STAFF_PASSWORD is None:
        return
    password = config.FOOD_STAFF_PASSWORD.strip()
    if not 2 <= len(password) <= 64:
        raise ValueError("FOOD_STAFF_PASSWORD должен содержать от 2 до 64 символов")
    row = conn.execute("SELECT password_hash FROM users WHERE username = 'staff'").fetchone()
    if row and not _password_matches(password, row["password_hash"]):
        conn.execute("UPDATE users SET password_hash = ? WHERE username = 'staff'", (_hash_password(password),))
        conn.execute("DELETE FROM sessions WHERE username = 'staff'")


def get_db_path() -> Path:
    return DB_PATH


@contextmanager
def get_conn(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('student', 'staff'))
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS campuses (
                id TEXT PRIMARY KEY,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                address TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS canteens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campus_id TEXT NOT NULL REFERENCES campuses(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                location_hint TEXT NOT NULL,
                capacity INTEGER NOT NULL CHECK(capacity >= 1),
                occupied INTEGER NOT NULL DEFAULT 0 CHECK(occupied >= 0),
                source TEXT NOT NULL DEFAULT 'seed',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS occupancy_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canteen_id INTEGER NOT NULL REFERENCES canteens(id) ON DELETE CASCADE,
                occupied INTEGER NOT NULL CHECK(occupied >= 0),
                capacity INTEGER NOT NULL CHECK(capacity >= 1),
                day_of_week INTEGER NOT NULL CHECK(day_of_week BETWEEN 0 AND 6),
                hour INTEGER NOT NULL CHECK(hour BETWEEN 0 AND 23),
                source TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_logs_canteen_dow_hour
                ON occupancy_logs(canteen_id, day_of_week, hour);
            """
        )
        _seed_if_empty(conn)
        _configure_staff(conn)


def _seed_if_empty(conn: sqlite3.Connection) -> None:
    user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0:
        conn.executemany(
            "INSERT INTO users(username, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
            [
                ("student", _hash_password("student123"), "Студент", "student"),
                ("staff", _hash_password((config.FOOD_STAFF_PASSWORD or "staff123").strip()), "Оператор буфета", "staff"),
            ],
        )

    campus_count = conn.execute("SELECT COUNT(*) FROM campuses").fetchone()[0]
    if campus_count == 0:
        conn.executemany(
            "INSERT INTO campuses(id, code, name, address) VALUES (?, ?, ?, ?)",
            [
                ("v78", "В-78", "Кампус на Вернадского, 78", "пр-т Вернадского, д. 78"),
                ("s20", "С-20", "Кампус на Стромынке, 20", "ул. Стромынка, д. 20"),
                ("mp1", "МП-1", "Кампус на Малой Пироговской, 1", "ул. Малая Пироговская, д. 1"),
            ],
        )

    canteen_count = conn.execute("SELECT COUNT(*) FROM canteens").fetchone()[0]
    if canteen_count == 0:
        now = utc_now_iso()
        seed_canteens = [
            ("v78", "Столовая №1", "Главный корпус, 2 этаж", 120, 46, "camera_sim", now),
            ("v78", "Буфет у главного входа", "Холл 1 этажа, правое крыло", 45, 38, "camera_sim", now),
            ("s20", "Столовая корпуса С-20", "Цокольный этаж, зал А", 90, 52, "camera_sim", now),
            ("s20", "Кофейня у ауд. 204 (новая)", "2 этаж, переход", 24, 5, "manual_init", now),
            ("mp1", "Буфет МП-1", "1 этаж, рядом с библиотекой", 50, 18, "camera_sim", now),
        ]
        conn.executemany(
            """
            INSERT INTO canteens(campus_id, name, location_hint, capacity, occupied, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            seed_canteens,
        )

        # Заполняем реалистичную тестовую историю загруженности для прогноза «Когда людно»
        # Для точки #4 («Кофейня у ауд. 204 (новая)») оставляем всего 2 замера —
        # чтобы в демо можно было показать заглушку при недостатке данных!
        # Профили по часам 9..18 (доля заполненности 0..1)
        hourly_profiles = {
            1: {9: 0.25, 10: 0.42, 11: 0.58, 12: 0.90, 13: 0.72, 14: 0.85, 15: 0.48, 16: 0.30, 17: 0.22, 18: 0.15},
            2: {9: 0.40, 10: 0.68, 11: 0.55, 12: 0.92, 13: 0.60, 14: 0.80, 15: 0.52, 16: 0.35, 17: 0.20, 18: 0.12},
            3: {9: 0.20, 10: 0.35, 11: 0.50, 12: 0.84, 13: 0.88, 14: 0.65, 15: 0.38, 16: 0.26, 17: 0.18, 18: 0.10},
            5: {9: 0.30, 10: 0.55, 11: 0.45, 12: 0.78, 13: 0.86, 14: 0.58, 15: 0.34, 16: 0.22, 17: 0.16, 18: 0.10},
        }
        day_multipliers = {0: 1.00, 1: 0.96, 2: 1.04, 3: 0.98, 4: 0.85, 5: 0.55}

        rows_to_insert = []
        base_dt = datetime.now() - timedelta(days=14)
        canteens_map = {
            r["id"]: r["capacity"]
            for r in conn.execute("SELECT id, capacity FROM canteens").fetchall()
        }

        for canteen_id, profile in hourly_profiles.items():
            cap = canteens_map[canteen_id]
            for dow, mult in day_multipliers.items():
                for hour, ratio in profile.items():
                    # По 2 исторических замера на каждый час каждого учебного дня
                    for week_idx, jitter in enumerate((-0.04, 0.04)):
                        occ = int(round(cap * max(0.05, min(0.98, ratio * mult + jitter))))
                        occ = max(0, min(occ, cap))
                        rec_dt = (base_dt + timedelta(days=dow + week_idx * 7)).replace(
                            hour=hour, minute=15, second=0, microsecond=0
                        )
                        rows_to_insert.append(
                            (canteen_id, occ, cap, dow, hour, "historical_seed", rec_dt.isoformat(timespec="seconds"))
                        )

        # Точка #4 — всего 2 замера (меньше MIN_FORECAST_SAMPLES = 5) для демонстрации заглушки
        if 4 in canteens_map:
            cap4 = canteens_map[4]
            rows_to_insert.append((4, 4, cap4, 0, 12, "manual_init", now))
            rows_to_insert.append((4, 6, cap4, 0, 13, "manual_init", now))

        conn.executemany(
            """
            INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, source, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )


def authenticate_user(username: str, password: str, db_path: Optional[Path] = None) -> Optional[dict]:
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT username, password_hash, display_name, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if not row:
            return None
        if not _password_matches(password, row["password_hash"]):
            return None
        token = secrets.token_urlsafe(24)
        conn.execute(
            "INSERT INTO sessions(token, username, created_at) VALUES (?, ?, ?)",
            (token, row["username"], utc_now_iso()),
        )
        return {
            "token": token,
            "user": {
                "username": row["username"],
                "display_name": row["display_name"],
                "role": row["role"],
            },
        }


def get_user_by_token(token: str, db_path: Optional[Path] = None) -> Optional[dict]:
    if not token:
        return None
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT u.username, u.display_name, u.role
            FROM sessions s
            JOIN users u ON u.username = s.username
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            return None
        return dict(row)


def delete_session(token: str, db_path: Optional[Path] = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def list_campuses(db_path: Optional[Path] = None) -> list[dict]:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT id, code, name, address FROM campuses ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def _format_canteen_row(row: sqlite3.Row, active_stream_ids: set[int]) -> dict:
    cap = max(1, int(row["capacity"]))
    occ = max(0, min(int(row["occupied"]), cap))
    status, label, pct = compute_status(occ, cap)
    return {
        "id": row["id"],
        "campus_id": row["campus_id"],
        "campus_code": row["campus_code"],
        "name": row["name"],
        "location_hint": row["location_hint"],
        "capacity": cap,
        "occupied": occ,
        "free": cap - occ,
        "occupancy_pct": pct,
        "status": status,
        "status_label": label,
        "source": row["source"],
        "stream_active": row["id"] in active_stream_ids,
        "updated_at": row["updated_at"],
    }


def list_canteens(
    campus_id: Optional[str] = None,
    active_stream_ids: Optional[set[int]] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    active = active_stream_ids or set()
    with get_conn(db_path) as conn:
        if campus_id:
            rows = conn.execute(
                """
                SELECT c.*, p.code AS campus_code
                FROM canteens c
                JOIN campuses p ON p.id = c.campus_id
                WHERE c.campus_id = ?
                ORDER BY c.id
                """,
                (campus_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT c.*, p.code AS campus_code
                FROM canteens c
                JOIN campuses p ON p.id = c.campus_id
                ORDER BY c.campus_id, c.id
                """
            ).fetchall()
        return [_format_canteen_row(r, active) for r in rows]


def get_canteen(
    canteen_id: int,
    active_stream_ids: Optional[set[int]] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    active = active_stream_ids or set()
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT c.*, p.code AS campus_code
            FROM canteens c
            JOIN campuses p ON p.id = c.campus_id
            WHERE c.id = ?
            """,
            (canteen_id,),
        ).fetchone()
        if not row:
            return None
        return _format_canteen_row(row, active)


def create_canteen(
    campus_id: str,
    name: str,
    location_hint: str,
    capacity: int,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    with get_conn(db_path) as conn:
        campus = conn.execute("SELECT id FROM campuses WHERE id = ?", (campus_id,)).fetchone()
        if not campus:
            return None
        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO canteens(campus_id, name, location_hint, capacity, occupied, source, updated_at)
            VALUES (?, ?, ?, ?, 0, 'created', ?)
            """,
            (campus_id, name, location_hint, capacity, now),
        )
        new_id = cur.lastrowid
    return get_canteen(int(new_id), db_path=db_path)


def update_canteen_occupancy(
    canteen_id: int,
    raw_detected_people: int,
    source: str,
    record_log: bool = True,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """
    Обновляет число занятых мест с жёстким ограничением границ:
    0 <= occupied <= capacity.
    В БД записывается только обезличенное число (без фото и ПДн).
    """
    now_dt = datetime.now()
    now_iso = now_dt.isoformat(timespec="seconds")
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT id, capacity FROM canteens WHERE id = ?", (canteen_id,)).fetchone()
        if not row:
            return None
        cap = max(1, int(row["capacity"]))
        clamped = max(0, min(int(raw_detected_people), cap))
        conn.execute(
            "UPDATE canteens SET occupied = ?, source = ?, updated_at = ? WHERE id = ?",
            (clamped, source, now_iso, canteen_id),
        )
        if record_log:
            conn.execute(
                """
                INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, source, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (canteen_id, clamped, cap, now_dt.weekday(), now_dt.hour, source, now_iso),
            )
    return get_canteen(canteen_id, db_path=db_path)


def update_canteen_capacity(
    canteen_id: int,
    new_capacity: int,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Меняет вместимость точки и при необходимости подрезает occupied <= new_capacity."""
    now_iso = utc_now_iso()
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT id, occupied FROM canteens WHERE id = ?", (canteen_id,)).fetchone()
        if not row:
            return None
        clamped_occ = max(0, min(int(row["occupied"]), new_capacity))
        conn.execute(
            "UPDATE canteens SET capacity = ?, occupied = ?, updated_at = ? WHERE id = ?",
            (new_capacity, clamped_occ, now_iso, canteen_id),
        )
    return get_canteen(canteen_id, db_path=db_path)
