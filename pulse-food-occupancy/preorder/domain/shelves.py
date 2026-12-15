"""Полка и готовность (шаг 9, раздел 7): ячейка в начале сборки, «Готово», смена ячейки, отмена «Готово»,
«Убрал с Б-3», «Не забран», напоминание и раннее приглашение по факту у стойки.

Ячейку система назначает в начале сборки, «Готово» нажимают, когда пакет уже в ячейке. Ячейка в состоянии
to_remove занята, пока кассир не нажмёт «Убрал»: так новый заказ не попадёт туда, где стоит старый пакет.
Приглашение подойти раньше считается только по факту у стойки (COUNTER_FACT), а не по плану counter_used.
"""

from datetime import datetime, timedelta

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.cafes import floor_label
from preorder.domain.events import add_push, log_action, notify_screens, write_event
from preorder.domain.locks import lock_cafe, try_lock_order
from preorder.domain.orders import clear_halal_marks, revoke_pickup_token
from preorder.errors import AppError

UNREADY_BY_COOK = timedelta(minutes=2)      # ошибочное «Готово» повар отменяет сам в течение 2 минут
MIN_WALK = timedelta(minutes=3)             # меньше — студент не успеет дойти: в последние 3 минуты не зовём
REMIND_AFTER = timedelta(minutes=5)         # одно напоминание через 5 минут после конца интервала
NO_SHOW_RULE = "Деньги за незабранный заказ не возвращаются"   # правило кафе по умолчанию (раздел 7)
NOT_RUSH = "NOT EXISTS (SELECT 1 FROM demo_rush_attempts r WHERE r.order_id = o.id)"

ASSIGN_CELL = text("""
    UPDATE shelves SET state = 'occupied', order_id = :order_id
     WHERE (cafe_id, code) = (
             SELECT cafe_id, code FROM shelves
              WHERE cafe_id = :cafe_id AND state = 'free'      -- to_remove не свободна, пока кассир не снимет пакет
              ORDER BY length(code), code                      -- Б-2 раньше Б-10
              LIMIT 1
                FOR UPDATE SKIP LOCKED)
    RETURNING code
""")

COUNTER_FACT = text("""
    SELECT coalesce(sum(o.bags), 0) FROM orders o JOIN pickup_slots p ON p.id = o.pickup_slot_id
     WHERE o.cafe_id = :cafe_id
       AND (   (o.status = 'issued' AND o.issued_at >= :starts_at)                  -- выданы в этом интервале
            OR (o.status IN ('paid', 'cooking', 'ready') AND p.starts_at <= :now)    -- их время началось: ждём и опоздавших
            OR (o.status = 'ready' AND o.early_slot_id = :slot_id))                   -- действующие приглашения сюда
""")


def hhmm(moment: datetime) -> str:
    return f"{moment.astimezone(MSK):%H:%M}"


def order_place(db: Session, order_id: int):
    """Заказ с интервалом, этажом, стойкой и сроком хранения кафе — для текстов и проверок."""
    return db.execute(
        text("""
            SELECT o.*, s.starts_at AS pickup_from, s.ends_at AS pickup_to, c.floor, c.counter_label, c.hold_min
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id JOIN cafes c ON c.id = o.cafe_id
             WHERE o.id = :id
        """),
        {"id": order_id},
    ).one()


# --- ячейка в начале сборки -------------------------------------------------------------------------------------


def assign_cell(db: Session, order, now: datetime) -> str | None:
    """Первая свободная ячейка кафе — заказу «С собой». None: свободных нет, воркер повторит."""
    code = db.execute(ASSIGN_CELL, {"order_id": order.id, "cafe_id": order.cafe_id}).scalar()
    if code is None:
        return None
    db.execute(text("UPDATE orders SET shelf_code = :code WHERE id = :id"), {"code": code, "id": order.id})
    log_action(db, order, f"shelf:{code}", "system", now)
    notify_screens(db, order, order.status)
    return code


def assembly_started(db: Session, order_id: int, now: datetime) -> bool:
    return db.execute(
        text("SELECT EXISTS (SELECT 1 FROM kitchen_segments WHERE order_id = :id AND kind = 'assembly' "
             "AND starts_at <= :now)"),
        {"id": order_id, "now": now},
    ).scalar_one()


