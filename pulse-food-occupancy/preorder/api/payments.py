"""Оплата и вопросы студенту (шаги 7–8): «Оплатить», вебхук банка, ответ на вопрос системы."""

import hashlib
import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from preorder import clock, idempotency
from preorder.api.orders import with_fresh_timer
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, require_role
from preorder.config import Settings
from preorder.db import get_db
from preorder.domain.decide import answer_question
from preorder.domain.orders import API_METHOD
from preorder.domain.payments import bank_event, begin_attempt, create_at_provider, payment_notified, record_provider_id
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1", tags=["payments"])


class PaymentIn(BaseModel):
    method: Literal["sbp", "card", "saved_card"]
    saved_method_id: int | None = None        # номер сохранённой карты: карт может быть несколько

    @model_validator(mode="after")
    def card_for_saved_card(self):
        if self.method == "saved_card" and self.saved_method_id is None:
            raise ValueError("Для сохранённой карты нужен saved_method_id")
        return self


@router.post("/orders/{order_id}/payment")
def post_payment(order_id: int, body: PaymentIn, request: Request, user: TokenUser = Depends(require_role("student")),
                 db: Session = Depends(get_db)) -> JSONResponse:
    """«Оплатить»: попытка сохраняется и фиксируется до вызова банка, ответ банка пишется в ту же строку."""
    payload = body.model_dump(mode="json")
    replay = idempotency.saved_response(db, request, user.id, payload)
    if replay is not None:
        return with_fresh_timer(replay)
    attempt = begin_attempt(db, user.id, order_id, body.method, body.saved_method_id, clock.now())
    db.commit()                                     # если сервер упадёт после банка, попытка уже есть
    bank = create_at_provider(request.app.state.provider, attempt)
    idem = idempotency.begin(db, request, user.id, payload)
    if idem.replay is not None:
        return with_fresh_timer(idem.replay)
    record_provider_id(db, attempt.payment_id, bank.id)
    if bank.status != "pending":                    # банк ответил сразу (повтор уже проведённого платежа)
        payment_notified(db, bank, clock.now())
    return idem.save(200, {
        "payment_id": attempt.payment_id,
        "method": API_METHOD[attempt.method],
        "amount_rub": attempt.amount_rub,
        "status": bank.status,
        "confirmation_url": bank.confirmation_url,
        "pay_by": attempt.pay_by.isoformat(),
        "demo": request.app.state.settings.demo_mode,
    } | timer_fields())


class WebhookObject(BaseModel):
    id: str = Field(min_length=1, max_length=128)


class WebhookIn(BaseModel):
    event: str = Field(min_length=1, max_length=64)   # payment.succeeded, payment.canceled, refund.succeeded…
    object: WebhookObject


def simulator_secret(settings: Settings) -> str:
    """Секретный заголовок симулятора для вебхука в демо; выводится из CODE_SECRET."""
    return hashlib.sha256(b"pulse-food/simulator-webhook/" + settings.code_secret.encode()).hexdigest()


@router.post("/payments/webhook")
def payments_webhook(body: WebhookIn, request: Request, db: Session = Depends(get_db)) -> dict:
    """Уведомление банка. Телу не верим: проверяем отправителя и перечитываем статус у провайдера. Повтор — тоже 200."""
    settings = request.app.state.settings
    sent = request.headers.get("X-Simulator-Secret", "")
    if not hmac.compare_digest(sent, simulator_secret(settings)):   # в пилоте — IP-адреса ЮKassa
        raise AppError("forbidden", "Неизвестный отправитель уведомления")
    kind = body.event.partition(".")[0]
    if kind not in ("payment", "refund"):
        return {"ok": True}
    try:
        bank_event(db, request.app.state.provider, kind, body.object.id, clock.now())
    except AppError as error:
        if error.code != "not_found":
            raise
        return {"ok": True}                         # чужая или неизвестная операция: банку отвечаем 200
    db.commit()
    return {"ok": True}


class DecisionIn(BaseModel):
    # поздняя оплата: reschedule | refund, второй заказ: keep | refund, закончилась позиция: without_item | cancel
    choice: Literal["reschedule", "refund", "keep", "without_item", "cancel"]
    version: int = Field(default=1, ge=1)       # версия вопроса, которую видел студент


@router.post("/orders/{order_id}/decisions/{decision_id}")
def post_decision(order_id: int, decision_id: int, body: DecisionIn, request: Request,
                  user: TokenUser = Depends(require_role("student")), db: Session = Depends(get_db)) -> JSONResponse:
    """Ответ на вопрос системы. После срока — 409 decision_closed с уже принятым решением, исход всегда один."""
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json"))
    if idem.replay is not None:
        return idem.replay
    status, result = answer_question(db, user.id, order_id, decision_id, body.choice, body.version, clock.now())
    # 409 тоже сохраняется: решение по умолчанию, применённое этим запросом, зафиксировано вместе с ответом
    return idem.save(status, (result | timer_fields()) if status == 200 else result)
