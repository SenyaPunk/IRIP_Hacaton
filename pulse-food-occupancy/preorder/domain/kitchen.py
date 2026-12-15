"""Кухня (шаг 9): очередь по колонкам, «Начать», «Начать партию», «Отложил», стоп-лист, «Закончилось совсем».

Все переходы статуса — условным UPDATE … WHERE status = …: если строка не изменилась, ответ 409
invalid_transition. Поэтому «Начать» без подтверждённой оплаты невозможно, а повтор ничего не меняет.
Заказы «Наплыва перед переменой» (шаг 11) на экран кухни не попадают: у них нет повара.
"""

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.events import log_action, notify_screens, write_event
from preorder.domain.locks import lock_order
from preorder.domain.planner import SLOT
from preorder.domain.shelves import assembly_started, assign_cell
from preorder.domain.shortage import report_shortage
from preorder.domain.slots import window_start
from preorder.errors import AppError

BATCH_AHEAD = timedelta(minutes=5)       # сводка партии — когда до первой минуты интервала не больше 5 минут
ASSEMBLY_SIGNAL = timedelta(minutes=1)   # «Сборка № 184 через минуту»
NOT_STARTABLE = {
    "awaiting_payment": "Заказ ещё не оплачен",
    "awaiting_decision": "Ждём ответа студента о поздней оплате",
    "cooking": "Заказ уже готовится",
    "ready": "Заказ уже готов",
}
NOT_RUSH = "NOT EXISTS (SELECT 1 FROM demo_rush_attempts r WHERE r.order_id = o.id)"


def hhmm(moment: datetime) -> str:
    return f"{moment.astimezone(MSK):%H:%M}"


# --- переходы ------------------------------------------------------------------------------------------------------


def start(db: Session, order, actor: str, now: datetime):
    """«Начать»: «Принят» → «Готовится». Студент больше не отменяет заказ сам (кроме 2 минут после переноса)."""
    started = db.execute(
        text("UPDATE orders SET status = 'cooking', cooking_at = :now WHERE id = :id AND status = 'paid' RETURNING *"),
        {"id": order.id, "now": now},
    ).first()
    if started is None:
        raise AppError("invalid_transition", NOT_STARTABLE.get(order.status, "Этот заказ уже нельзя начать"))
    write_event(db, started, "paid", "cooking", actor, now)
    if not started.dine_in and assembly_started(db, started.id, now):   # «Начать» позже минуты сборки
        assign_cell(db, started, now)
    return started


def start_batch(db: Session, cafe_id: str, pickup_from: datetime | None, actor: str, now: datetime) -> list[int]:
    """«Начать партию»: заказы интервала, чья первая минута наступила. Остальные остаются в «Позже»."""
    if pickup_from is None:
        pickup_from = nearest_batch_slot(db, cafe_id, now)
        if pickup_from is None:
            return []
    candidates = db.execute(
        text(f"""
            SELECT o.id FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.cafe_id = :cafe_id AND o.status = 'paid' AND s.starts_at = :pickup_from
               AND o.start_cook_at <= :now AND {NOT_RUSH}
             ORDER BY o.id
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id, "pickup_from": pickup_from, "now": now},
    ).scalars().all()
    started = []
    for order_id in candidates:                    # каждый заказ — своей строкой, по возрастанию id
        order = lock_order(db, order_id)
        if order.status == "paid":                 # пока ждали строку, заказ могли начать или отменить
            start(db, order, actor, now)
            started.append(order_id)
    return started


def nearest_batch_slot(db: Session, cafe_id: str, now: datetime) -> datetime | None:
    """Ближайший интервал с оплаченными заказами, у которых первая минута не дальше 5 минут."""
    return db.execute(
        text(f"""
            SELECT min(s.starts_at) FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.cafe_id = :cafe_id AND o.status = 'paid' AND o.start_cook_at <= :horizon AND {NOT_RUSH}
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id, "horizon": now + BATCH_AHEAD},
    ).scalar()


def set_aside(db: Session, order, actor: str, now: datetime) -> int:
    """«Отложил»: витринные порции заказа отложены для него. Повтор ничего не меняет."""
    if order.status not in ("paid", "cooking"):
        raise AppError("invalid_transition", "Отложить можно порции оплаченного заказа до «Готово»")
    stock = db.execute(text("SELECT count(*) FROM order_items WHERE order_id = :id AND item_kind = 'stock' "
                            "AND state = 'active'"), {"id": order.id}).scalar_one()
    if stock == 0:
        raise AppError("invalid_transition", "В заказе нет порций с витрины")
    changed = db.execute(
        text("""
            UPDATE order_items SET set_aside_at = :now
             WHERE order_id = :id AND item_kind = 'stock' AND state = 'active' AND set_aside_at IS NULL
        """),
        {"id": order.id, "now": now},
    ).rowcount
    if changed:
        log_action(db, order, "set_aside", actor, now)
        notify_screens(db, order, order.status)
    return changed


