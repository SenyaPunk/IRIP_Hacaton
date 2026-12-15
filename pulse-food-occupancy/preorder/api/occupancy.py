"""Модуль занятости (шаг 11, раздел 13): замеры залов от камер и последний замер каждого зала для экранов.

Модуль камер присылает только числа; кадры и лица в систему заказов не попадают. Ключ X-Api-Key определяет
модуль (OCCUPANCY_API_KEYS), hall_code из тела — зал. Время замера и свежесть — по настоящим часам сервера.
"""

from fastapi import APIRouter, Depends, Header, Request
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.orm import Session

from preorder import clock
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, token_user
from preorder.clock import real_now
from preorder.db import get_db
from preorder.domain.occupancy import Reading, halls_view, module_for_key, save_reading

router = APIRouter(prefix="/api/v1", tags=["occupancy"])


class OccupancyIn(BaseModel):
    hall_code: str = Field(min_length=1, max_length=64)         # cafe-1, cafe-minus-1
    measured_at: AwareDatetime                                  # время замера у камер — настоящее
    capacity: int = Field(gt=0, le=10_000)
    occupied: int = Field(ge=0)                                 # 0 ≤ occupied ≤ capacity — проверка в save_reading
    queue_len: int | None = Field(default=None, ge=0, le=1_000)  # необязательно: люди в очереди у обычной кассы


@router.post("/occupancy", status_code=201)
def post_occupancy(body: OccupancyIn, request: Request, x_api_key: str | None = Header(default=None),
                   db: Session = Depends(get_db)) -> dict:
    """Замер зала от модуля камер. Неверный замер — 422 validation_error, неизвестный ключ — 401."""
    settings = request.app.state.settings
    module = module_for_key(settings, x_api_key)
    reading = Reading(body.hall_code, body.measured_at, body.capacity, body.occupied, body.queue_len)
    saved = save_reading(db, reading, settings, real_now(), clock.now())
    db.commit()
    return saved | {"module": module}


@router.get("/halls")
def get_halls(user: TokenUser = Depends(token_user), db: Session = Depends(get_db)) -> dict:
    """Последний замер каждого зала: старше 45 настоящих секунд — stale, экран пишет «Нет свежих данных»."""
    return {"halls": halls_view(db, real_now(), clock.now())} | timer_fields()