def assign_shelves(engine: Engine, now: datetime) -> int:
    """Воркер: заказам «С собой» в «Готовится», у которых началась минута сборки, — ячейка (раз в проход)."""
    with Session(engine) as db:
        due = db.execute(
            text(f"""
                SELECT o.id FROM orders o
                 WHERE o.status = 'cooking' AND NOT o.dine_in AND o.shelf_code IS NULL AND {NOT_RUSH}
                   AND EXISTS (SELECT 1 FROM kitchen_segments s WHERE s.order_id = o.id AND s.kind = 'assembly'
                                AND s.starts_at <= :now)
                 ORDER BY o.id
            """),  # noqa: S608 — в SQL только константы модуля
            {"now": now},
        ).scalars().all()
    assigned = 0
    for order_id in due:
        with Session(engine) as db:
            order = try_lock_order(db, order_id)
            if order is not None and order.status == "cooking" and order.shelf_code is None:
                assigned += assign_cell(db, order, now) is not None
            db.commit()
    return assigned


# --- «Готово» и его отмена --------------------------------------------------------------------------------------


def ready(db: Session, order, actor: str, now: datetime):
    """«Готово»: пакет уже в ячейке. Срок хранения — от позднего из конца интервала и «Готово»."""
    if order.status != "cooking":
        raise AppError("invalid_transition", {"paid": "Сначала нажмите «Начать»", "ready": "Заказ уже готов"}
                       .get(order.status, "Этот заказ нельзя отметить готовым"))
    asking = db.execute(text("SELECT EXISTS (SELECT 1 FROM order_decisions WHERE order_id = :id AND status = 'open')"),
                        {"id": order.id}).scalar_one()
    if asking:
        raise AppError("invalid_transition", "Ждём ответа студента о составе — «Готово» после ответа")
    if not order.dine_in and order.shelf_code is None:
        raise AppError("invalid_transition", "Ячейка ещё не назначена: поставьте пакет, когда карточка покажет ячейку")
    place = order_place(db, order.id)
    hold_until = max(place.pickup_to, now) + timedelta(minutes=place.hold_min)
    done = db.execute(
        text("""
            UPDATE orders SET status = 'ready', ready_at = :now, hold_until = :hold_until
             WHERE id = :id AND status = 'cooking'
            RETURNING *
        """),
        {"id": order.id, "now": now, "hold_until": hold_until},
    ).one()
    title, body = f"Заказ № {place.number} готов", ready_body(place)
    write_event(db, done, "cooking", "ready", actor, now, push=None)
    add_push(db, done, f"{title}. {body}", now, title=title, body=body, url=f"/food/orders/{order.id}",
             tag=f"order-{order.id}-ready", expires_at=hold_until.isoformat())
    until = invite_early_if_space(db, order_place(db, order.id), now)
    if until is not None:
        add_invite_push(db, place, until, now)
    return done


def ready_body(place) -> str:
    """«Время выдачи — 12:30–12:35, этаж −1, стойка Б» (раздел 11)."""
    return (f"Время выдачи — {hhmm(place.pickup_from)}–{hhmm(place.pickup_to)}, "
            f"этаж {floor_label(place.floor)}, стойка {place.counter_label}")


def unready(db: Session, order, actor: str, now: datetime, by_admin: bool = False):
    """Отмена ошибочного «Готово»: повар — в течение 2 минут, администратор кафе — позже, пока не выдан."""
    if order.status != "ready":
        raise AppError("invalid_transition", "Отменить «Готово» можно только у готового и ещё не выданного заказа")
    if not by_admin and now > order.ready_at + UNREADY_BY_COOK:
        raise AppError("invalid_transition", "Прошло больше 2 минут — отменить «Готово» может администратор кафе")
    place = order_place(db, order.id)
    back = db.execute(
        text("""
            UPDATE orders SET status = 'cooking', ready_at = NULL, early_slot_id = NULL, shelf_code = NULL,
                              hold_until = :hold_until
             WHERE id = :id AND status = 'ready'
            RETURNING *
        """),
        {"id": order.id, "hold_until": place.pickup_to + timedelta(minutes=place.hold_min)},
    ).one()
    # ячейка освобождается, новую воркер назначит, как в начале сборки; приглашение снято — место у стойки вернулось
    db.execute(text("UPDATE shelves SET state = 'free', order_id = NULL WHERE order_id = :id AND state = 'occupied'"),
               {"id": order.id})
    write_event(db, back, "ready", "cooking", actor, now)
    title = f"Заказ № {place.number} ещё готовится"
    add_push(db, back, title, now, title=title, body="Пришлём уведомление, когда он будет готов",
             url=f"/food/orders/{order.id}", tag=f"order-{order.id}-ready", close_tags=[f"order-{order.id}-invite"])
    return back


