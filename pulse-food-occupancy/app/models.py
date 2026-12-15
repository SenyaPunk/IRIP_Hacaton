from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator
from app.config import MIN_CAPACITY, MAX_CAPACITY

LoadStatus = Literal["free", "moderate", "busy"]
UserRole = Literal["student", "staff"]


class OperatorClockRequest(BaseModel):
    # Обязательное поле. Только явный null возвращает текущее время.
    time: str | None = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=2, max_length=64)

    @field_validator("username", "password")
    @classmethod
    def strip_non_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Поле не может быть пустым")
        return v


class UserInfo(BaseModel):
    username: str
    display_name: str
    role: UserRole


class LoginResponse(BaseModel):
    token: str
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


class CapacityUpdateRequest(BaseModel):
    capacity: int = Field(..., ge=MIN_CAPACITY, le=MAX_CAPACITY)


class ManualCountRequest(BaseModel):
    detected_people: int = Field(..., ge=0, le=5000, description="Число обнаруженных людей (>= 0)")
    source: str = Field(default="manual_test", max_length=64)


class StreamStartRequest(BaseModel):
    mode: Literal["simulator", "camera"] = "simulator"
    camera_source: Optional[str] = Field(
        default=None,
        max_length=256,
        description="Индекс веб-камеры (например, '0') или URL тестового потока",
    )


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


class ForecastHourPoint(BaseModel):
    hour: int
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
    hours: list[ForecastHourPoint] = Field(default_factory=list)


def compute_status(occupied: int, capacity: int) -> tuple[LoadStatus, str, float]:
    """Вычисляет процент заполненности и цветовой статус с защитой границ."""
    safe_cap = max(1, capacity)
    safe_occ = max(0, min(occupied, safe_cap))
    pct = round((safe_occ / safe_cap) * 100.0, 1)
    if pct >= 80.0:
        return "busy", "Людно", pct
    if pct >= 50.0:
        return "moderate", "Умеренно", pct
    return "free", "Свободно", pct