# --- меню кухни ----------------------------------------------------------------------------------------------------


def update_dish(db: Session, cafe_id: str, dish_id: str, available: bool | None, daily_quota: int | None,
                clear_quota: bool, today) -> dict:
    """Стоп-лист на сегодня и квота блюда. Строка за прошлый день сначала обнуляется, как при брони."""
    row = db.execute(
        text("""
            UPDATE cafe_menu
               SET sold = CASE WHEN quota_date = :today THEN sold ELSE 0 END,
                   reserved = CASE WHEN quota_date = :today THEN reserved ELSE 0 END,
                   available = coalesce(:available, CASE WHEN quota_date = :today THEN available ELSE true END),
                   daily_quota = CASE WHEN :clear_quota THEN NULL ELSE coalesce(:quota, daily_quota) END,
                   quota_date = :today
             WHERE cafe_id = :cafe_id AND dish_id = :dish_id AND in_menu
            RETURNING dish_id, available, daily_quota, sold, reserved
        """),
        {"cafe_id": cafe_id, "dish_id": dish_id, "available": available, "quota": daily_quota,
         "clear_quota": clear_quota, "today": today},
    ).first()
    if row is None:
        raise AppError("not_found", "Такого блюда в меню кафе нет")
    left = None if row.daily_quota is None else max(row.daily_quota - row.sold - row.reserved, 0)
    return {"dish_id": row.dish_id, "available": row.available, "daily_quota": row.daily_quota, "left": left}


def stop_list(db: Session, cafe_id: str, today) -> list[dict]:
    """Меню своего кафе для повара: что в стоп-листе, квота и остаток на сегодня (вчерашние продажи не в счёт)."""
    rows = db.execute(
        text("""
            SELECT m.dish_id, d.name, m.item_kind, m.price_rub, m.daily_quota,
                   CASE WHEN m.quota_date = :today THEN m.available ELSE true END AS available,
                   CASE WHEN m.quota_date = :today THEN m.sold + m.reserved ELSE 0 END AS taken
              FROM cafe_menu m JOIN dishes d ON d.id = m.dish_id
             WHERE m.cafe_id = :cafe_id AND m.in_menu
             ORDER BY m.item_kind, d.name
        """),
        {"cafe_id": cafe_id, "today": today},
    ).all()
    return [{"dish_id": r.dish_id, "name": r.name, "kind": r.item_kind, "price_rub": r.price_rub,
             "available": r.available, "daily_quota": r.daily_quota, "taken": r.taken,
             "left": None if r.daily_quota is None else max(r.daily_quota - r.taken, 0)} for r in rows]


