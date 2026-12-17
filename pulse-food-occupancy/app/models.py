from datetime import datetime
from functools import lru_cache
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, SecretStr, field_validator

from app import config
from app.config import MAX_CAPACITY, MIN_CAPACITY

LoadStatus = Literal["free", "moderate", "busy"]
UserRole = Literal["student", "staff"]
Target = Literal["hall", "queue"]
StreamState = Literal["connecting", "ok", "no_signal"]


class OperatorClockRequest(BaseModel):
    # Поле обязательно: «ЧЧ:ММ» ставит время заказов корпуса, явный null возвращает московское.
    time: str | None = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    speed: Literal[1, 2, 5, 10] = 1


class LoginRequest(BaseModel, extra="forbid"):
    username: str = Field(min_length=2, max_length=254)
    password: SecretStr = Field(min_length=2, max_length=128)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            raise ValueError("Введите логин.")
        return v

    @field_validator("password")
    @classmethod
    def check_password(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().strip():
            raise ValueError("Введите пароль.")
        return v


class UserInfo(BaseModel):
    username: str
    display_name: str
    role: UserRole


class LoginResponse(BaseModel):
    token: str | None = None
    user: UserInfo


class CampusOut(BaseModel):
    id: str
    code: str
    name: str
    address: str
    order_enabled: bool


class CanteenOut(BaseModel):
    id: int
    campus_id: str
    campus_code: str
    name: str
    location_hint: str
    capacity: int
    occupied: int
    free: int
    occupancy_pct: float
    status: LoadStatus
    status_label: str
    source: str
    stream_active: bool
    updated_at: str
    # Сколько секунд назад был замер. stale — данных давно не было, карточка не должна обещать места.
    age_sec: int = 0
    stale: bool = False
    # Очередь у кассы: None — её никто не считал или замер устарел.
    queue: Optional[int] = None
    queue_age_sec: Optional[int] = None
    queue_updated_at: Optional[str] = None
    # Камера: что сейчас происходит с потоком (подключается, работает, нет сигнала) и что считает.
    stream_state: Optional[StreamState] = None
    stream_message: Optional[str] = None
    streams: list[str] = Field(default_factory=list)


class CapacityUpdateRequest(BaseModel):
    capacity: int = Field(..., ge=MIN_CAPACITY, le=MAX_CAPACITY)


class ManualCountRequest(BaseModel):
    detected_people: int = Field(..., ge=0, le=5000, description="Число обнаруженных людей (>= 0)")
    source: str = Field(default="manual_test", max_length=64, pattern=r"^[a-z0-9_:.\-]+$")
    target: Target = Field(default="hall", description="hall — занятые места, queue — люди в очереди у кассы")


class StreamStartRequest(BaseModel):
    mode: Literal["simulator", "camera"] = "simulator"
    camera_source: Optional[str] = Field(
        default=None,
        max_length=1024,
        description="Индекс веб-камеры ('0') или адрес потока rtsp://…",
    )
    target: Target = "hall"


class CanteenCreateRequest(BaseModel):
    campus_id: str = Field(..., min_length=2, max_length=32)
    name: str = Field(..., min_length=2, max_length=100)
    location_hint: str = Field(..., min_length=2, max_length=120)
    capacity: int = Field(..., ge=MIN_CAPACITY, le=MAX_CAPACITY)

    @field_validator("name", "location_hint")
    @classmethod
    def clean_text(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Слишком короткое значение")
        return v


class DetectionResultOut(BaseModel):
    canteen_id: int
    target: Target = "hall"
    queue: Optional[int] = None
    detector_used: str
    frames_processed: int
    raw_detected_people: int
    clamped_occupied: int
    capacity: int
    free: int
    status: LoadStatus
    status_label: str
    privacy_note: str
    updated_at: str


class PersonBox(BaseModel):
    """Доли ширины и высоты кадра. Начало координат в левом верхнем углу."""

    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    w: float = Field(gt=0, le=1)
    h: float = Field(gt=0, le=1)
    confidence: float = Field(ge=0, le=1)


class CameraTestOut(BaseModel):
    count: int = Field(ge=0)
    detector: str
    boxes: list[PersonBox]


class LiveFrameOut(CameraTestOut):
    """Кадр с камеры устройства оператора: рамки кадра и сглаженное число, записанное в точку."""

    canteen_id: int
    target: Target
    recorded: int = Field(ge=0)
    capacity: int
    occupied: int
    queue: Optional[int] = None


class ForecastHourPoint(BaseModel):
    """Отрезок прогноза: начало (час и минута) и средняя загрузка за этот отрезок."""

    hour: int
    minute: int = 0
    label: str
    avg_occupied: float
    avg_pct: float
    samples: int
    status: LoadStatus
    is_peak: bool = False
    is_quiet_recommended: bool = False


class ForecastOut(BaseModel):
    canteen_id: int
    canteen_name: str
    day_of_week: int  # 0=Пн .. 6=Вс
    day_name: str
    has_enough_data: bool
    total_samples: int
    min_required_samples: int
    message: Optional[str] = None
    peak_hour: Optional[int] = None
    peak_label: Optional[str] = None
    peak_pct: Optional[float] = None
    quiet_hour: Optional[int] = None
    quiet_label: Optional[str] = None
    quiet_pct: Optional[float] = None
    slot_minutes: int = 60
    days_observed: int = 0
    # Прогноз построен на придуманной истории для демонстрации, а не на замерах камер.
    demo_data: bool = False
    hours: list[ForecastHourPoint] = Field(default_factory=list)


def status_for_pct(pct: float) -> tuple[LoadStatus, str]:
    if pct >= config.BUSY_THRESHOLD_PCT:
        return "busy", "Людно"
    if pct >= config.MODERATE_THRESHOLD_PCT:
        return "moderate", "Умеренно"
    return "free", "Свободно"


def compute_status(occupied: int, capacity: int) -> tuple[LoadStatus, str, float]:
    """Вычисляет процент заполненности и цветовой статус с защитой границ."""
    safe_cap = max(1, capacity)
    safe_occ = max(0, min(occupied, safe_cap))
    pct = round((safe_occ / safe_cap) * 100.0, 1)
    status, label = status_for_pct(pct)
    return status, label, pct


@lru_cache(maxsize=4)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def local_zone() -> ZoneInfo:
    return _zone(config.TIMEZONE)


def now_local() -> datetime:
    """Московское время с поясом: прогноз и «обновлено N минут назад» не зависят от часов сервера."""
    return datetime.now(local_zone())


def now_iso() -> str:
    return now_local().isoformat(timespec="seconds")


def parse_time(value: str) -> datetime:
    """Старые базы хранили время без пояса: считаем его московским."""
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=local_zone())
