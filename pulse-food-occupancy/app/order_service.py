"""Встроенный предзаказ. Данные и права ограничены выбранным корпусом."""
import asyncio
import logging
import os
import secrets
import time
from contextlib import AsyncExitStack, contextmanager
from datetime import timedelta
from importlib.resources import files
from pathlib import Path

from fastapi import Request
from starlette.responses import JSONResponse

from app import config, database
from app.time_utils import parse_moscow_time
from app.auth import account_id, order_guest, require_staff, resolve_user, test_tools_allowed
from app.config import DATA_DIR

log = logging.getLogger(__name__)
CAMPUSES = ("v78", "s20", "mp1")
TEST_PATHS = {"/api/v1/demo/clock", "/api/v1/demo/reset", "/api/v1/demo/rush"}


def order_enabled(campus: str) -> bool:
    return campus in CAMPUSES and campus in config.ORDER_CAMPUS_IDS


@contextmanager
def _windows_postgres(data: Path):
    """Дождаться восстановления журнала после аварийного завершения приложения."""
    import pgserver
    from pgserver.utils import PostmasterInfo, find_suitable_port

    # get_server в pgserver 0.1.4 прерывает pg_ctl через 10 секунд и оставляет
    # в кеше сервер без адреса. Дадим самому PostgreSQL дождаться готовности.
    timeout = 180
    info = PostmasterInfo.read_from_pgdata(data)
    if info is not None and info.is_running():
        # Прежний запуск мог уже запустить сервер и прерваться во время recovery.
        deadline = time.monotonic() + timeout
        while info.status != "ready":
            if time.monotonic() >= deadline:
                raise TimeoutError("PostgreSQL не завершил восстановление")
            time.sleep(0.25)
            info = PostmasterInfo.read_from_pgdata(data)
            if info is None or not info.is_running():
                raise RuntimeError("PostgreSQL остановился во время восстановления")
        yield info.get_uri(database="postgres")
        return  # Подключились к уже запущенному серверу, не останавливаем его.

    # Лог внутри PGDATA мешает fsync при восстановлении на Windows (sharing violation).
    port = find_suitable_port("127.0.0.1")
    pgserver.pg_ctl(["-w", "-t", str(timeout), "-o", f"-h 127.0.0.1 -p {port}",
                     "-l", str(data.parent / "postgres.log"), "start"], pgdata=data)
    try:
        yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    finally:
        pgserver.pg_ctl(["-w", "-t", str(timeout), "-m", "fast", "stop"], pgdata=data)


def _databases(directory: Path, stack: AsyncExitStack):
    external = {campus: os.getenv("FOOD_DATABASE_" + campus.upper())
                for campus in CAMPUSES if order_enabled(campus)}
    if any(external.values()):
        if not all(external.values()) or len(set(external.values())) != len(external):
            raise RuntimeError("Укажите отдельное подключение PostgreSQL для каждого корпуса.")
        return external

    import pgserver
    import psycopg
    from psycopg import sql
    from sqlalchemy.engine import make_url

    # В сборке pgserver для Windows нет базы часовых поясов PostgreSQL.
    # Берём тот же TZif, которым пользуется ZoneInfo сервера заказов.
    if os.name == "nt":
        zone = Path(pgserver.__file__).parent / "pginstall/share/postgresql/timezone/Europe/Moscow"
        if not zone.exists():
            zone.parent.mkdir(parents=True, exist_ok=True)
            zone.write_bytes(files("tzdata.zoneinfo.Europe").joinpath("Moscow").read_bytes())

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = directory / "pgdata"
    key = directory / "postgres.key"
    if not key.exists():
        with key.open("x", encoding="ascii") as f:
            os.chmod(key, 0o600)
            f.write(secrets.token_hex(32))
    password = key.read_text(encoding="ascii")
    if not (data / "PG_VERSION").exists():
        pgserver.initdb(["--auth=scram-sha-256", "--encoding=UTF8", "--locale=C",
                         "-U", "postgres", "--pwfile", str(key)], pgdata=data)
    if os.name == "nt":
        uri = stack.enter_context(_windows_postgres(data))
    else:
        uri = stack.enter_context(pgserver.get_server(data)).get_uri("postgres")
    url = make_url(uri).set(password=password)
    urls = {}
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as conn:
        for campus in CAMPUSES:
            if not order_enabled(campus):
                continue
            name = "food_" + campus
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", [name]).fetchone():
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            urls[campus] = url.set(database=name, drivername="postgresql+psycopg").render_as_string(hide_password=False)
    return urls