def dish_sold_out(db: Session, cafe_id: str, dish_id: str, actor: str, now: datetime) -> dict:
    """«Закончилось совсем»: стоп-лист и «Нет в наличии» во всех оплаченных и не начатых заказах кафе."""
    update_dish(db, cafe_id, dish_id, False, None, False, now.astimezone(MSK).date())
    orders = db.execute(
        text(f"""
            SELECT DISTINCT o.id FROM orders o JOIN order_items i ON i.order_id = o.id
             WHERE o.cafe_id = :cafe_id AND o.status = 'paid' AND i.dish_id = :dish_id AND i.state = 'active'
               AND {NOT_RUSH}
             ORDER BY o.id
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id, "dish_id": dish_id},
    ).scalars().all()
    asked, cancelled = [], []
    for order_id in orders:                       # строки заказов — по возрастанию id, как в «Начать партию»
        for item in db.execute(text("SELECT id, qty FROM order_items WHERE order_id = :o AND dish_id = :d "
                                    "AND state = 'active' ORDER BY id"), {"o": order_id, "d": dish_id}).all():
            result = report_shortage(db, order_id, cafe_id, item.id, item.qty, actor, now)
            if result["cancelled"]:
                cancelled.append(order_id)
                break
        else:
            asked.append(order_id)
    return {"dish_id": dish_id, "available": False, "asked": asked, "cancelled": cancelled}


# --- очередь ---------------------------------------------------------------------------------------------------------


def kitchen_queue(db: Session, cafe_id: str, now: datetime) -> dict:
    """Экран кухни: «Позже», «Пора начать», «Готовится», «Готово», список «Отложите» и сводка партии."""
    orders = db.execute(
        text(f"""
            SELECT o.id, o.number, o.status, o.dine_in, o.bags, o.shelf_code, o.start_cook_at, o.cancel_until,
                   o.misissued_at, o.ready_at, s.starts_at, s.ends_at,
                   EXISTS (SELECT 1 FROM order_decisions d WHERE d.order_id = o.id AND d.status = 'open'
                            AND d.kind = 'item_unavailable') AS asking
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.cafe_id = :cafe_id AND o.status IN ('paid', 'cooking', 'ready') AND {NOT_RUSH}
             ORDER BY o.misissued_at IS NULL, o.start_cook_at, o.number
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id},
    ).all()
    ids = [o.id for o in orders]
    items = defaultdict(list)
    for row in db.execute(
        text("""
            SELECT id, order_id, dish_id, name_snapshot, qty, item_kind, state, halal_required, set_aside_at
              FROM order_items WHERE order_id = ANY(:ids) ORDER BY id
        """),
        {"ids": ids},
    ):
        items[row.order_id].append(row)
    segments = defaultdict(list)
    for row in db.execute(
        text("SELECT order_id, order_item_id, kind, lane, starts_at FROM kitchen_segments "
             "WHERE order_id = ANY(:ids) ORDER BY starts_at, lane"),
        {"ids": ids},
    ):
        segments[row.order_id].append(row)
    columns = {"later": [], "start_now": [], "cooking": [], "ready": []}
    for order in orders:
        card = order_card(order, items[order.id], segments[order.id], now)
        columns[column_of(order, now)].append(card)
    return {
        "cafe_id": cafe_id,
        "columns": columns,
        "set_aside": set_aside_list(orders, items),
        "batch": batch_summary(db, cafe_id, now),
        "over_limit": over_limit(db, cafe_id, now),
    }


def column_of(order, now: datetime) -> str:
    if order.status == "paid":
        return "start_now" if order.start_cook_at <= now else "later"
    return order.status


def order_card(order, items: list, segments: list, now: datetime) -> dict:
    """Карточка: номер, позиции с временем старта блюд, интервал, ячейка, вопрос о составе."""
    assembly = next((s.starts_at for s in segments if s.kind == "assembly"), None)
    return {
        "order_id": order.id,
        "number": order.number,
        "status": order.status,
        "pickup_from": order.starts_at.isoformat(),
        "pickup_to": order.ends_at.isoformat(),
        "dine": "dine_in" if order.dine_in else "takeaway",
        "bags": order.bags,
        "shelf_code": order.shelf_code,
        "shelf_hint": shelf_hint(order, assembly, now),
        "start_cook_at": order.start_cook_at.isoformat(),
        "assembly_at": None if assembly is None else assembly.isoformat(),
        "assembly_soon": (order.status in ("paid", "cooking") and assembly is not None
                          and assembly - ASSEMBLY_SIGNAL <= now < assembly),
        "plan_text": plan_text(items, segments),
        "question": "Вопрос студенту о составе" if order.asking else None,
        "misissued": order.misissued_at is not None,
        "ready_at": None if order.ready_at is None else order.ready_at.isoformat(),
        "items": [{
            "item_id": i.id, "dish_id": i.dish_id, "name": i.name_snapshot, "qty": i.qty, "kind": i.item_kind,
            "state": i.state, "halal": i.halal_required, "set_aside": i.set_aside_at is not None,
            "starts_at": [s.starts_at.isoformat() for s in segments if s.order_item_id == i.id],
        } for i in items],
    }


def shelf_hint(order, assembly: datetime | None, now: datetime) -> str | None:
    if order.dine_in:
        return "В зале — без ячейки"
    if order.shelf_code:
        return f"Поставьте в {order.shelf_code}" if order.status != "ready" else f"Ячейка {order.shelf_code}"
    if order.status == "cooking" and assembly is not None and assembly <= now:
        return "Нет свободной ячейки"              # воркер повторит через 10 секунд, кассир снимет пакеты
    return None


