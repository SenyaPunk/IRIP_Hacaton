import hashlib
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Iterator, Optional

from app import config
from app.config import DB_PATH
from app.models import compute_status, now_iso, now_local, parse_time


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
    password = (config.FOOD_STAFF_PASSWORD or "").strip()
    if config.PUBLIC_MODE and (not password or password == "staff123"):
        raise ValueError("Для публичного запуска задайте отдельный пароль оператора в FOOD_STAFF_PASSWORD.")
    if config.FOOD_STAFF_PASSWORD is not None and not 2 <= len(password) <= 64:
        raise ValueError("FOOD_STAFF_PASSWORD должен содержать от 2 до 64 символов")
    row = conn.execute("SELECT password_hash FROM users WHERE username = 'staff'").fetchone()
    if not row:
        conn.execute(
            "INSERT INTO users(username, password_hash, display_name, role) VALUES ('staff', ?, ?, 'staff')",
            (_hash_password(password or "staff123"), "Оператор буфета"),
        )
    elif password and not _password_matches(password, row["password_hash"]):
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

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        _migrate_columns(conn)
        _seed_if_empty(conn)
        _upgrade_v78_points(conn)
        _refresh_demo_history(conn)
        _configure_staff(conn)
        _prune(conn)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_columns(conn: sqlite3.Connection) -> None:
    """Обновление сессий и столбцов прошлых стендов."""
    # Ранее token_urlsafe(24) хранился открыто (32 символа). SHA-256 в hex занимает 64.
    old_tokens = conn.execute("SELECT token FROM sessions WHERE length(token) = 32").fetchall()
    conn.executemany(
        "UPDATE sessions SET token = ? WHERE token = ?",
        [(session_hash(row["token"]), row["token"]) for row in old_tokens],
    )
    canteens = _columns(conn, "canteens")
    for name, ddl in (
        ("position", "INTEGER NOT NULL DEFAULT 100"),
        ("queue", "INTEGER CHECK(queue >= 0)"),
        ("queue_source", "TEXT"),
        ("queue_updated_at", "TEXT"),
    ):
        if name not in canteens:
            conn.execute(f"ALTER TABLE canteens ADD COLUMN {name} {ddl}")
    logs = _columns(conn, "occupancy_logs")
    if "minute" not in logs:
        conn.execute("ALTER TABLE occupancy_logs ADD COLUMN minute INTEGER NOT NULL DEFAULT 0")
        # Минуту прошлых замеров берём из времени записи «2026-12-15T12:34:56».
        conn.execute(
            "UPDATE occupancy_logs SET minute = CAST(substr(recorded_at, 15, 2) AS INTEGER) "
            "WHERE length(recorded_at) >= 16"
        )
    if "queue" not in logs:
        conn.execute("ALTER TABLE occupancy_logs ADD COLUMN queue INTEGER")


