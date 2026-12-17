"""Заказ (шаг 6): оформление одной транзакцией, просмотр и снятие неоплаченного резерва.

Порядок блокировок везде один: строка студента (при оформлении) → строка заказа → замок кафе → строка токена.
Резерв — минуты повара, место у стойки, ячейка на всё хранение и порции из квот — держится до срока оплаты.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.cafes import ceil_minute, last_pickup, next_slot_start
from preorder.domain.decisions import decision_view, open_question
from preorder.domain.events import write_event
from preorder.domain.locks import lock_cafe
from preorder.domain.planner import SLOT, plan_order
from preorder.domain.routing import (
    CartItem,
    Student,
    choose_option,
    item_problem,
    last_pickup_error,
    load_cafes,
    load_offers,
    option_view,
    reason_text,
    total_rub,
)
from preorder.domain.slots import (
    PAY_MIN,
    bags_for,
    cart_lines,
    count_to_remove,
    expand,
    load_cafe,
    load_kitchen,
    to_dt,
    to_min,
    window_start,
)
from preorder.domain.tokens import issue_pickup_token
from preorder.errors import AppError

RESERVE = timedelta(minutes=5)          # срок оплаты: 5 минут или первая закреплённая минута — что раньше
ACTIVE = ("awaiting_payment", "paid", "awaiting_decision", "cooking", "ready")
MAX_ACTIVE = 3                          # не больше трёх активных заказов
PENDING_GRACE = timedelta(seconds=60)   # платёж в обработке: резерв держится ещё 60 секунд
EXPIRE_BATCH = 50
SOLD_OUT_PROBLEMS = ("Закончилось сегодня", "Много людей у кассы")
# push и баннер в приложении (раздел 11)
EXPIRED_TEXT = "Время на оплату вышло, заказ снят. Если банк всё же спишет деньги, мы примем заказ или вернём их"


@dataclass(frozen=True)
class OrderRequest:
    items: list[CartItem]
    mode: str                           # asap | scheduled
    wanted: datetime | None             # «Ко времени»: что просил студент
    allow_earlier: bool
    dine_in: bool                       # «В зале»: ячейки нет
    exclude_allergens: frozenset[str]   # только для выбора кафе, нигде не сохраняется
    cafe_id: str
    pickup_from: datetime
    shown_total_rub: int
    point: str | None = None            # точка питания из корзины: новый вариант при 409 — из неё же


class Taken(Exception):
    """Резерв не встал: место заняли, пока студент смотрел вариант. Код и текст — для ответа 409."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def lock_user(db: Session, user_id: int) -> None:
    """Запросы одного студента — по очереди: лимиты проверяются под этой блокировкой."""
    if db.execute(text("SELECT id FROM users WHERE id = :id FOR UPDATE"), {"id": user_id}).first() is None:
        raise AppError("unauthorized", "Войдите заново")       # аккаунта из токена уже нет


def check_limits(db: Session, user_id: int) -> None:
    row = db.execute(
        text("""
            SELECT count(*) AS active,
                   max(id) FILTER (WHERE status = 'awaiting_payment') AS unpaid
              FROM orders WHERE user_id = :user_id AND status = ANY(:active)
        """),
        {"user_id": user_id, "active": list(ACTIVE)},
    ).one()
    if row.unpaid is not None:
        raise AppError("limit_reached", "Сначала оплатите предыдущий заказ: неоплаченный резерв может быть только один",
                       extra={"order_id": row.unpaid})
    if row.active >= MAX_ACTIVE:
        raise AppError("limit_reached", f"Одновременно можно держать не больше {MAX_ACTIVE} заказов")