def plan_text(items: list, segments: list) -> str:
    """«Чай — 12:24, сэндвич — 12:26, сборка — 12:29»: блюда в порядке старта, затем сборка."""
    names = {i.id: i.name_snapshot for i in items if i.state == "active"}
    starts: dict[int, list[str]] = {}
    for seg in segments:
        if seg.kind == "dish" and seg.order_item_id in names:
            starts.setdefault(seg.order_item_id, []).append(hhmm(seg.starts_at))
    parts = [f"{names[item_id]} — {', '.join(times)}" for item_id, times in starts.items()]
    assembly = next((s for s in segments if s.kind == "assembly"), None)
    if assembly is not None:
        parts.append(f"сборка — {hhmm(assembly.starts_at)}")
    parts = [p[:1].lower() + p[1:] if n else p for n, p in enumerate(parts)]
    return ", ".join(parts)


def set_aside_list(orders: list, items: dict) -> list[dict]:
    """«Отложите»: витринные порции оплаченных заказов, которые ещё не отложены: «Круассан × 1, морс × 1 — № 184»."""
    result = []
    for order in orders:
        if order.status not in ("paid", "cooking"):
            continue
        waiting = [i for i in items[order.id] if i.item_kind == "stock" and i.state == "active" and not i.set_aside_at]
        if not waiting:
            continue
        lines = [f"{i.name_snapshot} × {i.qty}" for i in waiting]
        lines = [line[:1].lower() + line[1:] if n else line for n, line in enumerate(lines)]
        result.append({"order_id": order.id, "number": order.number,
                       "items": [{"name": i.name_snapshot, "qty": i.qty} for i in waiting],
                       "text": f"{', '.join(lines)} — № {order.number}"})
    return result


def batch_summary(db: Session, cafe_id: str, now: datetime) -> dict | None:
    """«К 12:30: сэндвич × 5, чай × 3» — ближайший интервал, если до первой минуты его заказов ≤ 5 минут."""
    pickup_from = nearest_batch_slot(db, cafe_id, now)
    if pickup_from is None:
        return None
    rows = db.execute(
        text(f"""
            SELECT i.name_snapshot AS name, sum(i.qty) AS qty, min(o.start_cook_at) AS first
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
              JOIN order_items i ON i.order_id = o.id
             WHERE o.cafe_id = :cafe_id AND o.status = 'paid' AND s.starts_at = :pickup_from
               AND i.state = 'active' AND i.item_kind = 'cook' AND {NOT_RUSH}
             GROUP BY i.name_snapshot ORDER BY sum(i.qty) DESC, i.name_snapshot
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id, "pickup_from": pickup_from},
    ).all()
    startable = db.execute(
        text(f"""
            SELECT count(*) FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.cafe_id = :cafe_id AND o.status = 'paid' AND s.starts_at = :pickup_from
               AND o.start_cook_at <= :now AND {NOT_RUSH}
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id, "pickup_from": pickup_from, "now": now},
    ).scalar_one()
    dishes = [f"{r.name[:1].lower() + r.name[1:]} × {r.qty}" for r in rows]
    return {"pickup_from": pickup_from.isoformat(), "startable": startable,
            "items": [{"name": r.name, "qty": r.qty} for r in rows],
            "text": f"К {hhmm(pickup_from)}: {', '.join(dishes)}" if dishes else f"К {hhmm(pickup_from)}: только витрина"}


def over_limit(db: Session, cafe_id: str, now: datetime) -> list[dict]:
    """«Сверх лимита»: окна, где на дорожке занято больше лимита (например, после снижения доли предзаказа)."""
    rows = db.execute(
        text("""
            SELECT w.starts_at, w.ends_at, w.lane_cap_min, s.lane,
                   sum(EXTRACT(EPOCH FROM (least(s.ends_at, w.ends_at) - greatest(s.starts_at, w.starts_at))) / 60)
                       AS used
              FROM kitchen_windows w
              JOIN kitchen_segments s ON s.cafe_id = w.cafe_id AND s.starts_at < w.ends_at AND s.ends_at > w.starts_at
             WHERE w.cafe_id = :cafe_id AND w.ends_at > :since
             GROUP BY w.starts_at, w.ends_at, w.lane_cap_min, s.lane
            HAVING sum(EXTRACT(EPOCH FROM (least(s.ends_at, w.ends_at) - greatest(s.starts_at, w.starts_at))) / 60)
                   > w.lane_cap_min
             ORDER BY w.starts_at, s.lane
        """),
        {"cafe_id": cafe_id, "since": window_start(now)},
    ).all()
    return [{"window": f"{hhmm(r.starts_at)}–{hhmm(r.ends_at)}", "lane": r.lane, "used_min": int(r.used),
             "cap_min": r.lane_cap_min, "text": "Сверх лимита"} for r in rows]


def slot_end(starts_at: datetime) -> datetime:
    return starts_at + timedelta(minutes=SLOT)