def _prune(conn: sqlite3.Connection) -> None:
    """Замеры старше полугода и истёкшие сессии не нужны. Придуманную историю не трогаем."""
    border = (now_local() - timedelta(days=config.KEEP_LOGS_DAYS)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM occupancy_logs WHERE source != 'historical_seed' AND recorded_at < ?", (border,))
    expired = (now_local() - timedelta(hours=config.SESSION_TTL_HOURS)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM sessions WHERE created_at < ?", (expired,))


def _seed_if_empty(conn: sqlite3.Connection) -> None:
    if config.PUBLIC_MODE:
        conn.execute("DELETE FROM sessions WHERE username = 'student'")
    elif not conn.execute("SELECT 1 FROM users WHERE username = 'student'").fetchone():
        conn.execute(
            "INSERT INTO users(username, password_hash, display_name, role) VALUES ('student', ?, ?, 'student')",
            (_hash_password("student123"), "Студент"),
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
        now = now_iso()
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

        # Точка «Кофейня» — всего 2 замера (меньше MIN_FORECAST_SAMPLES), чтобы в демо была видна заглушка.
        coffee = conn.execute("SELECT id, capacity FROM canteens WHERE name LIKE 'Кофейня%'").fetchone()
        if coffee:
            stamp = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
            conn.executemany(
                """
                INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, minute, source, recorded_at)
                VALUES (?, ?, ?, ?, ?, 0, 'manual_init', ?)
                """,
                [(coffee["id"], occupied, coffee["capacity"], 0, hour, stamp.replace(hour=hour).isoformat())
                 for occupied, hour in ((4, 12), (6, 13))],
            )


# Точки питания В-78: прежнее название (для баз прошлых стендов), новое, где находится, мест, порядок.
# Юник — бывшие кафе этажей 1 и −1 с общим меню. Панадас-кафе, Столовая и столовая корпуса Б — отдельные точки со своим меню.
V78_POINTS = [
    (("Юник · 1 этаж", "Буфет у главного входа"), "Юник (1 этаж)", "Холл 1 этажа, у главного входа", 45, 1),
    (("Юник · −1 этаж", "Столовая №1"), "Юник (-1 этаж)", "Этаж −1, у гардероба", 120, 2),
    (("Панда-кафе",), "Панадас-кафе", "1 этаж, левое крыло", 40, 3),
    ((), "Столовая", "Этаж −1, центральный зал", 150, 4),
    (("Корпус Б",), "Столовая (корпус Б)", "1 этаж, обеденный зал", 80, 5),
]
# Доля занятых мест по часам 9..18 для придуманной истории «Когда людно».
DEMO_PROFILES = {
    "Юник (-1 этаж)": {9: 0.25, 10: 0.42, 11: 0.58, 12: 0.90, 13: 0.72, 14: 0.85, 15: 0.48, 16: 0.30, 17: 0.22, 18: 0.15},
    "Юник (1 этаж)": {9: 0.40, 10: 0.68, 11: 0.55, 12: 0.92, 13: 0.60, 14: 0.80, 15: 0.52, 16: 0.35, 17: 0.20, 18: 0.12},
    "Столовая корпуса С-20": {9: 0.20, 10: 0.35, 11: 0.50, 12: 0.84, 13: 0.88, 14: 0.65, 15: 0.38, 16: 0.26, 17: 0.18, 18: 0.10},
    "Буфет МП-1": {9: 0.30, 10: 0.55, 11: 0.45, 12: 0.78, 13: 0.86, 14: 0.58, 15: 0.34, 16: 0.22, 17: 0.16, 18: 0.10},
    "Панадас-кафе": {9: 0.15, 10: 0.30, 11: 0.55, 12: 0.95, 13: 0.80, 14: 0.70, 15: 0.45, 16: 0.35, 17: 0.25, 18: 0.15},
    "Столовая": {9: 0.20, 10: 0.25, 11: 0.45, 12: 0.92, 13: 0.95, 14: 0.75, 15: 0.40, 16: 0.25, 17: 0.15, 18: 0.10},
    "Столовая (корпус Б)": {9: 0.18, 10: 0.32, 11: 0.50, 12: 0.88, 13: 0.84, 14: 0.62, 15: 0.42, 16: 0.30, 17: 0.20, 18: 0.12},
}
DAY_MULTIPLIERS = {0: 1.00, 1: 0.96, 2: 1.04, 3: 0.98, 4: 0.85, 5: 0.55}
# Перемены РТУ МИРЭА (минуты от полуночи): короткие по 10 минут и две большие по 30.
BREAKS = [(10 * 60 + 30, 10 * 60 + 40, 0.15), (12 * 60 + 10, 12 * 60 + 40, 0.40),
          (14 * 60 + 10, 14 * 60 + 20, 0.15), (15 * 60 + 50, 16 * 60 + 20, 0.35),
          (17 * 60 + 50, 18 * 60, 0.10)]
DEMO_HISTORY_VERSION = "2"


def demo_ratio(profile: dict[int, float], start_minute: int, slot: int = 15) -> float:
    """Загрузка отрезка: средняя за час, на переменах выше, во время пар чуть ниже."""
    base = profile[start_minute // 60]
    boost = 0.0
    for begin, end, extra in BREAKS:
        overlap = max(0, min(end, start_minute + slot) - max(begin, start_minute))
        boost += extra * overlap / slot
    return base * (0.85 + boost)


def _history_rows(canteen_id: int, capacity: int, profile: dict[int, float]) -> list[tuple]:
    """Два прошлых учебных дня на каждый день недели, замер на каждые 15 минут с 9:00 до 19:00."""
    rows = []
    today = now_local().replace(second=0, microsecond=0)
    for dow, mult in DAY_MULTIPLIERS.items():
        # Тот же день недели одну и две недели назад.
        day = today - timedelta(days=(today.weekday() - dow) % 7 or 7)
        for week_idx, jitter in enumerate((-0.04, 0.04)):
            date = day - timedelta(days=7 * week_idx)
            for start in range(9 * 60, 19 * 60, config.FORECAST_SLOT_MINUTES):
                ratio = demo_ratio(profile, start, config.FORECAST_SLOT_MINUTES) * mult + jitter
                occ = max(0, min(int(round(capacity * max(0.04, min(0.97, ratio)))), capacity))
                stamp = date.replace(hour=start // 60, minute=start % 60 + 7)
                rows.append((canteen_id, occ, capacity, dow, stamp.hour, stamp.minute, "historical_seed",
                             stamp.isoformat(timespec="seconds")))
    return rows


def _refresh_demo_history(conn: sqlite3.Connection) -> None:
    """Придуманная история с шагом 15 минут. Старую почасовую заменяем один раз; настоящие замеры не трогаем."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'demo_history'").fetchone()
    if row and row["value"] == DEMO_HISTORY_VERSION:
        # При первом запуске без примеров версия записывалась даже для пустой истории.
        if not config.DEMO_HISTORY or conn.execute(
            "SELECT 1 FROM occupancy_logs WHERE source = 'historical_seed' LIMIT 1"
        ).fetchone():
            return
    conn.execute("DELETE FROM occupancy_logs WHERE source = 'historical_seed'")
    if config.DEMO_HISTORY:
        for canteen in conn.execute("SELECT id, name, capacity FROM canteens").fetchall():
            profile = DEMO_PROFILES.get(canteen["name"])
            if profile:
                conn.executemany(
                    """
                    INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, minute, source,
                                               recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    _history_rows(canteen["id"], canteen["capacity"], profile),
                )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('demo_history', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (DEMO_HISTORY_VERSION,),
    )


def _upgrade_v78_points(conn: sqlite3.Connection) -> None:
    """Переименовать кафе В-78 в «Юник» и добавить Панадас-кафе, Столовую и столовую корпуса Б. Повторный запуск ничего не меняет."""
    if conn.execute("SELECT 1 FROM campuses WHERE id = 'v78'").fetchone() is None:
        return
    for previous, name, hint, capacity, position in V78_POINTS:
        for candidate in (name, *previous):
            row = conn.execute("SELECT id FROM canteens WHERE campus_id = 'v78' AND name = ?", (candidate,)).fetchone()
            if row is not None:
                break
        if row is not None:
            conn.execute("UPDATE canteens SET name = ?, location_hint = ?, position = ? WHERE id = ?",
                         (name, hint, position, row["id"]))
            continue
        occupied = int(capacity * 0.3)
        cur = conn.execute(
            """
            INSERT INTO canteens(campus_id, name, location_hint, capacity, occupied, source, updated_at, position)
            VALUES ('v78', ?, ?, ?, ?, 'camera_sim', ?, ?)
            """,
            (name, hint, capacity, occupied, now_iso(), position),
        )
        profile = DEMO_PROFILES.get(name)
        if profile and config.DEMO_HISTORY:
            conn.executemany(
                """
                INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, minute, source,
                                           recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                _history_rows(cur.lastrowid, capacity, profile),
            )


def session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_session(conn: sqlite3.Connection, user: dict) -> dict:
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions(token, username, created_at) VALUES (?, ?, ?)",
        (session_hash(token), user["username"], now_iso()),
    )
    return {"token": token, "user": user}


def register_student(username: str, password: str, display_name: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Создать личную запись и первую сессию в одной транзакции. При повторе адреса вернуть None."""
    user = {"username": username.strip().lower(), "display_name": display_name, "role": "student"}
    password_hash = _hash_password(password)
    with get_conn(db_path) as conn:
        inserted = conn.execute(
            "INSERT INTO users(username, password_hash, display_name, role) VALUES (?, ?, ?, 'student') "
            "ON CONFLICT(username) DO NOTHING",
            (user["username"], password_hash, display_name),
        )
        return _new_session(conn, user) if inserted.rowcount else None


def authenticate_user(username: str, password: str, db_path: Optional[Path] = None) -> Optional[dict]:
    username = username.strip().lower()
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT username, password_hash, display_name, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if not row or (config.PUBLIC_MODE and username == "student"):
            # Не выдавать отсутствующий адрес мгновенным ответом.
            _hash_password(password)
            return None
        if not _password_matches(password, row["password_hash"]):
            return None
        return _new_session(conn, {key: row[key] for key in ("username", "display_name", "role")})


def get_user_by_token(token: str, db_path: Optional[Path] = None) -> Optional[dict]:
    if not token:
        return None
    digest = session_hash(token)
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT u.username, u.display_name, u.role, s.created_at
            FROM sessions s
            JOIN users u ON u.username = s.username
            WHERE s.token = ?
            """,
            (digest,),
        ).fetchone()
        if not row:
            return None
        expired = now_local() - parse_time(row["created_at"]) >= timedelta(hours=config.SESSION_TTL_HOURS)
        if expired or (config.PUBLIC_MODE and row["username"] == "student"):
            conn.execute("DELETE FROM sessions WHERE token = ?", (digest,))
            return None
        return {key: row[key] for key in ("username", "display_name", "role")}


def delete_session(token: str, db_path: Optional[Path] = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (session_hash(token),))


def list_campuses(db_path: Optional[Path] = None) -> list[dict]:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT id, code, name, address FROM campuses ORDER BY id").fetchall()
        return [dict(r) for r in rows]


Streams = Optional[dict[int, dict] | set[int]]


def _streams(value: Streams) -> dict[int, dict]:
    """Состояние камер по точкам. Старый вызов передавал только номера точек с активным потоком."""
    if not value:
        return {}
    if isinstance(value, dict):
        return value
    return {canteen_id: {} for canteen_id in value}


def _age(value: str | None, now) -> Optional[int]:
    if not value:
        return None
    try:
        return max(0, int((now - parse_time(value)).total_seconds()))
    except ValueError:
        return None


def _format_canteen_row(row: sqlite3.Row, streams: dict[int, dict], now=None) -> dict:
    now = now or now_local()
    cap = max(1, int(row["capacity"]))
    occ = max(0, min(int(row["occupied"]), cap))
    status, label, pct = compute_status(occ, cap)
    stream = streams.get(row["id"])
    age = _age(row["updated_at"], now) or 0
    # Только замер зала обновляет updated_at, даже если число людей не изменилось.
    # Общее состояние потоков может отражать лишь работающую камеру очереди.
    stale = age > config.OCCUPANCY_STALE_SEC
    queue_age = _age(row["queue_updated_at"], now)
    queue = row["queue"]
    if queue is None or queue_age is None or queue_age > config.QUEUE_STALE_SEC:
        queue = None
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
        "stream_active": stream is not None,
        "updated_at": parse_time(row["updated_at"]).isoformat(timespec="seconds"),
        "age_sec": age,
        "stale": stale,
        "queue": queue,
        "queue_age_sec": queue_age if queue is not None else None,
        "queue_updated_at": parse_time(row["queue_updated_at"]).isoformat(timespec="seconds") if queue is not None else None,
        "stream_state": stream.get("state") if stream else None,
        "stream_message": stream.get("message") if stream else None,
        "streams": sorted(stream.get("targets", [])) if stream else [],
    }


CANTEEN_QUERY = """
    SELECT c.*, p.code AS campus_code
    FROM canteens c
    JOIN campuses p ON p.id = c.campus_id
"""


def list_canteens(
    campus_id: Optional[str] = None,
    active_stream_ids: Streams = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    streams = _streams(active_stream_ids)
    now = now_local()
    with get_conn(db_path) as conn:
        if campus_id:
            rows = conn.execute(CANTEEN_QUERY + " WHERE c.campus_id = ? ORDER BY c.position, c.id", (campus_id,))
        else:
            rows = conn.execute(CANTEEN_QUERY + " ORDER BY c.campus_id, c.position, c.id")
        return [_format_canteen_row(r, streams, now) for r in rows.fetchall()]


def get_canteen(
    canteen_id: int,
    active_stream_ids: Streams = None,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    with get_conn(db_path) as conn:
        row = conn.execute(CANTEEN_QUERY + " WHERE c.id = ?", (canteen_id,)).fetchone()
        if not row:
            return None
        return _format_canteen_row(row, _streams(active_stream_ids))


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
        cur = conn.execute(
            """
            INSERT INTO canteens(campus_id, name, location_hint, capacity, occupied, source, updated_at)
            VALUES (?, ?, ?, ?, 0, 'created', ?)
            """,
            (campus_id, name, location_hint, capacity, now_iso()),
        )
        new_id = cur.lastrowid
    return get_canteen(int(new_id), db_path=db_path)


def update_canteen_occupancy(
    canteen_id: int,
    raw_detected_people: int,
    source: str,
    record_log: bool = True,
    db_path: Optional[Path] = None,
    *,
    target: str = "hall",
) -> Optional[dict]:
    """
    Записывает замер. target="hall" — занятые места (0 <= occupied <= capacity),
    target="queue" — люди в очереди у кассы. В БД попадает только обезличенное число.
    В историю пишется замер зала вместе с текущей очередью, если она свежая.
    """
    now_dt = now_local()
    stamp = now_dt.isoformat(timespec="seconds")
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT id, capacity, queue, queue_updated_at FROM canteens WHERE id = ?", (canteen_id,)
        ).fetchone()
        if not row:
            return None
        if target == "queue":
            queue = max(0, min(int(raw_detected_people), config.MAX_QUEUE))
            conn.execute(
                "UPDATE canteens SET queue = ?, queue_source = ?, queue_updated_at = ? WHERE id = ?",
                (queue, source, stamp, canteen_id),
            )
        else:
            cap = max(1, int(row["capacity"]))
            clamped = max(0, min(int(raw_detected_people), cap))
            conn.execute(
                "UPDATE canteens SET occupied = ?, source = ?, updated_at = ? WHERE id = ?",
                (clamped, source, stamp, canteen_id),
            )
            if record_log:
                queue_age = _age(row["queue_updated_at"], now_dt)
                queue = row["queue"] if queue_age is not None and queue_age <= config.QUEUE_STALE_SEC else None
                conn.execute(
                    """
                    INSERT INTO occupancy_logs(canteen_id, occupied, capacity, day_of_week, hour, minute, queue,
                                               source, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (canteen_id, clamped, cap, now_dt.weekday(), now_dt.hour, now_dt.minute, queue, source, stamp),
                )
    return get_canteen(canteen_id, db_path=db_path)


def update_canteen_capacity(
    canteen_id: int,
    new_capacity: int,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Меняет вместимость точки и при необходимости подрезает occupied <= new_capacity.
    Время замера не трогаем: смена числа мест не делает старый замер свежим."""
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT id, occupied FROM canteens WHERE id = ?", (canteen_id,)).fetchone()
        if not row:
            return None
        clamped_occ = max(0, min(int(row["occupied"]), new_capacity))
        conn.execute(
            "UPDATE canteens SET capacity = ?, occupied = ? WHERE id = ?",
            (new_capacity, clamped_occ, canteen_id),
        )
    return get_canteen(canteen_id, db_path=db_path)
