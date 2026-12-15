"""Возвраты (ядро шага 8, нужно уже оплате шага 7): деньги уходят только через «ещё должны» и сверку.

Сумма считается от итога заказа, а не от последнего действия: «положено вернуть» = оплачено − стоимость того,
что студент получил или получит (с учётом компенсаций по жалобе); «ещё должны» = положено − проведённые
возвраты − возвраты в обработке, отклонённые банком не считаются. Вызов банка идёт через outbox: транзакция
не ждёт сети, а повтор безопасен благодаря ключу идемпотентности refund-{payment_id}-{attempt}.
"""

import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.events import add_outbox, add_push
from preorder.domain.locks import lock_order, lock_payment
from preorder.payments.provider import PaymentProvider, ProviderUnavailable

POLL_AFTER = timedelta(seconds=20)          # возврат без уведомления дольше 20 секунд — спрашиваем банк сами
RETRY_PAUSES = (10, 30, 120, 600)           # секунды до повтора вызова банка; дальше — раз в 10 минут
MAX_REJECTIONS = 2                          # после двух отказов банка подряд — задача администратору кафе

log = logging.getLogger("refunds")

REASON_TEXT = {
    "sold_out": "Оплата пришла после срока, а позиция уже закончилась",
    "no_time": "Оплата пришла после срока, а свободного времени сегодня уже нет",
    "closed_attempt": "Оплата пришла позже часа, заказ уже снят",
    "cancelled_order": "Заказ отменён, а оплата пришла позже",
    "extra_payment": "По заказу прошёл второй платёж",
}


def money_back_text(order, amount: int | None, reason: str) -> str:
    """«…: вернём 320 ₽ тем же способом, которым вы платили» (раздел 11)."""
    head = REASON_TEXT.get(reason, "Заказ отменён")
    if not amount:
        return f"{head}. Заказ № {order.number}"
    return f"{head}. Вернём {amount} ₽ по заказу № {order.number} тем же способом, которым вы платили"


def owed(db: Session, payment_id: int) -> int:
    """Сколько ещё должны студенту по платежу."""
    row = db.execute(
        text("""
            SELECT p.amount_rub, p.status, p.applied, o.status AS order_status,
                   EXISTS (SELECT 1 FROM order_decisions d WHERE d.payment_id = p.id AND d.status = 'open') AS deciding,
                   (SELECT coalesce(sum(i.price_snapshot * i.qty), 0) FROM order_items i
                     WHERE i.order_id = o.id AND i.state = 'active') AS items_rub,
                   (SELECT coalesce(sum(c.amount_rub), 0) FROM compensations c WHERE c.order_id = o.id) AS compensated,
                   (SELECT coalesce(sum(r.amount_rub), 0) FROM refunds r
                     WHERE r.payment_id = p.id AND r.status IN ('pending', 'succeeded')) AS in_flight
              FROM payments p JOIN orders o ON o.id = p.order_id
             WHERE p.id = :id
        """),
        {"id": payment_id},
    ).one()
    if row.status != "succeeded" or row.deciding:     # студент ещё решает, что делать именно с этим платежом
        return 0
    if row.applied and row.order_status != "cancelled":
        keep = row.items_rub - row.compensated        # одобренные возвраты по жалобе после выдачи
    else:
        keep = 0                                      # отменённый заказ, лишний платёж или поздняя оплата с возвратом
    should = row.amount_rub - max(keep, 0)            # положено вернуть
    return should - row.in_flight


def reconcile_refunds(db: Session, payment_id: int, now: datetime, reason: str) -> int | None:
    """Оформить недостающий возврат. Вызывающий уже держит строку заказа. Возвращает сумму нового возврата."""
    payment = lock_payment(db, payment_id)            # возвраты по платежу — строго по очереди
    amount = owed(db, payment_id)
    if amount <= 0:
        return None
    if rejections_in_a_row(db, payment_id) >= MAX_REJECTIONS:
        create_admin_task_once(db, "refund_failed", payment.order_id, amount,
                               f"Банк дважды подряд отклонил возврат {amount} ₽: верните деньги вручную", now)
        return None
    attempt = db.execute(text("SELECT coalesce(max(attempt), 0) + 1 FROM refunds WHERE payment_id = :id"),
                         {"id": payment_id}).scalar_one()
    refund_id = db.execute(
        text("""
            INSERT INTO refunds (payment_id, amount_rub, reason, status, attempt, created_at)
            VALUES (:payment_id, :amount, :reason, 'pending', :attempt, :now)
            RETURNING id
        """),
        {"payment_id": payment_id, "amount": amount, "reason": reason, "attempt": attempt, "now": now},
    ).scalar_one()
    add_outbox(db, "create_refund", {"refund_id": refund_id, "idem_key": f"refund-{payment_id}-{attempt}"}, now)
    return amount


def rejections_in_a_row(db: Session, payment_id: int) -> int:
    """Сколько последних возвратов по платежу подряд отклонил банк."""
    statuses = db.execute(text("SELECT status FROM refunds WHERE payment_id = :id ORDER BY id DESC"),
                          {"id": payment_id}).scalars().all()
    count = 0
    for status in statuses:
        if status != "canceled":
            break
        count += 1
    return count