def change_shelf(db: Session, order, code: str, actor: str, now: datetime) -> str:
    """Назначенная ячейка физически занята: повар берёт другую, прежняя получает задачу «Снимите пакет»."""
    if order.dine_in or order.status not in ("cooking", "ready"):
        raise AppError("invalid_transition", "Ячейку меняют у заказа «С собой», который готовится или готов")
    taken = db.execute(
        text("""
            UPDATE shelves SET state = 'occupied', order_id = :order_id
             WHERE cafe_id = :cafe_id AND code = :code AND state = 'free'
            RETURNING code
        """),
        {"order_id": order.id, "cafe_id": order.cafe_id, "code": code},
    ).scalar()
    if taken is None:
        raise AppError("invalid_transition", f"Ячейка {code} не свободна")
    if order.shelf_code is not None:
        db.execute(
            text("UPDATE shelves SET state = 'to_remove' WHERE cafe_id = :cafe_id AND code = :code "
                 "AND order_id = :order_id AND state = 'occupied'"),
            {"cafe_id": order.cafe_id, "code": order.shelf_code, "order_id": order.id},
        )
    db.execute(text("UPDATE orders SET shelf_code = :code WHERE id = :id"), {"code": code, "id": order.id})
    log_action(db, order, f"shelf:{order.shelf_code or '—'}→{code}", actor, now)
    notify_screens(db, order, order.status)
    return code


def clear_shelf(db: Session, cafe_id: str, code: str, actor: str, now: datetime) -> dict:
    """«Убрал с Б-3»: ячейка в to_remove снова свободна."""
    row = db.execute(
        text("""
            UPDATE shelves SET state = 'free', order_id = NULL
             WHERE cafe_id = :cafe_id AND code = :code AND state = 'to_remove'
            RETURNING code, (SELECT order_id FROM shelves WHERE cafe_id = :cafe_id AND code = :code) AS order_id
        """),
        {"cafe_id": cafe_id, "code": code},
    ).first()
    if row is None:
        raise AppError("invalid_transition", f"С ячейки {code} снимать нечего")
    if row.order_id is not None:
        order = db.execute(text("SELECT * FROM orders WHERE id = :id"), {"id": row.order_id}).one()
        log_action(db, order, f"shelf_cleared:{code}", actor, now)
    return {"shelf_code": code, "state": "free"}


# --- раннее приглашение (раздел 7) -----------------------------------------------------------------------------------


def current_slot(db: Session, cafe_id: str, now: datetime):
    return db.execute(
        text("SELECT id, starts_at, ends_at, counter_cap FROM pickup_slots "
             "WHERE cafe_id = :cafe_id AND starts_at <= :now AND ends_at > :now"),
        {"cafe_id": cafe_id, "now": now},
    ).first()


def invite_early_if_space(db: Session, place, now: datetime) -> datetime | None:
    """Позвать раньше можно, если в текущем интервале есть место по факту и не меньше 3 минут до его конца."""
    if place.early_slot_id or now >= place.pickup_from:
        return None
    lock_cafe(db, place.cafe_id)                 # после строки заказа; приглашения одного кафе — по очереди
    slot = current_slot(db, place.cafe_id, now)
    if slot is None or now > slot.ends_at - MIN_WALK:
        return None
    fact = db.execute(COUNTER_FACT, {"cafe_id": place.cafe_id, "starts_at": slot.starts_at, "now": now,
                                     "slot_id": slot.id}).scalar()
    if fact + place.bags > slot.counter_cap:
        return None
    db.execute(text("UPDATE orders SET early_slot_id = :slot WHERE id = :id"), {"slot": slot.id, "id": place.id})
    return slot.ends_at                          # срок приглашения


def add_invite_push(db: Session, place, until: datetime, now: datetime) -> None:
    """«Можно забрать до 12:25. Ваше время 12:40–12:45 сохраняется» — отдельное сообщение со своим сроком."""
    yours = f"Ваше время {hhmm(place.pickup_from)}–{hhmm(place.pickup_to)} сохраняется"
    add_push(db, place, f"Можно забрать до {hhmm(until)}. {yours}", now, title="Можно забрать раньше",
             body=f"Заказ № {place.number} — до {hhmm(until)}. {yours}", url=f"/food/orders/{place.id}",
             tag=f"order-{place.id}-invite", expires_at=until.isoformat())


