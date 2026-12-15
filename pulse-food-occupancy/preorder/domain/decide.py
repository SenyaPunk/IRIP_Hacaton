"""Исход вопроса студенту: ответ, решение по умолчанию и последствие — в одной транзакции (шаги 7–8).

Последствие выполняет только тот путь, чей условный запрос изменил строку вопроса (app/domain/decisions.py).
Если поздний ответ пришёл, когда срок уже наступил, а воркер ещё не успел, решение по умолчанию применяет
сам запрос студента: он фиксирует транзакцию и только потом отвечает 409 decision_closed с итогом.
"""

from datetime import datetime

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from preorder.domain import decisions
from preorder.domain.cancel import cancel_order
from preorder.domain.locks import lock_order, try_lock_order
from preorder.domain.payments import PAYMENT_QUESTIONS, accept, held_from_decision
from preorder.domain.shortage import take_without_missing
from preorder.errors import AppError, error_body


def answer_question(db: Session, user_id: int, order_id: int, decision_id: int, choice: str, version: int,
                    now: datetime) -> tuple[int, dict]:
    """Ответ студента. Возвращает статус и тело ответа: 200 с итогом или 409 decision_closed с уже принятым решением."""
    order = lock_order(db, order_id)
    if order is None or order.user_id != user_id:
        raise AppError("not_found", "Заказ не найден")
    current = db.execute(text("SELECT * FROM order_decisions WHERE id = :id AND order_id = :order_id"),
                         {"id": decision_id, "order_id": order_id}).first()
    if current is None:
        raise AppError("not_found", "Вопрос не найден")
    if choice not in decisions.CHOICES.get(current.kind, ()):
        raise AppError("validation_error", "Такого ответа на этот вопрос нет")
    answered = decisions.answer(db, decision_id, order_id, choice, version, now)
    if answered is not None:
        apply_outcome(db, order, answered, now)
        return 200, {"decision": decisions.decision_view(db, answered)}
    if current.status == "open" and now < current.expires_at:       # открыт и срок не вышел: версия другая
        raise AppError("decision_outdated", "Вопрос изменился — посмотрите новый вариант",
                       extra={"decision": decisions.decision_view(db, current)})
    defaulted = decisions.apply_default(db, decision_id, now)       # срок наступил, а воркер ещё не успел
    if defaulted is not None:
        apply_outcome(db, order, defaulted, now)
    closed = db.execute(text("SELECT * FROM order_decisions WHERE id = :id"), {"id": decision_id}).one()
    message = "Ответ уже принят" if closed.decided_by == "student" else "Срок ответа вышел"
    return 409, error_body("decision_closed", message, {"decision": decisions.decision_view(db, closed)})


def apply_defaults(engine: Engine, now: datetime) -> int:
    """Воркер: вопросы с наступившим сроком получают решение по умолчанию. Занятый заказ — до следующего прохода."""
    with Session(engine) as db:
        due = decisions.due(db, now)
    applied = 0
    for row in due:
        with Session(engine) as db:
            order = try_lock_order(db, row.order_id)          # сначала строка заказа, как у ответа студента
            if order is None:
                continue
            decision = decisions.apply_default(db, row.id, now)
            if decision is not None:
                apply_outcome(db, order, decision, now)
                applied += 1
            db.commit()
    return applied


def apply_outcome(db: Session, order, decision, now: datetime) -> None:
    """Последствие решения — в той же транзакции, что и условный запрос по вопросу."""
    if decision.kind in PAYMENT_QUESTIONS:
        if decision.choice in ("reschedule", "keep"):
            accept(db, order, decision.payment_id, now, held_from_decision(db, order, decision))
        else:                                   # «Вернуть» или молчание
            cancel_order(db, order, decision.decided_by, "late_payment_refund", None, now, decision)
    elif decision.choice == "without_item":     # «Забрать без неё» — и по умолчанию
        take_without_missing(db, order, decision, now)
    else:                                       # «Отменить»: остаток с учётом сделанных возвратов
        cancel_order(db, order, decision.decided_by, "item_unavailable", None, now)
