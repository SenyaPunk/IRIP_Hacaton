"""«Нет в наличии» после оплаты (шаг 8; маршрут кухни — шаг 9): вопрос студенту о составе.

Если не хватает части порций, недостающие уходят в отдельную строку со статусом unavailable, иначе вся
позиция. Закончилось всё — заказ отменяется сам с полным возвратом, без вопроса. Иначе открывается один
вопрос на заказ (или растёт его версия) со сроком 3 минуты и ответом по умолчанию «Забрать без неё».
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.cancel import cancel_order
from preorder.domain.decisions import ask_about_shortage, decision_view, lower_first
from preorder.domain.events import add_push, log_action, notify_screens
from preorder.domain.locks import lock_cafe, lock_order
from preorder.domain.refunds import reconcile_refunds
from preorder.domain.slots import CartLine, bags_for
from preorder.errors import AppError

SHORT_STATUSES = ("paid", "cooking")       # после оплаты и до «Готово»


def report_shortage(db: Session, order_id: int, cafe_id: str, item_id: int, missing_qty: int, actor: str,
                    now: datetime) -> dict:
    """«чай: не хватает 1 из 2». Возвращает вопрос студенту или отметку, что заказ отменён целиком."""
    order = lock_order(db, order_id)
    if order is None or order.cafe_id != cafe_id:
        raise AppError("not_found", "Заказ не найден")
    if order.status not in SHORT_STATUSES:
        raise AppError("invalid_transition", "Нехватку отмечают у оплаченного заказа до «Готово»")
    item = db.execute(text("SELECT * FROM order_items WHERE id = :id AND order_id = :order_id AND state = 'active'"),
                      {"id": item_id, "order_id": order_id}).first()
    if item is None:
        raise AppError("not_found", "Такой позиции в заказе нет")
    if not 1 <= missing_qty <= item.qty:
        raise AppError("validation_error", f"Не хватает - от 1 до {item.qty} порций")
    missing_id = split_missing(db, item, missing_qty)
    log_action(db, order, f"item_unavailable:{item.dish_id}:{missing_qty}", actor, now)
    # квота дня порции не возвращает: их нет, и другому студенту их тоже не продать (стоп-лист — решение повара)
    left = db.execute(text("SELECT count(*) FROM order_items WHERE order_id = :id AND state = 'active'"),
                      {"id": order_id}).scalar_one()
    if left == 0:                          # закончились все позиции: вопроса нет, полный возврат, QR гаснет
        cancel_order(db, order, actor, "all_unavailable", "закончились все позиции", now)
        return {"cancelled": True, "decision": None}
    entry = {"item_id": item.id, "missing_item_id": missing_id, "dish_id": item.dish_id, "name": item.name_snapshot,
             "missing_qty": missing_qty, "price_rub": item.price_snapshot}
    question = decision_view(db, ask_about_shortage(db, order_id, entry, now))
    add_push(db, order, question["text"], now)
    notify_screens(db, order, order.status)
    return {"cancelled": False, "decision": question}


def split_missing(db: Session, item, missing_qty: int) -> int:
    """Недостающие порции — в строку unavailable. Возвращает её id."""
    if missing_qty == item.qty:
        db.execute(text("UPDATE order_items SET state = 'unavailable' WHERE id = :id"), {"id": item.id})
        return item.id
    db.execute(text("UPDATE order_items SET qty = qty - :n WHERE id = :id"), {"n": missing_qty, "id": item.id})
    return db.execute(
        text("""
            INSERT INTO order_items (order_id, dish_id, name_snapshot, price_snapshot, qty, item_kind, work_min,
                                     lead_min, ready_hold_min, halal_required, state)
            SELECT order_id, dish_id, name_snapshot, price_snapshot, :n, item_kind, work_min, lead_min,
                   ready_hold_min, halal_required, 'unavailable'
              FROM order_items WHERE id = :id
            RETURNING id
        """),
        {"n": missing_qty, "id": item.id},
    ).scalar_one()


def take_without_missing(db: Session, order, decision, now: datetime) -> None:
    """«Забрать без неё»: позиции removed, их отрезки уходят, пакетов и места у стойки меньше, возврат за них."""
    lock_cafe(db, order.cafe_id)                  # план кафе меняется строго по очереди
    for entry in decision.items:
        db.execute(text("UPDATE order_items SET state = 'removed' WHERE id = :id AND state = 'unavailable'"),
                   {"id": entry["missing_item_id"]})
        whole = entry["item_id"] == entry["missing_item_id"]
        db.execute(
            text("""
                DELETE FROM kitchen_segments WHERE id IN (
                  SELECT id FROM kitchen_segments WHERE order_item_id = :item_id
                   ORDER BY starts_at DESC LIMIT :n)
            """),
            {"item_id": entry["item_id"], "n": 10_000 if whole else entry["missing_qty"]},
        )
    shrink_bags(db, order)
    # план заказа без удалённых порций: первая закреплённая минута могла сдвинуться (правило опоздания кухни)
    db.execute(
        text("""
            UPDATE orders SET start_cook_at = s.first
              FROM (SELECT min(starts_at) AS first FROM kitchen_segments WHERE order_id = :id) s
             WHERE id = :id AND s.first IS NOT NULL
        """),
        {"id": order.id},
    )
    refunded = 0
    for payment_id in db.execute(text("SELECT id FROM payments WHERE order_id = :id AND applied"),
                                 {"id": order.id}).scalars():
        refunded += reconcile_refunds(db, payment_id, now, "item_removed") or 0
    names = ", ".join(dict.fromkeys(lower_first(entry["name"]) for entry in decision.items))
    text_ = f"Заказ № {order.number} соберём без: {names}"
    if refunded:
        text_ += f". Вернём {refunded} ₽ тем же способом, которым вы платили"
    add_push(db, order, text_, now)
    notify_screens(db, order, order.status)


def shrink_bags(db: Session, order) -> None:
    """Пакетов стало меньше — место у стойки освобождается."""
    per_bag = db.execute(text("SELECT items_per_bag FROM cafes WHERE id = :id"), {"id": order.cafe_id}).scalar_one()
    lines = [CartLine(r.dish_id, r.qty, 0, 0, 0) for r in db.execute(
        text("SELECT dish_id, qty FROM order_items WHERE order_id = :id AND state = 'active'"), {"id": order.id})]
    bags = bags_for(lines, per_bag)
    if bags < order.bags:
        db.execute(text("UPDATE pickup_slots SET counter_used = GREATEST(counter_used - :n, 0) WHERE id = :slot"),
                   {"n": order.bags - bags, "slot": order.pickup_slot_id})
        db.execute(text("UPDATE orders SET bags = :bags WHERE id = :id"), {"bags": bags, "id": order.id})