def _bridge_user(request: Request):
    """Владельца заказа определяет сервер. Гостевой режим доступен на локальном стенде."""
    from sqlalchemy import text
    from preorder.auth import TokenUser
    from preorder.errors import AppError

    account = request.headers.get("x-food-account", "student-1")
    if account == "student-1":
        user = resolve_user(request)
        # Общие справочники нужны и оператору. Они не требуют студенческого профиля.
        public_catalog = request.method == "GET" and request.scope["route"].path in {
            "/api/v1/menu", "/api/v1/cafes", "/api/v1/halls", "/api/v1/breaks",
        }
        if user and user["role"] != "student":
            if public_catalog:
                return TokenUser(id=0, role="student", cafe_id=None)
            raise AppError("forbidden", "Для заказа нужен профиль студента.")
        account = account_id(user) if user else (None if config.PUBLIC_MODE else order_guest(request))
        expected = request.headers.get("x-expected-account")
        if expected and account != expected:
            raise AppError("unauthorized", "Аккаунт изменился. Обновите страницу.")
        if account is None:
            if public_catalog:
                return TokenUser(id=0, role="student", cafe_id=None)
            raise AppError("unauthorized", "Войдите в аккаунт, чтобы открыть заказы.")
    else:
        require_staff(request)
        if account != "service-admin" and not account.startswith(("cook-", "cashier-", "admin-")):
            raise AppError("forbidden", "Недоступная роль")
    query = text("SELECT id, role, cafe_id FROM users WHERE pulse_id=:account")
    params = {"account": account}
    with request.app.state.engine.begin() as conn:
        row = conn.execute(query, params).one_or_none()
        if row is None and account.startswith(("guest-", "user-")):
            # Меню, профиль и история могут загрузиться параллельно при первом открытии.
            conn.execute(text("INSERT INTO users (pulse_id, role) VALUES (:account, 'student') "
                              "ON CONFLICT (pulse_id) DO NOTHING"), params)
            row = conn.execute(query, params).one()
    if row is None:
        raise AppError("not_found", "В этом корпусе нет такой точки выдачи")
    return TokenUser(id=row.id, role=row.role, cafe_id=row.cafe_id)


def _sync_halls(campus, service):
    """Свежие замеры используются планировщиком для варианта «В зале» и лимита при длинной очереди."""
    from sqlalchemy import text

    from preorder.clock import real_now
    from preorder.domain.occupancy import (QUEUE_FRESH, READING_FRESH, Reading, latest_readings, save_queue,
                                           save_reading)
    from preorder.seed import CAFES

    now = real_now()
    settings, service_now = service.state.settings, service.state.clock.now()
    # Кафе предзаказа связаны с точками загруженности по названию: номера точек в SQLite у стендов разные.
    places = {p["name"]: p for p in database.list_canteens(campus)}
    with service.state.sessionmaker() as db:
        latest = latest_readings(db)
        seen = dict(db.execute(text("SELECT hall_code, queue_seen_at FROM cafes WHERE hall_code IS NOT NULL")).all())
        for _cafe, _point, _name, _floor, _counter, hall, _cooks, place_name in CAFES[campus]:
            place = places.get(place_name)
            if not place:
                continue
            # Очередь у кассы уменьшает лимит предзаказа, только если её посчитали только что.
            queue_at = place.get("queue_updated_at")
            queue_at = parse_moscow_time(queue_at) if queue_at else None
            fresh = queue_at is not None and now - queue_at <= QUEUE_FRESH
            queue = place.get("queue") if fresh else None
            measured = parse_moscow_time(place["updated_at"])
            hall_new = timedelta(0) <= now - measured <= READING_FRESH and not (
                hall in latest and latest[hall].measured_at >= measured)
            if hall_new:
                reading = Reading(hall, measured, place["capacity"], place["occupied"], queue)
                save_reading(db, reading, settings, now, service_now)
            elif queue is not None and (seen.get(hall) is None or queue_at > seen[hall] - timedelta(seconds=1)):
                # Своя камера у кассы: очередь доходит до кухни и без нового замера мест в зале.
                save_queue(db, hall, queue, settings, now, service_now)
        db.commit()


class Orders:
    """Один процесс PostgreSQL, отдельная БД на каждый подключённый корпус."""

    def __init__(self, directory: Path | None = None):
        self.directory = directory or Path(os.environ.get("PULSE_PREORDER_DATA", DATA_DIR / "preorder"))
        self.stack = AsyncExitStack()
        self.lock = asyncio.Lock()
        self.urls = {}
        self.apps = {}

    async def get(self, campus):
        async with self.lock:
            if campus not in self.apps:
                from preorder.auth import token_user
                from preorder.integration import running

                if not self.urls:
                    self.urls = await asyncio.to_thread(_databases, self.directory, self.stack)
                api = await self.stack.enter_async_context(
                    running(self.urls[campus], self.directory / campus, campus_id=campus,
                            allow_demo_clock=config.FOOD_TEST_TOOLS)
                )
                api.dependency_overrides[token_user] = _bridge_user
                self.apps[campus] = api
            return self.apps[campus]

    async def close(self):
        await self.stack.aclose()
        self.apps.clear()
        self.urls.clear()

    async def __call__(self, scope, receive, send):
        request = Request(scope)
        campus = request.path_params["campus_id"]
        path = scope["path"].removeprefix(scope["root_path"]).rstrip("/")
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return await JSONResponse({"detail": "Недоступно"}, status_code=403)(scope, receive, send)
        if (
            not order_enabled(campus)
            or path in ("/api/v1/demo/login", "/api/v1/me/token")
            or (path in TEST_PATHS and not test_tools_allowed(request))
        ):
            return await JSONResponse({"detail": "Не найдено"}, status_code=404)(scope, receive, send)
        try:
            api = await self.get(campus)
        except Exception:
            log.exception("Не удалось запустить предзаказ для %s", campus)
            return await JSONResponse({"detail": "Сервис заказов недоступен. Повторите попытку."},
                                      status_code=503)(scope, receive, send)
        if path in {"/api/v1/cafes", "/api/v1/quotes", "/api/v1/admin/load"}:
            try:
                await asyncio.to_thread(_sync_halls, campus, api)
            except Exception:
                log.exception("Нет свежих данных о залах %s", campus)
        async def send_private(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", b"private, no-store"))
            await send(message)

        await api(scope, receive, send_private)