def check_cafe(db: Session, req: OrderRequest, student: Student, now: datetime):
    """Те же условия, что в filter_cafes, для выбранного кафе: часы, «Только 1-й этаж», наличие, халяль, аллергены."""
    cafes = load_cafes(db, now)
    cafe = next((c for c in cafes if c.id == req.cafe_id), None)
    if cafe is None:
        raise AppError("not_found", "Такого кафе нет")
    if req.point is not None and cafe.point != req.point:
        raise AppError("validation_error", "Это кафе относится к другой точке питания")
    if student.floor1_only and cafe.floor != 1:
        raise AppError("validation_error", "Вам доступен только 1-й этаж")
    if not cafe.open:
        raise AppError("cafe_closed", "Кафе сейчас не принимает заказы")
    offers = load_offers(db, now)
    problems = [(item, item_problem(item, cafe, offers, req.exclude_allergens)) for item in req.items]
    blocking = [{"item": item.dish_id, "reason": reason_text(db, item, problem, student, cafes, offers)}
                for item, problem in problems if problem is not None]
    if blocking:
        sold_out = all(problem in SOLD_OUT_PROBLEMS or problem.startswith("Осталось")
                       for _, problem in problems if problem is not None)
        raise AppError("quota_exhausted" if sold_out else "validation_error", blocking[0]["reason"],
                       extra={"blocking_items": blocking})
    return cafe, offers


def check_pickup(req: OrderRequest, slot_cafe, now: datetime) -> datetime:
    T = req.pickup_from.astimezone(MSK)
    if T != next_slot_start(T):
        raise AppError("validation_error", "Интервал выдачи начинается с минуты, кратной пяти")
    last = last_pickup(slot_cafe.closes_at, slot_cafe.hold_min)
    if T.date() != now.astimezone(MSK).date() or T > last:                # на завтра заказ не принимается
        raise last_pickup_error(last)
    return T


def take_counter_place(db: Session, cafe_id: str, T: datetime, bags: int) -> int:
    slot_id = db.execute(
        text("""
            UPDATE pickup_slots SET counter_used = counter_used + :bags
             WHERE cafe_id = :cafe_id AND starts_at = :pickup_from AND counter_used + :bags <= counter_cap
            RETURNING id
        """),
        {"cafe_id": cafe_id, "pickup_from": T, "bags": bags},
    ).scalar()
    if slot_id is None:
        raise Taken("slot_full", "Это время уже заняли")
    return slot_id