def invite_waiting(engine: Engine, now: datetime) -> int:
    """Воркер: готовые заказы, чей интервал не начался и кого ещё не звали, — вдруг у стойки освободилось место."""
    with Session(engine) as db:
        waiting = db.execute(
            text(f"""
                SELECT o.id FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
                 WHERE o.status = 'ready' AND o.early_slot_id IS NULL AND s.starts_at > :now AND {NOT_RUSH}
                 ORDER BY s.starts_at, o.ready_at
            """),  # noqa: S608 — в SQL только константы модуля
            {"now": now},
        ).scalars().all()
    invited = 0
    for order_id in waiting:
        with Session(engine) as db:
            order = try_lock_order(db, order_id)
            if order is not None and order.status == "ready" and order.early_slot_id is None:
                place = order_place(db, order_id)
                until = invite_early_if_space(db, place, now)
                if until is not None:
                    add_invite_push(db, place, until, now)
                    notify_screens(db, order, order.status)
                    invited += 1
            db.commit()
    return invited


def board_view(db: Session, cafe_id: str, now: datetime) -> dict:
    """Табло: «Готовится» (с пометкой «к 12:40» у готовых раньше времени) и «Можно забирать». Только номера."""
    rows = db.execute(
        text(f"""
            SELECT o.number, o.status, s.starts_at, e.ends_at AS invited_until
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
              LEFT JOIN pickup_slots e ON e.id = o.early_slot_id
             WHERE o.cafe_id = :cafe_id AND o.status IN ('paid', 'cooking', 'ready') AND {NOT_RUSH}
             ORDER BY s.starts_at, o.number
        """),  # noqa: S608 — в SQL только константы модуля
        {"cafe_id": cafe_id},
    ).all()
    preparing, callable_ = [], []
    for row in rows:
        invited = row.invited_until is not None and now < row.invited_until
        if row.status == "ready" and (row.starts_at <= now or invited):
            callable_.append({"number": row.number})
        else:
            label = f"к {hhmm(row.starts_at)}" if row.status == "ready" else None
            preparing.append({"number": row.number, "label": label})
    cafe = db.execute(text("SELECT floor, counter_label FROM cafes WHERE id = :id"), {"id": cafe_id}).one()
    return {"cafe_id": cafe_id, "floor": cafe.floor, "counter": cafe.counter_label,     # заголовок «Этаж −1 · стойка Б»
            "preparing": preparing, "ready": callable_}


# --- «Не забран» и напоминание ---------------------------------------------------------------------------------------


def mark_not_picked_up(engine: Engine, now: datetime) -> int:
    """Воркер: «Готов» с наступившим концом хранения — «Не забран», код гаснет, ячейка ждёт «Убрал»."""
    with Session(engine) as db:
        due = db.execute(text("SELECT id FROM orders WHERE status = 'ready' AND hold_until <= :now ORDER BY id"),
                         {"now": now}).scalars().all()
    changed = 0
    for order_id in due:
        with Session(engine) as db:
            order = try_lock_order(db, order_id)
            if order is None:
                continue
            gone = db.execute(
                text("UPDATE orders SET status = 'not_picked_up', early_slot_id = NULL "
                     "WHERE id = :id AND status = 'ready' AND hold_until <= :now RETURNING *"),
                {"id": order_id, "now": now},
            ).first()
            if gone is not None:
                db.execute(text("UPDATE shelves SET state = 'to_remove' WHERE order_id = :id AND state = 'occupied'"),
                           {"id": order_id})
                revoke_pickup_token(db, order_id, now)
                clear_halal_marks(db, order_id)
                write_event(db, gone, "ready", "not_picked_up", "system", now,
                            push=f"Заказ № {gone.number} не забрали, срок хранения истёк. {NO_SHOW_RULE}")
                changed += 1
            db.commit()
    return changed


def remind_waiting(engine: Engine, now: datetime) -> int:
    """Воркер: одно напоминание «Заказ ждёт вас на этаже −1» через 5 минут после конца интервала (или «Готово»)."""
    with Session(engine) as db:
        due = db.execute(
            text(f"""
                SELECT o.id FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
                 WHERE o.status = 'ready' AND greatest(s.ends_at, o.ready_at) + :after <= :now AND {NOT_RUSH}
                   AND NOT EXISTS (SELECT 1 FROM order_events e WHERE e.order_id = o.id AND e.action = 'reminder')
                 ORDER BY o.id
            """),  # noqa: S608 — в SQL только константы модуля
            {"now": now, "after": REMIND_AFTER},
        ).scalars().all()
    sent = 0
    for order_id in due:
        with Session(engine) as db:
            order = try_lock_order(db, order_id)
            if order is not None and order.status == "ready":
                place = order_place(db, order_id)
                log_action(db, order, "reminder", "system", now)
                add_push(db, order, f"Заказ ждёт вас на этаже {floor_label(place.floor)}", now,
                         tag=f"order-{order_id}-ready", expires_at=order.hold_until.isoformat())
                sent += 1
            db.commit()
    return sent