def create_admin_task_once(db: Session, kind: str, order_id: int, amount: int | None, reason: str,
                           now: datetime) -> None:
    """Задача администратору кафе: одна открытая задача одного вида на заказ."""
    db.execute(
        text("""
            INSERT INTO admin_tasks (kind, order_id, amount_rub, reason, created_at)
            SELECT :kind, :order_id, :amount, :reason, :now
             WHERE NOT EXISTS (SELECT 1 FROM admin_tasks
                                WHERE kind = :kind AND order_id = :order_id AND done_at IS NULL)
        """),
        {"kind": kind, "order_id": order_id, "amount": amount, "reason": reason, "now": now},
    )


def on_refund_result(db: Session, refund_id: int, status: str, now: datetime) -> None:
    """Ответ банка по возврату: чек возврата и push или — при отказе — недостающая сумма заново."""
    refund = db.execute(
        text("SELECT r.payment_id, p.order_id FROM refunds r JOIN payments p ON p.id = r.payment_id WHERE r.id = :id"),
        {"id": refund_id},
    ).one()
    order = lock_order(db, refund.order_id)
    lock_payment(db, refund.payment_id)
    changed = db.execute(
        text("UPDATE refunds SET status = :status WHERE id = :id AND status = 'pending' RETURNING amount_rub"),
        {"status": status, "id": refund_id},
    ).first()
    if changed is None or status == "pending":           # повтор уведомления или ответа опроса
        return
    if status == "succeeded":
        db.execute(
            text("""
                INSERT INTO receipts (order_id, payment_id, refund_id, kind, amount_rub, status)
                VALUES (:order_id, :payment_id, :refund_id, 'refund', :amount, 'succeeded')
            """),
            {"order_id": order.id, "payment_id": refund.payment_id, "refund_id": refund_id,
             "amount": changed.amount_rub},
        )
        add_push(db, order, f"Возврат {changed.amount_rub} ₽ по заказу № {order.number} прошёл", now)
        return
    again = reconcile_refunds(db, refund.payment_id, now, "retry")
    if again:
        add_push(db, order, f"Банк отклонил возврат {changed.amount_rub} ₽, оформляем снова", now)
    else:
        add_push(db, order, f"Банк отклонил возврат {changed.amount_rub} ₽. Деньги вернёт администратор кафе", now)


def send_refund(db: Session, provider: PaymentProvider, now: datetime) -> bool:
    """Одна задача create_refund из outbox: вызвать банк с ключом идемпотентности. False — задач больше нет."""
    task = db.execute(
        text("""
            SELECT id, payload, attempts FROM outbox
             WHERE kind = 'create_refund' AND done_at IS NULL AND next_try_at <= :now
             ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
        """),
        {"now": now},
    ).first()
    if task is None:
        return False
    payload = task.payload if isinstance(task.payload, dict) else json.loads(task.payload)
    refund = db.execute(
        text("SELECT r.id, r.amount_rub, p.provider_payment_id FROM refunds r JOIN payments p ON p.id = r.payment_id "
             "WHERE r.id = :id"),
        {"id": payload["refund_id"]},
    ).one()
    try:
        bank = provider.create_refund(refund.provider_payment_id, refund.amount_rub, payload["idem_key"])
    except ProviderUnavailable as error:
        pause = RETRY_PAUSES[min(task.attempts, len(RETRY_PAUSES) - 1)]
        db.execute(
            text("UPDATE outbox SET attempts = attempts + 1, next_try_at = :next, last_error = :error WHERE id = :id"),
            {"next": now + timedelta(seconds=pause), "error": str(error) or "провайдер не ответил", "id": task.id},
        )
        return True
    db.execute(text("UPDATE refunds SET provider_refund_id = :pid WHERE id = :id AND provider_refund_id IS NULL"),
               {"pid": bank.id, "id": refund.id})
    db.execute(text("UPDATE outbox SET done_at = :now, attempts = attempts + 1 WHERE id = :id"),
               {"now": now, "id": task.id})
    if bank.status != "pending":
        on_refund_result(db, refund.id, bank.status, now)
    return True


def refund_notified(db: Session, provider_refund_id: str, status: str, now: datetime) -> None:
    """Статус возврата, уже перечитанный у банка: вебхук, опрос или симулятор."""
    refund_id = db.execute(text("SELECT id FROM refunds WHERE provider_refund_id = :pid"),
                           {"pid": provider_refund_id}).scalar()
    if refund_id is None:
        log.warning("Банк сообщил о возврате %s, но такого возврата нет", provider_refund_id)
        return
    on_refund_result(db, refund_id, status, now)


def due_refunds(db: Session, now: datetime, limit: int = 50) -> list:
    """Возвраты в обработке, по которым больше 20 секунд нет уведомления."""
    return db.execute(
        text("""
            SELECT id, provider_refund_id FROM refunds
             WHERE status = 'pending' AND provider_refund_id IS NOT NULL AND created_at <= :since
             ORDER BY created_at LIMIT :limit
        """),
        {"since": now - POLL_AFTER, "limit": limit},
    ).all()