def shelf_range(assembly_at: datetime, T: datetime, hold_min: int) -> tuple[datetime, datetime, int]:
    """Ячейка нужна с окна сборки до конца хранения T + 5 + hold_min: начало, конец и число интервалов."""
    first = window_start(assembly_at)
    hold_end = T + timedelta(minutes=SLOT + hold_min)
    need = -(-(hold_end - first) // timedelta(minutes=SLOT))       # вверх: при hold_min не кратном 5 тоже верно
    return first, hold_end, need


def take_shelf_cell(db: Session, slot_cafe, assembly_at: datetime, T: datetime) -> None:
    first, hold_end, need = shelf_range(assembly_at, T, slot_cafe.hold_min)
    got = db.execute(
        text("""
            UPDATE pickup_slots SET shelf_used = shelf_used + 1
             WHERE cafe_id = :cafe_id AND starts_at >= :first AND starts_at < :hold_end
               AND shelf_used + 1 + :stuck <= :cells
        """),
        {"cafe_id": slot_cafe.id, "first": first, "hold_end": hold_end, "cells": slot_cafe.shelf_cells,
         "stuck": count_to_remove(db, slot_cafe.id)},       # ячейки «Убрать» заняты, пока кассир не снимет пакет
    ).rowcount
    if got < need:                                         # хотя бы в одном интервале ячеек нет
        raise Taken("slot_full", "На это время нет свободной ячейки")


def reserve_quotas(db: Session, cafe_id: str, items: list[CartItem], today) -> None:
    """Порции под предзаказ: резерв до оплаты. sold и reserved за другой день считаются нулём."""
    for dish_id, qty in portions(items).items():
        reserved = db.execute(
            text("""
                UPDATE cafe_menu
                   SET reserved = CASE WHEN quota_date = :today THEN reserved ELSE 0 END + :qty,
                       sold = CASE WHEN quota_date = :today THEN sold ELSE 0 END,
                       available = CASE WHEN quota_date = :today THEN available ELSE true END,
                       quota_date = :today
                 WHERE cafe_id = :cafe_id AND dish_id = :dish_id AND in_menu
                   AND (available OR quota_date IS DISTINCT FROM :today)
                   AND (daily_quota IS NULL
                        OR CASE WHEN quota_date = :today THEN sold + reserved ELSE 0 END + :qty <= daily_quota)
                RETURNING dish_id
            """),
            {"cafe_id": cafe_id, "dish_id": dish_id, "qty": qty, "today": today},
        ).scalar()
        if reserved is None:
            name = db.execute(text("SELECT name FROM dishes WHERE id = :id"), {"id": dish_id}).scalar_one()
            raise Taken("quota_exhausted", f"{name}: закончилось сегодня")


def portions(items: list[CartItem]) -> Counter:
    """Порции по блюдам: строки одного блюда с разным требованием «халяль» берут из одной квоты."""
    total: Counter = Counter()
    for item in items:
        total[item.dish_id] += item.qty
    return total


def next_order_number(db: Session, today) -> int:
    """Общий номер на день для двух кафе."""
    return db.execute(
        text("""
            INSERT INTO order_counters (order_date, last_number) VALUES (:today, 1)
            ON CONFLICT (order_date) DO UPDATE SET last_number = order_counters.last_number + 1
            RETURNING last_number
        """),
        {"today": today},
    ).scalar_one()


def insert_items(db: Session, order_id: int, cafe_id: str, items: list[CartItem]) -> list[int]:
    """Название, цена, вид, минуты и ожидание — копией из cafe_menu; «халяль» — требование строки корзины."""
    return [db.execute(
        text("""
            INSERT INTO order_items (order_id, dish_id, name_snapshot, price_snapshot, qty, item_kind,
                                     work_min, lead_min, ready_hold_min, halal_required)
            SELECT :order_id, m.dish_id, d.name, m.price_rub, :qty, m.item_kind,
                   m.work_min, m.lead_min, m.ready_hold_min, :halal
              FROM cafe_menu m JOIN dishes d ON d.id = m.dish_id
             WHERE m.cafe_id = :cafe_id AND m.dish_id = :dish_id
            RETURNING id
        """),
        {"order_id": order_id, "cafe_id": cafe_id, "dish_id": item.dish_id, "qty": item.qty, "halal": item.halal},
    ).scalar_one() for item in items]


def insert_segments(db: Session, order_id: int, cafe_id: str, item_ids: list[int], items: list[CartItem],
                    plan, day) -> None:
    """Отрезки плана: порция с номером i принадлежит строке, как их развернула expand; у сборки строки нет."""
    item_of = [item_id for item_id, item in zip(item_ids, items, strict=True) for _ in range(item.qty)]
    for seg in plan:
        db.execute(
            text("""
                INSERT INTO kitchen_segments (order_id, order_item_id, cafe_id, lane, starts_at, ends_at, kind)
                VALUES (:order_id, :item_id, :cafe_id, :lane, :starts_at, :ends_at, :kind)
            """),
            {"order_id": order_id, "item_id": None if seg.dish is None else item_of[seg.dish], "cafe_id": cafe_id,
             "lane": seg.lane + 1, "starts_at": to_dt(day, seg.start), "ends_at": to_dt(day, seg.end),
             "kind": seg.kind},
        )


def reserve(db: Session, req: OrderRequest, slot_cafe, T: datetime, now: datetime):
    """Минуты повара, место у стойки, ячейка и порции. Taken — если что-то уже заняли."""
    lines = cart_lines(db, slot_cafe.id, [(item.dish_id, item.qty) for item in req.items])
    # Сначала проверяем фактическую вместимость выдачи. Если план не сложится,
    # транзакция резерва вернёт занятые места.
    bags = bags_for(lines, slot_cafe.items_per_bag)
    slot_id = take_counter_place(db, slot_cafe.id, T, bags)
    start = ceil_minute(now)                               # планировщик считает целыми минутами
    kitchen = load_kitchen(db, slot_cafe.id, window_start(start), T)   # занятые минуты с начала текущего окна
    plan = plan_order(expand(lines), to_min(T), to_min(start), kitchen,
                      assembly_by_cook=slot_cafe.assembly_by_cook, pay_min=PAY_MIN)
    if plan is None:
        raise Taken("slot_full", "Это время уже заняли")
    if not req.dine_in:                                    # «В зале» ячейку не занимает
        assembly = next(seg.start for seg in plan if seg.kind == "assembly")
        take_shelf_cell(db, slot_cafe, to_dt(T.date(), assembly), T)
    reserve_quotas(db, slot_cafe.id, req.items, T.date())
    return plan, slot_id, bags


def create_order(db: Session, code_secret: str, student: Student, req: OrderRequest, now: datetime) -> dict:
    """Оформить: всё перепроверяется в одной транзакции. Ответ несёт токен и код — один раз."""
    lock_user(db, student.id)          # SELECT … FOR UPDATE: запросы одного студента — по очереди
    check_limits(db, student.id)       # один неоплаченный резерв и до трёх активных заказов
    cafe, offers = check_cafe(db, req, student, now)
    total = total_rub(cafe.id, req.items, offers)
    if total != req.shown_total_rub:   # цена изменилась, пока студент смотрел вариант
        raise AppError("price_changed", "Цена изменилась - проверьте сумму", extra={"total_rub": total})
    slot_cafe = load_cafe(db, cafe.id, now)
    T = check_pickup(req, slot_cafe, now)
    lock_cafe(db, cafe.id)             # планы одного кафе меняются строго по очереди (раздел 4)
    try:
        with db.begin_nested():        # не встал резерв — откатываем только его и ищем новый вариант
            plan, slot_id, bags = reserve(db, req, slot_cafe, T, now)
    except Taken as taken:
        extra = {"option": new_option(db, req, student, now)} if taken.code == "slot_full" else {}
        raise AppError(taken.code, taken.message, extra=extra) from None

    day = T.date()
    first = to_dt(day, min(seg.start for seg in plan))
    order = db.execute(
        text("""
            INSERT INTO orders (order_date, number, user_id, cafe_id, pickup_slot_id, requested_pickup_at, status,
                                mode, dine_in, total_rub, reserve_until, start_cook_at, hold_until, bags)
            VALUES (:day, :number, :user_id, :cafe_id, :slot_id, :requested, 'awaiting_payment',
                    :mode, :dine_in, :total, :reserve_until, :first, :hold_until, :bags)
            RETURNING id, order_date, number, user_id, cafe_id, status, reserve_until, ticket_version
        """),
        {"day": day, "number": next_order_number(db, day), "user_id": student.id, "cafe_id": cafe.id,
         "slot_id": slot_id, "requested": req.wanted if req.mode == "scheduled" else None, "mode": req.mode,
         "dine_in": req.dine_in, "total": total, "reserve_until": min(now + RESERVE, first), "first": first,
         "hold_until": T + timedelta(minutes=SLOT + slot_cafe.hold_min), "bags": bags},
    ).one()
    item_ids = insert_items(db, order.id, cafe.id, req.items)
    insert_segments(db, order.id, cafe.id, item_ids, req.items, plan, day)
    token, short_code = issue_pickup_token(db, code_secret, order.id, now)
    write_event(db, order, None, "awaiting_payment", "student", now)   # order_events + NOTIFY
    return {
        "order_id": order.id,
        "order_date": order.order_date.isoformat(),
        "number": order.number,
        "status": order.status,
        "cafe_id": cafe.id, "floor": cafe.floor, "counter": cafe.counter,
        "cafe_name": db.execute(text("SELECT name FROM cafes WHERE id = :id"), {"id": cafe.id}).scalar(),
        "pickup_from": T.isoformat(),
        "pickup_to": (T + timedelta(minutes=SLOT)).isoformat(),
        "total_rub": total,
        "pay_by": order.reserve_until.isoformat(),
        "pickup_token": token,
        "short_code": short_code,
        "ticket_version": order.ticket_version,
    }


def new_option(db: Session, req: OrderRequest, student: Student, now: datetime) -> dict | None:
    """Новый вариант для ответа 409 slot_full: та же корзина и режим, состояние — после чужого заказа."""
    options, _ = choose_option(db, req.items, student, req.mode, req.wanted, now, req.allow_earlier, req.dine_in,
                               req.exclude_allergens, point=req.point)
    if not options:
        return None
    cafe, option = options[0]
    return option_view(cafe, option, req.items, load_offers(db, now))


def order_view(db: Session, order_id: int, user_id: int) -> dict:
    """Заказ для «Мой заказ»: без QR-токена — он есть только в ответе на оформление."""
    order = db.execute(
        text("""
            SELECT o.id, o.order_date, o.number, o.status, o.cafe_id, c.floor, c.counter_label, c.name AS cafe_name,
                   o.mode, o.dine_in,
                   o.total_rub, o.reserve_until, o.shelf_code, o.bags, o.ticket_version, o.cancel_until,
                   s.starts_at, s.ends_at
              FROM orders o
              JOIN cafes c ON c.id = o.cafe_id
              JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.id = :id AND o.user_id = :user_id
        """),
        {"id": order_id, "user_id": user_id},
    ).first()
    if order is None:                                       # чужой заказ не отличается от несуществующего
        raise AppError("not_found", "Заказ не найден")
    items = db.execute(
        text("""
            SELECT id, dish_id, name_snapshot, price_snapshot, qty, item_kind, halal_required, state
              FROM order_items WHERE order_id = :id ORDER BY id
        """),
        {"id": order_id},
    ).all()
    question = open_question(db, order_id)
    return {
        "order_id": order.id,
        "order_date": order.order_date.isoformat(),
        "number": order.number,
        "status": order.status,
        "cafe_id": order.cafe_id, "floor": order.floor, "counter": order.counter_label, "cafe_name": order.cafe_name,
        "mode": order.mode,
        "dine": "dine_in" if order.dine_in else "takeaway",
        "pickup_from": order.starts_at.isoformat(),
        "pickup_to": order.ends_at.isoformat(),
        "total_rub": order.total_rub,
        "pay_by": order.reserve_until.isoformat() if order.status == "awaiting_payment" else None,
        "shelf_code": order.shelf_code,
        "bags": order.bags,
        "ticket_version": order.ticket_version,
        # после переноса из-за опоздания кухни студент ещё 2 минуты может отменить заказ с полным возвратом
        "cancel_until": None if order.cancel_until is None else order.cancel_until.isoformat(),
        "items": [{"item_id": i.id, "dish_id": i.dish_id, "name": i.name_snapshot, "qty": i.qty,
                   "price_rub": i.price_snapshot, "kind": i.item_kind, "halal": i.halal_required, "state": i.state}
                  for i in items],
        "payments": payments_view(db, order_id),
        "receipts": receipts_view(db, order_id, items),
        "decision": None if question is None else decision_view(db, question),   # вопрос студенту, если открыт
    }


API_METHOD = {"sbp": "sbp", "bank_card": "card", "saved_card": "saved_card"}


def payments_view(db: Session, order_id: int) -> list[dict]:
    """История операций банка по заказу: все платежи и возвраты по каждому."""
    refunds: dict[int, list] = {}
    for r in db.execute(text("""SELECT r.id, r.payment_id, r.amount_rub, r.status, r.created_at FROM refunds r
                                 JOIN payments p ON p.id = r.payment_id WHERE p.order_id = :id ORDER BY r.id"""),
                        {"id": order_id}):
        refunds.setdefault(r.payment_id, []).append(
            {"refund_id": r.id, "amount_rub": r.amount_rub, "status": r.status, "created_at": r.created_at.isoformat()})
    return [{"payment_id": p.id, "method": API_METHOD[p.method], "amount_rub": p.amount_rub, "status": p.status,
             "applied": p.applied, "created_at": p.created_at.isoformat(),
             "confirmed_at": p.confirmed_at.isoformat() if p.confirmed_at else None, "refunds": refunds.get(p.id, [])}
            for p in db.execute(text("SELECT * FROM payments WHERE order_id = :id ORDER BY id"), {"id": order_id})]


def receipts_view(db: Session, order_id: int, items) -> list[dict]:
    """«Чеки»: учебный чек оплаты со всеми позициями заказа и чеки возвратов. В демо — пометка «Демо»."""
    rows = db.execute(
        text("""SELECT r.id, r.kind, r.amount_rub, r.status, r.refund_id, p.provider FROM receipts r
                 LEFT JOIN payments p ON p.id = r.payment_id WHERE r.order_id = :id ORDER BY r.id"""),
        {"id": order_id},
    ).all()
    lines = [{"name": i.name_snapshot, "qty": i.qty, "price_rub": i.price_snapshot} for i in items]
    return [{"receipt_id": r.id, "kind": r.kind, "amount_rub": r.amount_rub, "status": r.status,
             "demo": r.kind == "demo" or r.provider == "simulator",
             "items": lines if r.kind != "refund" else []}
            for r in rows]


def expire_reserves(db: Session, now: datetime) -> int:
    """Снять резервы, которые не оплатили вовремя (воркер, раз в 5 секунд). Время — из clock.now()."""
    rows = db.execute(
        text("""
            SELECT id, cafe_id FROM orders o
             WHERE status = 'awaiting_payment'
               AND reserve_until <= CAST(:now AS timestamptz)
                                    - CASE WHEN EXISTS (SELECT 1 FROM payments p
                                                         WHERE p.order_id = o.id AND p.status = 'pending')
                                           THEN CAST(:grace AS interval) ELSE interval '0' END
             ORDER BY reserve_until
             LIMIT :batch
               FOR UPDATE SKIP LOCKED
        """),
        {"now": now, "grace": PENDING_GRACE, "batch": EXPIRE_BATCH},
    ).all()
    for cafe_id in sorted({row.cafe_id for row in rows}):    # строки заказов уже наши, теперь замки кафе по порядку
        lock_cafe(db, cafe_id)
    for row in rows:
        release_reserve(db, row.id, now)
    return len(rows)


def release_reserve(db: Session, order_id: int, now: datetime, late_payment: bool = False):
    """«Не оплачен»: отрезки удалены, место у стойки, ячейка и порции вернулись; QR гаснет, если платежа в обработке нет.

    late_payment — резерв снимает сама поздняя оплата (воркер не успел): банк уже подтвердил платёж, поэтому
    QR не гасим и «Время на оплату вышло» не пишем — исход сразу решит обработчик оплаты.
    """
    order = db.execute(
        text("UPDATE orders SET status = 'expired' WHERE id = :id AND status = 'awaiting_payment' RETURNING *"),
        {"id": order_id},
    ).first()
    if order is None:                                       # статус уже сменился: переход не наш
        return None
    free_reserve(db, order, order.pickup_slot_id)
    if late_payment:
        write_event(db, order, "awaiting_payment", "expired", "system", now)
        return order
    pending = db.execute(text("SELECT EXISTS (SELECT 1 FROM payments WHERE order_id = :id AND status = 'pending')"),
                         {"id": order.id}).scalar_one()
    if not pending:                 # банк ещё может подтвердить оплату — QR не гасим, и заказ может ожить
        revoke_pickup_token(db, order.id, now)
        clear_halal_marks(db, order.id)
    write_event(db, order, "awaiting_payment", "expired", "system", now, push=EXPIRED_TEXT)
    return order


def free_reserve(db: Session, order, slot_id: int, quotas: str | None = "reserved") -> None:
    """Минуты повара, место у стойки, ячейка в плане и порции возвращаются. Замок кафе уже взят.

    quotas — откуда вернуть порции: из резерва (до оплаты), из проданных (отмена до «Начать») или никуда
    (после «Начать» порции уже приготовлены; перепланирование при опоздании кухни). Ячейка в плане
    освобождается ровно на тех интервалах, где её взяла бронь: от окна сборки до T + 5 + hold_min.
    «Готово» сдвигает срок хранения заказа, но не бронь, поэтому hold_until заказа здесь не годится.
    """
    assembly_at = db.execute(
        text("SELECT min(starts_at) FROM kitchen_segments WHERE order_id = :id AND kind = 'assembly'"),
        {"id": order.id},
    ).scalar()
    db.execute(text("DELETE FROM kitchen_segments WHERE order_id = :id"), {"id": order.id})
    slot = db.execute(
        text("""
            UPDATE pickup_slots p SET counter_used = GREATEST(counter_used - :bags, 0)
              FROM cafes c WHERE p.id = :slot AND c.id = p.cafe_id
            RETURNING p.starts_at, c.hold_min
        """),
        {"bags": order.bags, "slot": slot_id},
    ).one()
    if not order.dine_in and assembly_at is not None:
        _, hold_end, _ = shelf_range(assembly_at, slot.starts_at, slot.hold_min)
        db.execute(
            text("""
                UPDATE pickup_slots SET shelf_used = GREATEST(shelf_used - 1, 0)
                 WHERE cafe_id = :cafe_id AND starts_at >= :first AND starts_at < :hold_end
            """),
            {"cafe_id": order.cafe_id, "first": window_start(assembly_at), "hold_end": hold_end},
        )
    if quotas is not None:
        return_quotas(db, order, quotas)


def return_quotas(db: Session, order, column: str) -> None:
    """Порции заказа возвращаются в квоту: из резерва (reserved) или из проданных (sold)."""
    if column not in ("reserved", "sold"):         # имя столбца идёт в текст SQL: только из белого списка
        raise ValueError(f"unknown quota column: {column}")
    for item in db.execute(text("SELECT dish_id, sum(qty) AS qty FROM order_items WHERE order_id = :id"
                                " AND state = 'active' GROUP BY dish_id"), {"id": order.id}):
        db.execute(
            text(f"""
                UPDATE cafe_menu SET {column} = GREATEST({column} - :qty, 0)
                 WHERE cafe_id = :cafe_id AND dish_id = :dish_id AND quota_date = :day
            """),  # noqa: S608 — столбец только из белого списка выше
            {"qty": item.qty, "cafe_id": order.cafe_id, "dish_id": item.dish_id, "day": order.order_date},
        )


def clear_halal_marks(db: Session, order_id: int) -> None:
    """Заказ в конечном статусе: отметка «халяль» у строк больше не нужна (раздел 17)."""
    db.execute(text("UPDATE order_items SET halal_required = false WHERE order_id = :id"), {"id": order_id})


def revoke_pickup_token(db: Session, order_id: int, now: datetime) -> None:
    """QR гаснет, только когда заказ точно не будет выдан."""
    db.execute(
        text("UPDATE pickup_tokens SET revoked_at = :now WHERE order_id = :id AND used_at IS NULL AND revoked_at IS NULL"),
        {"id": order_id, "now": now},
    )


FINISHED = ("issued", "cancelled", "expired", "not_picked_up")


def orders_list(db: Session, user_id: int) -> list[dict]:
    """«Мои заказы»: активные сверху, затем прошлые (последние 50). Состав — для «Повторить», чеки — для «Чеки»."""
    rows = db.execute(
        text("""
            SELECT o.id, o.order_date, o.number, o.status, o.cafe_id, c.floor, c.counter_label, c.name AS cafe_name,
                   o.dine_in, o.mode,
                   o.total_rub, o.reserve_until, o.shelf_code, o.ticket_version, s.starts_at, s.ends_at,
                   EXISTS (SELECT 1 FROM order_decisions d WHERE d.order_id = o.id AND d.status = 'open') AS asking,
                   EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id AND p.status = 'pending') AS paying
              FROM orders o
              JOIN cafes c ON c.id = o.cafe_id
              JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.user_id = :user_id
             ORDER BY o.status = ANY(:finished), s.starts_at DESC, o.id DESC
             LIMIT 50
        """),
        {"user_id": user_id, "finished": list(FINISHED)},
    ).all()
    ids = [r.id for r in rows]
    items = db.execute(
        text("SELECT * FROM order_items WHERE order_id = ANY(:ids) ORDER BY id"), {"ids": ids}
    ).all() if ids else []
    by_order: dict[int, list] = {}
    for item in items:
        by_order.setdefault(item.order_id, []).append(item)
    return [{
        "order_id": r.id,
        "order_date": r.order_date.isoformat(),
        "number": r.number,
        "status": r.status,
        "active": r.status not in FINISHED,
        "cafe_id": r.cafe_id, "floor": r.floor, "counter": r.counter_label, "cafe_name": r.cafe_name,
        "dine": "dine_in" if r.dine_in else "takeaway",
        "mode": r.mode,
        "pickup_from": r.starts_at.isoformat(),
        "pickup_to": r.ends_at.isoformat(),
        "total_rub": r.total_rub,
        "pay_by": r.reserve_until.isoformat() if r.status == "awaiting_payment" else None,
        "payment_pending": r.paying,
        "decision_open": r.asking,
        "shelf_code": r.shelf_code,
        "ticket_version": r.ticket_version,
        "items": [{"dish_id": i.dish_id, "name": i.name_snapshot, "qty": i.qty, "halal": i.halal_required,
                   "state": i.state} for i in by_order.get(r.id, [])],
        "receipts": receipts_view(db, r.id, by_order.get(r.id, [])),
    } for r in rows]
