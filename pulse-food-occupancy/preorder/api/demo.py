"""Демо-маршруты: подключаются, только если DEMO_MODE=true (app/main.py). Шаг 2 — вход, шаг 7 — симулятор банка,
часы и сброс — с шага 10 (без них сквозные тесты зависят от времени суток), наплыв и его итоги — шаг 11."""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, issue_token, require_role, token_user
from preorder.clock import MSK, real_now
from preorder.db import get_db
from preorder.demo.clock import reset_demo_clock, set_demo_clock
from preorder.demo.reset import reset_demo
from preorder.demo.rush import rush_view, start_in_background, start_run
from preorder.domain.days import prepare_days
from preorder.domain.payments import bank_event
from preorder.errors import AppError
from preorder.payments.simulator import operation_view, press

router = APIRouter(prefix="/api/v1/demo", tags=["demo"])


class LoginIn(BaseModel):
    account: str = Field(min_length=1, max_length=64)   # тестовый аккаунт: student-1, cook-floor-1, load-001…


@router.post("/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)) -> dict:
    """Вход под тестовым аккаунтом: токен доступа для заголовка Authorization (раздел 14)."""
    row = db.execute(
        text("SELECT id, role, cafe_id FROM users WHERE pulse_id = :account"), {"account": body.account}
    ).first()
    if row is None:
        raise AppError("not_found", "Такого тестового аккаунта нет")
    user = TokenUser(id=row.id, role=row.role, cafe_id=row.cafe_id)
    return {
        "access_token": issue_token(request.app.state.settings, user),
        "token_type": "bearer",
        "user_id": user.id,
        "role": user.role,
        "cafe_id": user.cafe_id,
    }


class BankButtonIn(BaseModel):
    result: Literal["success", "fail", "delay"]   # «Успех», «Отказ», «Задержка»


@router.get("/payments/{operation_id}")
@router.get("/refunds/{operation_id}")
def get_operation(operation_id: str, request: Request, user: TokenUser = Depends(token_user)) -> dict:
    """Страница «банка»: сумма, статус и номер заказа операции симулятора."""
    return operation_view(request.app.state.engine, operation_id, user.id)


@router.post("/payments/{operation_id}")
def press_payment(operation_id: str, body: BankButtonIn, request: Request, user: TokenUser = Depends(token_user),
                  db: Session = Depends(get_db)) -> dict:
    """Кнопка симулятора у платежа. «Успех» и «Отказ» сразу присылают уведомление, «Задержка» — нет (найдёт опрос)."""
    return press_button(request, db, operation_id, "payment", body.result, user.id)


@router.post("/refunds/{operation_id}")
def press_refund(operation_id: str, body: BankButtonIn, request: Request, user: TokenUser = Depends(token_user),
                 db: Session = Depends(get_db)) -> dict:
    """Кнопка симулятора у возврата."""
    return press_button(request, db, operation_id, "refund", body.result, user.id)


def press_button(request: Request, db: Session, operation_id: str, kind: str, result: str, user_id: int) -> dict:
    engine = request.app.state.engine
    if operation_view(engine, operation_id, user_id)["kind"] != kind:
        raise AppError("not_found", "Операции нет в симуляторе")
    now = clock.now()
    _, notify = press(engine, operation_id, result, now)      # операция банка меняется в своей транзакции
    if notify:                                                # уведомление — тем же кодом, что вебхук
        bank_event(db, request.app.state.provider, kind, operation_id, now)
        db.commit()
    return operation_view(engine, operation_id, user_id)


class ClockIn(BaseModel):
    moment: AwareDatetime | None = Field(default=None, alias="set")   # «2026-12-12T11:55:00+03:00»; пусто — сейчас
    speed: float = Field(default=1, gt=0, le=60)                       # ×2 в демо, ×10 — проверить таймер
    normal: bool = False                                               # вернуть обычные часы


@router.post("/clock")
def post_clock(body: ClockIn, request: Request, user: TokenUser = Depends(require_role("service_admin")),
               db: Session = Depends(get_db)) -> dict:
    """Часы демо: нужная минута и скорость. API и воркер перечитывают их по NOTIFY demo_clock, экраны — по событию
    clock, которое хаб рассылает всем открытым экранам (broadcast)."""
    if body.normal:
        reset_demo_clock(db)
        day = real_now().astimezone(MSK).date()
    else:
        moment = body.moment or clock.now()
        set_demo_clock(db, moment, body.speed)
        day = moment.astimezone(MSK).date()
    prepare_days(db, day)            # окна и интервалы на день часов: заказ можно оформить сразу, не дожидаясь воркера
    db.commit()
    request.app.state.clock.set_temporary(None)
    clock.invalidate()               # этот процесс перечитает часы сразу, не дожидаясь своего NOTIFY
    return timer_fields()


@router.post("/reset")
def post_reset(request: Request, user: TokenUser = Depends(require_role("service_admin")),
               db: Session = Depends(get_db)) -> dict:
    """Сброс для текущего корпуса. Номера начинаются с 201, часы возвращаются к московскому времени."""
    reset_demo(db, real_now().astimezone(MSK).date())
    db.commit()
    request.app.state.clock.set_temporary(None)
    clock.invalidate()
    return {"reset": True} | timer_fields()


@router.post("/rush", status_code=202)
def post_rush(request: Request, user: TokenUser = Depends(require_role("service_admin")),
              db: Session = Depends(get_db)) -> dict:
    """«Наплыв перед переменой»: 20 попыток заказа за минуту демо-времени в фоне, к ближайшей перемене.

    Ответ приходит сразу; ход и итоги — GET /demo/rush. Повтор без сброса — 409: итоги бы не совпали."""
    run = start_run(db, clock.now())
    db.commit()
    state = request.app.state
    start_in_background(state.engine, state.settings.code_secret, state.provider, run)
    return rush_view(db, real_now()) | timer_fields()


@router.get("/rush")
def get_rush(user: TokenUser = Depends(require_role("service_admin")), db: Session = Depends(get_db)) -> dict:
    """Карточка итогов последнего наплыва: исходы 20 попыток, «Только 1-й этаж», заказы по этажам — запросом к базе."""
    return rush_view(db, real_now()) | timer_fields()
