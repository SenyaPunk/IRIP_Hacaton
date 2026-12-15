"""Опоздание кухни (шаг 9, раздел 15) — уже в MVP.

Воркер следит за двумя моментами: «Начать» не нажато через 3 минуты после первой минуты заказа и «Готово»
не нажато через 2 минуты после конца минуты сборки. Тогда минуты подбираются заново от текущего момента.
Успевает к своему интервалу — для студента ничего не меняется. Нет — ближайший интервал с местом у стойки и
ячейкой, push студенту и 2 минуты на отмену с полным возвратом даже после «Начать» (cancel_until). Если до
последней выдачи дня интервала нет, заказ сразу отменяется с полным возвратом. Заказы «Наплыва» не трогаем.
"""

from datetime import datetime, timedelta

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.cancel import cancel_order
from preorder.domain.events import add_push, log_action, notify_screens, write_event
from preorder.domain.locks import lock_cafe, try_lock_order
from preorder.domain.orders import Taken, free_reserve
from preorder.domain.payments import active_items, hold_plan, replan_same_slot
from preorder.domain.planner import SLOT
from preorder.domain.refunds import create_admin_task_once
from preorder.domain.slots import CartLine, find_slot, load_cafe
from preorder.errors import AppError

START_LATE = timedelta(minutes=3)       # «Начать» не нажато через 3 минуты после первой минуты
READY_LATE = timedelta(minutes=2)       # «Готово» не нажато через 2 минуты после конца минуты сборки
CANCEL_WINDOW = timedelta(minutes=2)    # после переноса студент 2 минуты может отменить с полным возвратом

LATE = """
    NOT EXISTS (SELECT 1 FROM demo_rush_attempts r WHERE r.order_id = o.id)
    AND (   (o.status = 'paid' AND o.start_cook_at + :start_late <= :now)
         OR (o.status = 'cooking' AND EXISTS (
               SELECT 1 FROM kitchen_segments s WHERE s.order_id = o.id AND s.kind = 'assembly'
                  AND s.ends_at + :ready_late <= :now)))
"""


def hhmm(moment: datetime) -> str:
    return f"{moment.astimezone(MSK):%H:%M}"


def check_lateness(engine: Engine, now: datetime) -> int:
    """Воркер: опоздавшие заказы перепланируются. Занятый заказ — до следующего прохода."""
    params = {"now": now, "start_late": START_LATE, "ready_late": READY_LATE}
    with Session(engine) as db:
        late = db.execute(text(f"SELECT o.id FROM orders o WHERE {LATE} ORDER BY o.id"), params).scalars().all()  # noqa: S608 — в SQL только константы модуля
    replanned = 0
    for order_id in late:
        with Session(engine) as db:
            order = try_lock_order(db, order_id)
            still = order is not None and db.execute(
                text(f"SELECT EXISTS (SELECT 1 FROM orders o WHERE o.id = :id AND {LATE})"),  # noqa: S608 — в SQL только константы модуля
                params | {"id": order_id},
            ).scalar_one()
            if still:
                replan_late(db, order, "system", now)
                replanned += 1
            db.commit()
    return replanned


def replan_late(db: Session, order, actor: str, now: datetime) -> dict:
    """Новые минуты от текущего момента; если интервал не успевает — ближайший другой или отмена с возвратом."""
    if order.status not in ("paid", "cooking"):
        raise AppError("invalid_transition", "Перепланировать можно заказ, который ждёт кухню или готовится")
    lock_cafe(db, order.cafe_id)
    old = db.execute(text("SELECT starts_at FROM pickup_slots WHERE id = :id"),
                     {"id": order.pickup_slot_id}).scalar_one()
    items = active_items(db, order.id)
    lines = [CartLine(i.dish_id, i.qty, i.work_min, i.lead_min, i.ready_hold_min) for i in items]
    cafe = load_cafe(db, order.cafe_id, now)
    savepoint = db.begin_nested()
    free_reserve(db, order, order.pickup_slot_id, quotas=None)   # порции остаются проданными
    held = replan_same_slot(db, order, cafe, items, lines, now)        # тот же интервал, без 2 минут на оплату
    moved = False
    if held is None:
        # 2 минуты до первой минуты нового плана — как раз окно, в которое студент может отменить заказ
        option = find_slot(db, lines, cafe, "asap", None, now, dine_in=order.dine_in)
        if option is not None:
            try:
                with db.begin_nested():
                    held = hold_plan(db, order, cafe, items, lines, option.pickup_from, option.plan)
                    moved = True
            except Taken:
                held = None
    if held is None:                                                   # до последней выдачи интервала нет
        savepoint.rollback()
        cancel_order(db, order, actor, "kitchen_late", "кухня не успевает до закрытия", now)
        return {"order_id": order.id, "status": "cancelled", "moved": False}
    savepoint.commit()
    db.execute(
        text("""
            UPDATE orders SET pickup_slot_id = :slot_id, start_cook_at = :first, hold_until = :hold_until,
                              early_slot_id = NULL, cancel_until = CASE WHEN :moved THEN :until ELSE cancel_until END
             WHERE id = :id
        """),
        {"id": order.id, "slot_id": held.slot_id, "first": held.start_cook_at, "hold_until": held.hold_until,
         "moved": moved, "until": now + CANCEL_WINDOW},
    )
    log_action(db, order, f"replanned:{hhmm(old)}→{hhmm(held.pickup_from)}", actor, now)
    if moved:
        new_to = held.pickup_from + timedelta(minutes=SLOT)
        add_push(db, order, f"Кухня не успевает к {hhmm(old)}. Новое время — {hhmm(held.pickup_from)}–{hhmm(new_to)}. "
                            "Можно отменить заказ с возвратом", now)
    notify_screens(db, order, order.status)
    return {"order_id": order.id, "status": order.status, "moved": moved,
            "pickup_from": held.pickup_from.isoformat(), "start_cook_at": held.start_cook_at.isoformat(),
            "cancel_until": (now + CANCEL_WINDOW).isoformat() if moved else None}


def mark_misissued(db: Session, order, admin_id: int, now: datetime) -> dict:
    """«Пакет выдан по ошибке»: пакет этого заказа отдали другому. Заказ снова готовится и идёт на кухне первым,
    кассир видит пометку при скане, а если кухня не успевает — заказ отменяется с полным возвратом."""
    if order.status != "ready":
        raise AppError("invalid_transition", "Пометка — для готового заказа, чей пакет отдали другому. "
                                             "Если заказ выдан по его коду, оформите возврат по жалобе")
    back = db.execute(
        text("""
            UPDATE orders SET status = 'cooking', misissued_at = :now, ready_at = NULL, early_slot_id = NULL,
                              shelf_code = NULL,
                              hold_until = (SELECT s.ends_at + make_interval(mins => c.hold_min)
                                              FROM pickup_slots s JOIN cafes c ON c.id = s.cafe_id
                                             WHERE s.id = orders.pickup_slot_id)
             WHERE id = :id AND status = 'ready'
            RETURNING *
        """),
        {"id": order.id, "now": now},
    ).one()
    # ячейка пуста — пакет унесли; новую воркер назначит в начале сборки
    db.execute(text("UPDATE shelves SET state = 'free', order_id = NULL WHERE order_id = :id AND state = 'occupied'"),
               {"id": order.id})
    actor = f"cafe_admin:{admin_id}"
    write_event(db, back, "ready", "cooking", actor, now)
    create_admin_task_once(db, "misissued", order.id, None,
                           f"Пакет заказа № {order.number} выдан по ошибке: заказ готовится заново", now)
    return replan_late(db, back, actor, now)
