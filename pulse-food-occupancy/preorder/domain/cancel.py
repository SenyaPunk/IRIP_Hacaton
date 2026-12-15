"""Отмена заказа (шаг 8): студентом до «Начать», администратором кафе с причиной, системой.

Отмена освобождает всё, что держит заказ, закрывает открытый вопрос в той же транзакции, гасит QR и
запускает сверку возвратов по каждому успешному платежу: вернётся ровно остаток с учётом возвратов,
которые уже проведены или ещё в обработке у банка. Вызывающий уже держит строку заказа (lock_order),
поэтому две одновременные отмены идут по очереди, и вторая получает 409.
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.decisions import close_open, open_question
from preorder.domain.events import write_event
from preorder.domain.locks import lock_cafe
from preorder.domain.orders import clear_halal_marks, free_reserve, revoke_pickup_token
from preorder.domain.payments import held_from_decision
from preorder.domain.refunds import reconcile_refunds
from preorder.errors import AppError

CANCELLABLE = ("awaiting_payment", "paid", "awaiting_decision", "cooking", "ready")
STUDENT_CANCELLABLE = ("awaiting_payment", "paid", "awaiting_decision")   # до «Начать»
STARTED = ("cooking", "ready")


def cancel_order(db: Session, order, actor: str, reason_code: str, reason: str | None, now: datetime,
                 decision=None) -> int:
    """Отменить заказ под уже взятой строкой заказа. Возвращает сумму новых возвратов.

    reason — причина для студента («кафе закрылось раньше»); decision — вопрос о поздней оплате, по ответу на
    который отменяется заказ: в нём удержанный интервал.
    """
    if order.status not in CANCELLABLE:
        raise AppError("invalid_transition", "Этот заказ уже нельзя отменить")
    lock_cafe(db, order.cafe_id)
    release_everything(db, order, decision)
    cancelled = db.execute(
        text("""
            UPDATE orders SET status = 'cancelled', cancel_reason = :reason
             WHERE id = :id AND status = :from_status
            RETURNING *
        """),
        {"id": order.id, "from_status": order.status,
         "reason": reason_code if reason is None else f"{reason_code}: {reason}"},
    ).first()
    if cancelled is None:
        raise AppError("invalid_transition", "Статус заказа уже изменился")
    close_open(db, order.id, now)                       # решение по умолчанию к отменённому заказу не применится
    # пакет, который уже лежит на полке, кассир снимет по задаче «Снимите пакет» (шаг 9): до тех пор ячейка занята
    db.execute(text("UPDATE shelves SET state = 'to_remove' WHERE order_id = :id AND state = 'occupied'"),
               {"id": order.id})
    clear_halal_marks(db, order.id)
    revoke_pickup_token(db, order.id, now)
    refunded = 0
    for payment_id in db.execute(text("SELECT id FROM payments WHERE order_id = :id AND status = 'succeeded' "
                                      "ORDER BY id"), {"id": order.id}).scalars():
        refunded += reconcile_refunds(db, payment_id, now, reason_code) or 0
    # студенту, который отменил сам и ничего не платил, push не нужен: экран заказа уже всё показал
    push = None if actor == "student" and not refunded else cancel_text(reason, refunded)
    write_event(db, cancelled, order.status, "cancelled", actor, now, push=push)
    return refunded


def release_everything(db: Session, order, decision=None) -> None:
    """Минуты повара, место у стойки, ячейка и порции заказа — назад, откуда бы они ни были взяты."""
    if order.status == "awaiting_payment":
        free_reserve(db, order, order.pickup_slot_id, "reserved")
    elif order.status == "awaiting_decision":             # удержанный план поздней оплаты
        held = held_from_decision(db, order, decision or open_question(db, order.id))
        free_reserve(db, order, held.slot_id, "reserved")
    else:
        # до «Начать» порции возвращаются в квоту дня; после — уже приготовлены, и квота их не возвращает.
        # Место на полке в плане освобождается: ячейка с пакетом получит to_remove, а такие ячейки план
        # и так считает занятыми (count_to_remove), пока кассир не нажмёт «Убрал»
        quotas = None if order.status in STARTED else "sold"
        free_reserve(db, order, order.pickup_slot_id, quotas)


def cancel_text(reason: str | None, refunded: int) -> str:
    """«Заказ отменён: кафе закрылось раньше. Вернём 320 ₽ тем же способом, которым вы платили» (раздел 11)."""
    text_ = "Заказ отменён"
    if reason:
        text_ += f": {reason}"
    if refunded:
        text_ += f". Вернём {refunded} ₽ тем же способом, которым вы платили"
    return text_


def student_cancel(db: Session, order, now: datetime) -> int:
    """Студент сам — до «Начать»; после переноса из-за опоздания кухни — ещё 2 минуты, пока не «Готово»."""
    late_move = order.status == "cooking" and order.cancel_until is not None and now < order.cancel_until
    if order.status in STUDENT_CANCELLABLE or late_move:
        return cancel_order(db, order, "student", "student", None, now)
    if order.status in STARTED:
        raise AppError("invalid_transition", "Повар уже начал готовить — отменить заказ может администратор кафе")
    raise AppError("invalid_transition", "Этот заказ уже нельзя отменить")


def admin_cancel(db: Session, order, admin_id: int, reason: str, now: datetime) -> int:
    """Администратор кафе отменяет заказ своего кафе с причиной; студент получает причину в push."""
    return cancel_order(db, order, f"cafe_admin:{admin_id}", "cafe_admin", reason, now)
