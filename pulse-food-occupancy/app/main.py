import re
from contextlib import asynccontextmanager
from datetime import time
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile as FormFile

from app import config
from app.auth import _extract_token, is_local_request, order_guest, require_staff, require_user, test_tools_allowed
from app.cv_counter import PRIVACY_NOTE, detector, stream_manager
from app.database import (
    authenticate_user,
    create_canteen,
    delete_session,
    get_canteen,
    init_db,
    list_campuses,
    list_canteens,
    update_canteen_capacity,
    update_canteen_occupancy,
)
from app.forecast import build_forecast
from app.order_service import Orders, order_enabled
from app.time_utils import moscow_now
from app.models import (
    CameraTestOut,
    CampusOut,
    CanteenCreateRequest,
    CanteenOut,
    CapacityUpdateRequest,
    DetectionResultOut,
    ForecastOut,
    LoginRequest,
    LoginResponse,
    ManualCountRequest,
    OperatorClockRequest,
    StreamStartRequest,
    UserInfo,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv"}


orders = Orders()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    try:
        yield
    finally:
        stream_manager.stop_all()
        await orders.close()


app = FastAPI(
    title="Пульс / Питание - Мониторинг загруженности столовых",
    description=(
        "Сервис учёта занятых и свободных мест по камерам/тестовому видео и прогноза «Когда людно». "
        "Команда «Династия», Кубок ИРИП (РТУ МИРЭА)."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.mount("/api/preorder/{campus_id}", orders, name="preorder")


@app.get("/", include_in_schema=False)
@app.get("/services", include_in_schema=False)
@app.get("/services/food", include_in_schema=False)
def serve_index(request: Request):
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="UI не найден")
    response = FileResponse(str(index_file))
    order_guest(request, response)
    return response


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    """Service Worker уведомлений о заказе. Лежит в корне, чтобы охватывать страницу «Питания»; запросы не перехватывает."""
    return FileResponse(str(STATIC_DIR / "push-sw.js"), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


BOARD_ID = re.compile(r"[a-z0-9-]{1,32}")


@app.get("/board/{campus_id}/{cafe_id}", include_in_schema=False)
def serve_board(campus_id: str, cafe_id: str):
    """Табло «Готовится | Готово к выдаче» для отдельного окна или телевизора у стойки. Вход не нужен."""
    if not BOARD_ID.fullmatch(cafe_id) or not order_enabled(campus_id):
        raise HTTPException(status_code=404, detail="Табло не найдено")
    return FileResponse(str(STATIC_DIR / "board.html"), headers={"Cache-Control": "no-store"})


@app.get("/board/{cafe_id}", include_in_schema=False)
def legacy_board(cafe_id: str):
    """Прежние адреса /board/floor-1 и /board/floor-minus-1 ведут на табло В-78."""
    if not BOARD_ID.fullmatch(cafe_id):
        raise HTTPException(status_code=404, detail="Табло не найдено")
    return RedirectResponse(f"/board/v78/{cafe_id}", status_code=307)


def _camera_test_allowed(request: Request) -> bool:
    return config.CAMERA_TEST_ENABLED and is_local_request(request)


def _operator_clock_allowed(request: Request) -> bool:
    return config.FOOD_OPERATOR_CLOCK and is_local_request(request)


@app.get("/api/health")
def health(request: Request, response: Response):
    return {
        "status": "ok",
        "server_now": moscow_now().isoformat(),
        "detector": detector.backend_name,
        "active_streams": sorted(stream_manager.active_ids()),
        "privacy": PRIVACY_NOTE,
        "camera_test_enabled": _camera_test_allowed(request),
        "operator_clock_enabled": _operator_clock_allowed(request),
        "test_tools_enabled": test_tools_allowed(request),
        "order_guest": order_guest(request, response),
    }


@app.post("/api/camera-test/count", response_model=CameraTestOut, include_in_schema=False)
async def camera_test_count(
    request: Request,
    mode: Literal["photo", "live"] = Query(default="photo"),
    crowded: bool = Query(default=False),
):
    """Локальный тест без записи в БД. Ожидается один JPEG в multipart-поле file."""
    if not _camera_test_allowed(request):
        raise HTTPException(status_code=404, detail="Проверка камеры недоступна.")

    # Ограничиваем весь запрос до разбора формы, чтобы Starlette не переносил кадр на диск.
    try:
        length = int(request.headers.get("content-length", ""))
    except ValueError:
        raise HTTPException(status_code=411, detail="Не указан размер кадра.")
    if length > config.MAX_CAMERA_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail="Размер запроса с кадром превышает 1 МБ.")
    async with request.form(max_files=1, max_fields=0) as form:
        frame = form.get("file")
        if not isinstance(frame, FormFile) or frame.content_type != "image/jpeg":
            raise HTTPException(status_code=415, detail="Передайте один кадр JPEG в поле file.")
        data = await frame.read()

    try:
        return await run_in_threadpool(
            detector.preview_camera_frame, data, live=(mode == "live"), crowded=crowded and mode == "live",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ============================ АВТОРИЗАЦИЯ ============================

@app.post("/api/auth/login", response_model=LoginResponse)
def login(payload: LoginRequest):
    result = authenticate_user(payload.username, payload.password)
    if not result:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль.",
        )
    return result


@app.get("/api/auth/me", response_model=UserInfo)
def me(user: dict = Depends(require_user)):
    return user


@app.post("/api/auth/logout")
def logout(user: dict = Depends(require_user), authorization: str | None = Header(default=None)):
    if authorization:
        delete_session(_extract_token(authorization))
    return {"ok": True, "username": user["username"]}


# ============================ ИСТОРИЯ 1: ЗАГРУЖЕННОСТЬ ============================

@app.get("/api/campuses", response_model=list[CampusOut])
def api_campuses():
    return [{**campus, "order_enabled": order_enabled(campus["id"])} for campus in list_campuses()]


@app.get("/api/canteens", response_model=list[CanteenOut])
def api_canteens(campus_id: Optional[str] = Query(default=None)):
    return list_canteens(campus_id=campus_id, active_stream_ids=stream_manager.active_ids())


@app.get("/api/canteens/{canteen_id}", response_model=CanteenOut)
def api_canteen_detail(canteen_id: int):
    item = get_canteen(canteen_id, active_stream_ids=stream_manager.active_ids())
    if not item:
        raise HTTPException(status_code=404, detail="Точка питания не найдена")
    return item


# ============================ ИСТОРИЯ 4: ПРОГНОЗ «КОГДА ЛЮДНО» ============================

@app.get("/api/canteens/{canteen_id}/forecast", response_model=ForecastOut)
def api_forecast(
    canteen_id: int,
    day_of_week: Optional[int] = Query(default=None, ge=0, le=6, description="0=Пн .. 6=Вс"),
):
    result = build_forecast(canteen_id, day_of_week)
    if result is None:
        raise HTTPException(status_code=404, detail="Точка питания не найдена")
    return result


# ============================ ВТОРАЯ РОЛЬ: ОПЕРАТОР (STAFF) ============================

async def _clock_service(campus_id: str, request: Request, response: Response, _: dict = Depends(require_staff)):
    if not _operator_clock_allowed(request) or not order_enabled(campus_id):
        raise HTTPException(status_code=404, detail="Настройка времени недоступна")
    response.headers["Cache-Control"] = "private, no-store"
    return (await orders.get(campus_id)).state


def _clock_info(service):
    return {
        "real_now": moscow_now(),
        "server_now": service.clock.now(),
        "clock_speed": service.clock.speed(),
        "temporary_until": service.clock.temporary_until(),
    }


@app.get("/api/operator/clock/{campus_id}")
async def operator_clock(service=Depends(_clock_service)):
    return await run_in_threadpool(_clock_info, service)


@app.post("/api/operator/clock/{campus_id}")
async def change_operator_clock(payload: OperatorClockRequest, service=Depends(_clock_service)):
    from preorder import clock

    if config.FOOD_TEST_TOOLS:
        # Ранее запущенный ускоренный сценарий не должен возобновиться после часа теста.
        from preorder.demo.clock import reset_demo_clock

        def clear_demo():
            with service.sessionmaker.begin() as db:
                reset_demo_clock(db)

        await run_in_threadpool(clear_demo)
    service.clock.set_temporary(time.fromisoformat(payload.time) if payload.time else None)
    with clock.use(service.clock):
        await service.hub.publish_clock()
    return await run_in_threadpool(_clock_info, service)


@app.post("/api/canteens", response_model=CanteenOut, status_code=status.HTTP_201_CREATED)
def api_create_canteen(payload: CanteenCreateRequest, _: dict = Depends(require_staff)):
    created = create_canteen(
        campus_id=payload.campus_id,
        name=payload.name,
        location_hint=payload.location_hint,
        capacity=payload.capacity,
    )
    if not created:
        raise HTTPException(status_code=404, detail=f"Корпус «{payload.campus_id}» не найден")
    return created


@app.patch("/api/canteens/{canteen_id}/capacity", response_model=CanteenOut)
def api_update_capacity(
    canteen_id: int,
    payload: CapacityUpdateRequest,
    _: dict = Depends(require_staff),
):
    updated = update_canteen_capacity(canteen_id, payload.capacity)
    if not updated:
        raise HTTPException(status_code=404, detail="Точка питания не найдена")
    updated["stream_active"] = canteen_id in stream_manager.active_ids()
    return updated


@app.post("/api/canteens/{canteen_id}/count/manual", response_model=DetectionResultOut)
def api_manual_count(
    canteen_id: int,
    payload: ManualCountRequest,
    _: dict = Depends(require_staff),
):
    updated = update_canteen_occupancy(
        canteen_id,
        raw_detected_people=payload.detected_people,
        source=payload.source,
        record_log=True,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Точка питания не найдена")
    return DetectionResultOut(
        canteen_id=updated["id"],
        detector_used=payload.source,
        frames_processed=1,
        raw_detected_people=payload.detected_people,
        clamped_occupied=updated["occupied"],
        capacity=updated["capacity"],
        free=updated["free"],
        status=updated["status"],
        status_label=updated["status_label"],
        privacy_note=PRIVACY_NOTE,
        updated_at=updated["updated_at"],
    )


@app.post("/api/canteens/{canteen_id}/count/media", response_model=DetectionResultOut)
async def api_count_from_media(
    canteen_id: int,
    file: UploadFile = File(...),
    _: dict = Depends(require_staff),
):
    """
    Принимает тестовое фото или видео зала, подсчитывает людей в памяти
    (без распознавания лиц и без сохранения файла), обновляет счётчик точки.
    """
    canteen = get_canteen(canteen_id)
    if not canteen:
        raise HTTPException(status_code=404, detail="Точка питания не найдена")

    filename = (file.filename or "").strip()
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS and ext not in ALLOWED_VIDEO_EXTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Неподдерживаемый формат файла «{ext or 'без расширения'}». "
                "Загрузите фото (JPG, PNG, WEBP) или видео (MP4, AVI, MOV)."
            ),
        )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Загруженный файл пуст.")
    if len(data) > config.MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Файл слишком большой (максимум {config.MAX_UPLOAD_BYTES // (1024 * 1024)} МБ).",
        )

    try:
        if ext in ALLOWED_IMAGE_EXTS:
            raw_count, frames, backend = await run_in_threadpool(detector.count_image_bytes, data)
        else:
            raw_count, frames, backend = await run_in_threadpool(detector.count_video_bytes, data, suffix=ext)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    updated = update_canteen_occupancy(
        canteen_id,
        raw_detected_people=raw_count,
        source=f"media_{backend}",
        record_log=True,
    )
    assert updated is not None
    return DetectionResultOut(
        canteen_id=updated["id"],
        detector_used=backend,
        frames_processed=frames,
        raw_detected_people=raw_count,
        clamped_occupied=updated["occupied"],
        capacity=updated["capacity"],
        free=updated["free"],
        status=updated["status"],
        status_label=updated["status_label"],
        privacy_note=PRIVACY_NOTE,
        updated_at=updated["updated_at"],
    )


@app.post("/api/canteens/{canteen_id}/stream/start")
def api_start_stream(
    request: Request,
    canteen_id: int,
    payload: StreamStartRequest,
    _: dict = Depends(require_staff),
):
    if payload.mode == "simulator" and not test_tools_allowed(request):
        raise HTTPException(status_code=404, detail="Не найдено")
    try:
        label = stream_manager.start_stream(
            canteen_id,
            mode=payload.mode,
            camera_source=payload.camera_source,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Точка питания не найдена")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "canteen_id": canteen_id, "stream": label}


@app.post("/api/canteens/{canteen_id}/stream/stop")
def api_stop_stream(canteen_id: int, _: dict = Depends(require_staff)):
    stopped = stream_manager.stop_stream(canteen_id)
    return {"ok": True, "canteen_id": canteen_id, "was_running": stopped}
