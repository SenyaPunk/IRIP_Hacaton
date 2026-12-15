"""Возврат по жалобе после выдачи (шаг 8, раздел 7): в пакете не было позиции или выдали не тот пакет.

Выдачу не откатывают: пакет уже у человека. Администратор кафе одобряет компенсацию за позицию или за весь
заказ; сумма попадает в «положено вернуть» (таблица compensations), а деньги уходят обычной сверкой возвратов.
Поэтому повторная сверка ничего не добавляет, а одну позицию нельзя вернуть дважды.
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.refunds import reconcile_refunds
from preorder.errors import AppError


def compensate(db: Session, order, admin_id: int, item_id: int | None, qty: int | None, reason: str,
               now: datetime) -> int:
    """Одобрить компенсацию под уже взятой строкой заказа. Возвращает сумму нового возврата."""
    if order.status != "issued":
        raise AppError("invalid_transition",
                       "Возврат по жалобе - только после выдачи. До выдачи отмените заказ или отметьте «Нет в наличии»")
    amount = claim_amount(db, order.id, item_id, qty)
    db.execute(
        text("""
            INSERT INTO compensations (order_id, order_item_id, amount_rub, reason, approved_by, created_at)
            VALUES (:order_id, :item_id, :amount, :reason, :admin_id, :now)
        """),
        {"order_id": order.id, "item_id": item_id, "amount": amount, "reason": reason, "admin_id": admin_id,
         "now": now},
    )
    refunded = 0
    for payment_id in db.execute(text("SELECT id FROM payments WHERE order_id = :id AND applied ORDER BY id"),
                                 {"id": order.id}).scalars():
        refunded += reconcile_refunds(db, payment_id, now, "compensation") or 0
    return refunded


def claim_amount(db: Session, order_id: int, item_id: int | None, qty: int | None) -> int:
    """Сумма компенсации: за порции позиции или остаток заказа. Сверх цены выданного не возвращаем."""
    compensated = db.execute(text("SELECT coalesce(sum(amount_rub), 0) FROM compensations WHERE order_id = :id"),
                             {"id": order_id}).scalar_one()
    if item_id is None:                          # весь заказ: всё, что ещё не вернули по жалобам
        issued = db.execute(text("SELECT coalesce(sum(price_snapshot * qty), 0) FROM order_items "
                                 "WHERE order_id = :id AND state = 'active'"), {"id": order_id}).scalar_one()
        amount = issued - compensated
        if amount <= 0:
            raise AppError("invalid_transition", "По этому заказу уже всё вернули")
        return amount
    item = db.execute(text("SELECT price_snapshot, qty FROM order_items "
                           "WHERE id = :id AND order_id = :order_id AND state = 'active'"),
                      {"id": item_id, "order_id": order_id}).first()
    if item is None:
        raise AppError("not_found", "Такой позиции в выданном заказе нет")
    portions = item.qty if qty is None else qty
    if portions > item.qty:
        raise AppError("validation_error", f"В заказе только {item.qty} шт. этой позиции")
    item_done = db.execute(text("SELECT coalesce(sum(amount_rub), 0) FROM compensations WHERE order_item_id = :id"),
                           {"id": item_id}).scalar_one()
    amount = item.price_snapshot * portions
    if item_done + amount > item.price_snapshot * item.qty:
        raise AppError("invalid_transition", "За эту позицию уже вернули")
    return amount


def money_view(db: Session, order_id: int) -> dict:
    """Деньги заказа для администратора кафе: статус, оплачено, возвраты и компенсации."""
    order = db.execute(text("SELECT id, number, status, cancel_reason, total_rub FROM orders WHERE id = :id"),
                       {"id": order_id}).one()
    paid = db.execute(text("SELECT coalesce(sum(amount_rub), 0) FROM payments "
                           "WHERE order_id = :id AND status = 'succeeded'"), {"id": order_id}).scalar_one()
    refunds = db.execute(
        text("""
            SELECT r.id, r.amount_rub, r.status, r.reason, r.attempt
              FROM refunds r JOIN payments p ON p.id = r.payment_id
             WHERE p.order_id = :id ORDER BY r.id
        """),
        {"id": order_id},
    ).all()
    compensations = db.execute(
        text("SELECT id, order_item_id, amount_rub, reason FROM compensations WHERE order_id = :id ORDER BY id"),
        {"id": order_id},
    ).all()
    return {
        "order_id": order.id,
        "number": order.number,
        "status": order.status,
        "cancel_reason": order.cancel_reason,
        "total_rub": order.total_rub,
        "paid_rub": paid,
        "refunds": [{"id": r.id, "amount_rub": r.amount_rub, "status": r.status, "reason": r.reason,
                     "attempt": r.attempt} for r in refunds],
        "compensations": [{"id": c.id, "item_id": c.order_item_id, "amount_rub": c.amount_rub, "reason": c.reason}
                          for c in compensations],
    }
