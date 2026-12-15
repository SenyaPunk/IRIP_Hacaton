"""Оплата (шаг 7): попытка до вызова банка, подтверждение по ответу провайдера, поздняя оплата.

Порядок замков: строка заказа → строка платежа → замок кафе → строка токена. Платёж блокируется только
после строки своего заказа, поэтому оплата, возвраты, вопросы студенту и снятие резерва не ждут друг друга
по кругу. Обработчики успеха и отказа перечитывают платёж под блокировкой: вебхук и опрос могут прийти
одновременно, и исход у платежа один.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.cafes import ceil_minute, floor_label
from preorder.domain.decisions import open_decision
from preorder.domain.events import add_push, write_event
from preorder.domain.locks import lock_cafe, lock_order, lock_payment
from preorder.domain.orders import (
    Taken,
    clear_halal_marks,
    insert_segments,
    release_reserve,
    reserve_quotas,
    return_quotas,
    revoke_pickup_token,
    take_counter_place,
    take_shelf_cell,
)
from preorder.domain.planner import SLOT, plan_order
from preorder.domain.refunds import create_admin_task_once, money_back_text, reconcile_refunds, refund_notified
from preorder.domain.routing import CartItem
from preorder.domain.slots import CartLine, bags_for, expand, find_slot, load_cafe, load_kitchen, to_dt, to_min, window_start
from preorder.errors import AppError
from preorder.payments.provider import PaymentProvider, ProviderPayment, ProviderUnavailable

METHODS = {"sbp": "sbp", "card": "bank_card", "saved_card": "saved_card"}   # способ в API → в базе и у банка
DECISION_TIME = timedelta(minutes=10)    # срок ответа считается как срок оплаты, только 10 минут вместо 5
POLL_AFTER = timedelta(seconds=20)       # без уведомления дольше 20 секунд — спрашиваем банк сами
FINAL_CHECK = timedelta(hours=1)         # СБП-платёж живёт час: потом последний запрос и попытка закрыта
PROVIDER_TRIES = 3                       # провайдер не ответил — повтор с тем же ключом
PAYMENT_QUESTIONS = ("late_payment", "keep_both_orders")

log = logging.getLogger("payments")


@dataclass(frozen=True)
class Attempt:
    """Попытка оплаты, сохранённая до вызова банка."""

    payment_id: int
    order_id: int
    idem_key: str
    amount_rub: int
    method: str
    saved_method_id: str | None
    pay_by: datetime


def order_id_of(db: Session, payment_id: int) -> int:
    return db.execute(text("SELECT order_id FROM payments WHERE id = :id"), {"id": payment_id}).scalar_one()


# --- «Оплатить» -----------------------------------------------------------------------------------------------


def begin_attempt(db: Session, user_id: int, order_id: int, method: str, saved_method_id: int | None,
                  now: datetime) -> Attempt:
    """Первая транзакция «Оплатить»: заказ под блокировкой, попытка в payments. Вызывающий фиксирует её до банка.

    Повторное «Оплатить» тем же способом возвращает ту же попытку, смена способа создаёт новую; номер попытки
    в ключе растёт только после отказа банка.
    """
    order = lock_order(db, order_id)
    if order is None or order.user_id != user_id:
        raise AppError("not_found", "Заказ не найден")
    check_payable(order, now)
    provider_method = None
    if method == "saved_card":
        provider_method = db.execute(
            text("SELECT provider_method_id FROM saved_payment_methods "
                 "WHERE id = :id AND user_id = :user_id AND revoked_at IS NULL"),
            {"id": saved_method_id, "user_id": user_id},
        ).scalar()
        if provider_method is None:
            raise AppError("validation_error", "Сохранённая карта не найдена")
    db_method = METHODS[method]
    last = db.execute(
        text("""
            SELECT id, idempotency_key, status, provider_payment_id,
                   count(*) OVER () AS attempts
              FROM payments WHERE order_id = :order_id AND method = :method
             ORDER BY id DESC LIMIT 1
        """),
        {"order_id": order_id, "method": db_method},
    ).first()
    if last is not None and last.status != "canceled":        # тот же способ: тот же платёж
        return Attempt(last.id, order_id, last.idempotency_key, order.total_rub, db_method, provider_method,
                       order.reserve_until)
    key = f"pay-{order_id}-{db_method}-{1 if last is None else last.attempts + 1}"
    payment_id = db.execute(
        text("""
            INSERT INTO payments (order_id, provider, idempotency_key, amount_rub, method, created_at)
            VALUES (:order_id, 'simulator', :key, :amount, :method, :now)
            RETURNING id
        """),
        {"order_id": order_id, "key": key, "amount": order.total_rub, "method": db_method, "now": now},
    ).scalar_one()
    return Attempt(payment_id, order_id, key, order.total_rub, db_method, provider_method, order.reserve_until)


def check_payable(order, now: datetime) -> None:
    if order.status == "awaiting_payment" and now < order.reserve_until:
        return
    if order.status in ("awaiting_payment", "expired"):
        raise AppError("pay_deadline_passed", "Время на оплату вышло. Оформите заказ заново")
    if order.status == "cancelled":
        raise AppError("invalid_transition", "Заказ отменён")
    raise AppError("invalid_transition", "Заказ уже оплачен")


def create_at_provider(provider: PaymentProvider, attempt: Attempt) -> ProviderPayment:
    """Платёж у банка с ключом попытки и номером заказа в metadata. Вне транзакции: она не ждёт сети."""
    for _ in range(PROVIDER_TRIES):
        try:
            return provider.create_payment(attempt.order_id, attempt.amount_rub, attempt.method, attempt.idem_key,
                                           attempt.saved_method_id)
        except ProviderUnavailable:
            log.warning("Провайдер не ответил на платёж %s, повтор с тем же ключом", attempt.payment_id)
    raise AppError("provider_unavailable", "Оплата временно недоступна, попробуйте ещё раз")


def record_provider_id(db: Session, payment_id: int, provider_payment_id: str) -> None:
    """ID платежа у банка — в ту же строку попытки. Уведомление могло записать его раньше."""
    db.execute(
        text("UPDATE payments SET provider_payment_id = :pid WHERE id = :id AND provider_payment_id IS NULL"),
        {"pid": provider_payment_id, "id": payment_id},
    )


# --- ответ банка: вебхук, опрос, симулятор ----------------------------------------------------------------------


def bank_event(db: Session, provider: PaymentProvider, kind: str, provider_id: str, now: datetime) -> None:
    """Уведомление банка о платеже или возврате: статус перечитывается у провайдера до начала транзакции."""
    if kind == "payment":
        payment_notified(db, provider.get_payment(provider_id), now)
    else:
        bank = provider.get_refund(provider_id)
        refund_notified(db, bank.id, bank.status, now)


def payment_notified(db: Session, bank: ProviderPayment, now: datetime) -> None:
    """Статус платежа, уже перечитанный у банка. Тело уведомления сюда не доходит: ему не верим."""
    payment = find_attempt(db, bank)
    if payment is None:
        log.warning("Банк сообщил о платеже %s, но такой попытки нет", bank.id)
        return
    if (payment.order_id, payment.amount_rub, "RUB") != (bank.order_id, bank.amount_rub, bank.currency):
        log.error("Платёж %s у банка не сходится с попыткой %s: заказ, сумма или валюта", bank.id, payment.id)
        return
    if bank.status == "succeeded":
        on_payment_succeeded(db, payment.id, bank.captured_at or now, now)
    elif bank.status == "canceled":
        on_payment_failed(db, payment.id, now)


def find_attempt(db: Session, bank: ProviderPayment):
    """Попытка по ID у банка, а если сервер упал до записи ответа — по номеру заказа и ключу из metadata."""
    payment = db.execute(text("SELECT id, order_id, amount_rub FROM payments WHERE provider_payment_id = :pid"),
                         {"pid": bank.id}).first()
    if payment is not None or bank.idem_key is None:
        return payment
    payment = db.execute(
        text("SELECT id, order_id, amount_rub FROM payments WHERE order_id = :order_id AND idempotency_key = :key"),
        {"order_id": bank.order_id, "key": bank.idem_key},
    ).first()
    if payment is not None:
        record_provider_id(db, payment.id, bank.id)
    return payment


def on_payment_succeeded(db: Session, payment_id: int, confirmed_at: datetime, now: datetime) -> None:
    order = lock_order(db, order_id_of(db, payment_id))     # SELECT … FROM orders … FOR UPDATE
    payment = lock_payment(db, payment_id)                   # перечитываем платёж под блокировкой:
    if payment.status == "succeeded":                         # вебхук и опрос могли прийти одновременно,
        return                                                # второй выходит здесь, ничего не меняя
    db.execute(text("UPDATE payments SET status = 'succeeded', confirmed_at = :at WHERE id = :id"),
               {"at": confirmed_at, "id": payment_id})
    if payment.closed_at is not None:                         # попытку уже закрыли через час без успеха:
        return refund_extra_payment(db, order, payment_id, now, "closed_attempt")   # заказ не оживает
    if order.status == "cancelled":
        return refund_extra_payment(db, order, payment_id, now, "cancelled_order")
    if has_applied_payment(db, order.id, exclude=payment_id) or has_open_payment_question(db, order.id):
        return refund_extra_payment(db, order, payment_id, now, "extra_payment")   # и задача администратору
    if order.status == "awaiting_payment" and confirmed_at < order.reserve_until and now < order.start_cook_at:
        return accept(db, order, payment_id, now)             # время подтверждения у банка, а не приход уведомления
    handle_late_payment(db, order, payment_id, now)           # минуты подбираются заново от текущего момента


def on_payment_failed(db: Session, payment_id: int, now: datetime, final: bool = False) -> None:
    """«Отказ» банка или час без оплаты (final): заказ на кухню не попадает, QR — по правилу may_still_be_issued."""
    order = lock_order(db, order_id_of(db, payment_id))     # та же блокировка, что у успешной оплаты
    payment = lock_payment(db, payment_id)
    if payment.status != "pending":
        return                                            # успех уже засчитан или отказ уже записан — не трогаем
    db.execute(
        text("UPDATE payments SET status = 'canceled', closed_at = CASE WHEN :final THEN :now END WHERE id = :id"),
        {"final": final, "now": now, "id": payment_id},
    )
    if order.status == "expired" and not may_still_be_issued(db, order.id):
        revoke_pickup_token(db, order.id, now)            # заказ точно не будет выдан
        clear_halal_marks(db, order.id)                   # «Не оплачен» стал окончательным (раздел 17)


def may_still_be_issued(db: Session, order_id: int) -> bool:
    """Пока есть платёж в обработке, успешный платёж или открытый вопрос, QR гасить нельзя."""
    return db.execute(
        text("""
            SELECT EXISTS (SELECT 1 FROM payments WHERE order_id = :id AND status IN ('pending', 'succeeded'))
                OR EXISTS (SELECT 1 FROM order_decisions WHERE order_id = :id AND status = 'open')
        """),
        {"id": order_id},
    ).scalar_one()


def has_applied_payment(db: Session, order_id: int, exclude: int) -> bool:
    return db.execute(text("SELECT EXISTS (SELECT 1 FROM payments WHERE order_id = :o AND applied AND id <> :p)"),
                      {"o": order_id, "p": exclude}).scalar_one()


def has_open_payment_question(db: Session, order_id: int) -> bool:
    return db.execute(
        text("SELECT EXISTS (SELECT 1 FROM order_decisions WHERE order_id = :o AND status = 'open' "
             "AND kind = ANY(:kinds))"),
        {"o": order_id, "kinds": list(PAYMENT_QUESTIONS)},
    ).scalar_one()


# --- заказ принят ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Held:
    """Минуты повара, место у стойки и ячейка, закреплённые за заказом после поздней оплаты."""

    slot_id: int
    pickup_from: datetime
    start_cook_at: datetime
    hold_until: datetime


def accept(db: Session, order, payment_id: int, now: datetime, held: Held | None = None) -> None:
    """Платёж засчитан: «Принят», порции из резерва в проданные, учебный чек, push. held — новые минуты и интервал."""
    from_status = order.status
    if held is None:
        changes = {"slot_id": order.pickup_slot_id, "start_cook_at": order.start_cook_at, "hold_until": order.hold_until}
    else:
        changes = {"slot_id": held.slot_id, "start_cook_at": held.start_cook_at, "hold_until": held.hold_until}
    accepted = db.execute(
        text("""
            UPDATE orders SET status = 'paid', paid_at = :now, pickup_slot_id = :slot_id,
                              start_cook_at = :start_cook_at, hold_until = :hold_until
             WHERE id = :id AND status = :from_status
            RETURNING *
        """),
        {"id": order.id, "from_status": from_status, "now": now, **changes},
    ).first()
    if accepted is None:
        raise AppError("invalid_transition", "Статус заказа уже изменился")
    db.execute(text("UPDATE payments SET applied = true WHERE id = :id"), {"id": payment_id})
    sell_reserved_portions(db, accepted)
    db.execute(
        text("""
            INSERT INTO receipts (order_id, payment_id, kind, amount_rub, status)
            SELECT :order_id, id, 'demo', amount_rub, 'succeeded' FROM payments WHERE id = :payment_id
        """),
        {"order_id": order.id, "payment_id": payment_id},
    )
    write_event(db, accepted, from_status, "paid", "system", now, push=accepted_text(db, accepted))


def sell_reserved_portions(db: Session, order) -> None:
    """Оплата: порции из резерва становятся проданными."""
    for item in db.execute(text("SELECT dish_id, sum(qty) AS qty FROM order_items WHERE order_id = :id"
                                " AND state = 'active' GROUP BY dish_id"), {"id": order.id}):
        db.execute(
            text("""
                UPDATE cafe_menu SET reserved = GREATEST(reserved - :qty, 0), sold = sold + :qty
                 WHERE cafe_id = :cafe_id AND dish_id = :dish_id AND quota_date = :day
            """),
            {"qty": item.qty, "cafe_id": order.cafe_id, "dish_id": item.dish_id, "day": order.order_date},
        )


def accepted_text(db: Session, order) -> str:
    """«Заказ № 184 принят. Будет готов к 12:30, этаж −1» (раздел 11)."""
    T, floor = db.execute(
        text("SELECT s.starts_at, c.floor FROM pickup_slots s JOIN cafes c ON c.id = s.cafe_id WHERE s.id = :id"),
        {"id": order.pickup_slot_id},
    ).one()
    return f"Заказ № {order.number} принят. Будет готов к {T.astimezone(MSK):%H:%M}, этаж {floor_label(floor)}"


# --- поздняя оплата ------------------------------------------------------------------------------------------------


def handle_late_payment(db: Session, order, payment_id: int, now: datetime) -> None:
    lock_cafe(db, order.cafe_id)            # после строки заказа — замок кафе, как везде (шаг 6)
    if order.status == "awaiting_payment":  # воркер мог ещё не снять резерв: снимаем здесь же
        order = release_reserve(db, order.id, now, late_payment=True)
    items = active_items(db, order.id)
    try:
        with db.begin_nested():             # порции держим сразу, а не после ответа студента
            reserve_quotas(db, order.cafe_id, [CartItem(i.dish_id, i.qty, i.halal_required) for i in items],
                           order.order_date)
    except Taken:
        return refund_late_payment(db, order, payment_id, now, "sold_out")
    newer = has_newer_order(db, order)      # после «Время на оплату вышло» студент уже оформил новый заказ
    cafe = load_cafe(db, order.cafe_id, now)
    lines = [CartLine(i.dish_id, i.qty, i.work_min, i.lead_min, i.ready_hold_min) for i in items]
    if not newer:
        held = replan_same_slot(db, order, cafe, items, lines, now)     # деньги уже пришли: без 2 минут на оплату
        if held is not None:
            return accept(db, order, payment_id, now, held)
    option = find_slot(db, lines, cafe, "asap", None, now, dine_in=order.dine_in)   # 2 минуты — запас на ответ
    if option is None:
        return_quotas(db, order, "reserved")
        return refund_late_payment(db, order, payment_id, now, "no_time")
    held = hold_plan(db, order, cafe, items, lines, option.pickup_from, option.plan)
    waiting = db.execute(
        text("UPDATE orders SET status = 'awaiting_decision' WHERE id = :id AND status = 'expired' RETURNING *"),
        {"id": order.id},
    ).one()
    deadline = min(now + DECISION_TIME, held.start_cook_at)   # ответить нужно до первой минуты нового плана
    question = open_decision(db, waiting, "keep_both_orders" if newer else "late_payment", payment_id, held.slot_id,
                             deadline, now)
    write_event(db, waiting, "expired", "awaiting_decision", "system", now, push=question)


def active_items(db: Session, order_id: int) -> list:
    return db.execute(
        text("SELECT id, dish_id, qty, work_min, lead_min, ready_hold_min, halal_required FROM order_items "
             "WHERE order_id = :id AND state = 'active' ORDER BY id"),
        {"id": order_id},
    ).all()


def has_newer_order(db: Session, order) -> bool:
    return db.execute(
        text("SELECT EXISTS (SELECT 1 FROM orders WHERE user_id = :user_id AND id > :id "
             "AND status NOT IN ('expired', 'cancelled'))"),
        {"user_id": order.user_id, "id": order.id},
    ).scalar_one()


def replan_same_slot(db: Session, order, cafe, items, lines, now: datetime) -> Held | None:
    """Тот же интервал в том же кафе, минуты от текущего момента без 2 минут на оплату. None — кухня не успевает."""
    T = db.execute(text("SELECT starts_at FROM pickup_slots WHERE id = :id"),
                   {"id": order.pickup_slot_id}).scalar_one().astimezone(MSK)
    start = ceil_minute(now)
    kitchen = load_kitchen(db, cafe.id, window_start(start), T)
    plan = plan_order(expand(lines), to_min(T), to_min(start), kitchen, assembly_by_cook=cafe.assembly_by_cook,
                      pay_min=0)
    if plan is None:
        return None
    try:
        with db.begin_nested():             # место у стойки или ячейку могли занять, пока резерва не было
            return hold_plan(db, order, cafe, items, lines, T, plan)
    except Taken:
        return None


def hold_plan(db: Session, order, cafe, items, lines, T: datetime, plan) -> Held:
    """Закрепить минуты, место у стойки и ячейку за заказом. Taken — если места уже нет."""
    day = T.date()
    slot_id = take_counter_place(db, cafe.id, T, bags_for(lines, cafe.items_per_bag))
    if not order.dine_in:
        assembly = next(seg.start for seg in plan if seg.kind == "assembly")
        take_shelf_cell(db, cafe, to_dt(day, assembly), T)
    insert_segments(db, order.id, cafe.id, [i.id for i in items], [CartItem(i.dish_id, i.qty) for i in items],
                    plan, day)
    return Held(slot_id=slot_id, pickup_from=T, start_cook_at=to_dt(day, min(seg.start for seg in plan)),
                hold_until=T + timedelta(minutes=SLOT + cafe.hold_min))


def refund_late_payment(db: Session, order, payment_id: int, now: datetime, reason: str) -> None:
    """Позиция закончилась или времени сегодня нет: заказ остаётся «Не оплачен», деньги возвращаются полностью."""
    clear_halal_marks(db, order.id)
    revoke_pickup_token(db, order.id, now)
    amount = reconcile_refunds(db, payment_id, now, reason)
    add_push(db, order, money_back_text(order, amount, reason), now)


def refund_extra_payment(db: Session, order, payment_id: int, now: datetime, reason: str) -> None:
    """Платёж, который заказу не нужен: один возврат; за лишний второй платёж — ещё и задача администратору кафе."""
    amount = reconcile_refunds(db, payment_id, now, reason)
    if reason == "extra_payment" and amount:
        create_admin_task_once(db, "extra_payment", order.id, amount,
                               f"Второй платёж по заказу № {order.number}: возврат {amount} ₽ оформлен сам", now)
    if amount:
        add_push(db, order, money_back_text(order, amount, reason), now)


# --- опрос воркера ---------------------------------------------------------------------------------------------------


def due_for_poll(db: Session, now: datetime, limit: int = 50) -> list:
    """Платежи в обработке, по которым больше 20 секунд нет уведомления."""
    return db.execute(
        text("""
            SELECT id, order_id, amount_rub, method, idempotency_key, provider_payment_id, created_at FROM payments
             WHERE status = 'pending' AND created_at <= :since ORDER BY created_at LIMIT :limit
        """),
        {"since": now - POLL_AFTER, "limit": limit},
    ).all()


def poll_payment(db: Session, provider: PaymentProvider, row, now: datetime) -> None:
    """Спросить банк о платеже и обработать ответ тем же кодом, что вебхук. Через час — последний запрос."""
    try:
        if row.provider_payment_id is None:         # сервер упал до записи ответа: тот же ключ — тот же платёж
            bank = provider.create_payment(row.order_id, row.amount_rub, row.method, row.idempotency_key)
        else:
            bank = provider.get_payment(row.provider_payment_id)
    except ProviderUnavailable:
        log.warning("Провайдер не ответил на опрос платежа %s", row.id)
        return
    if bank.status == "pending" and now >= row.created_at + FINAL_CHECK:
        record_provider_id(db, row.id, bank.id)
        on_payment_failed(db, row.id, now, final=True)   # банк так и не подтвердил: попытка закрыта
        return
    payment_notified(db, bank, now)


def held_from_decision(db: Session, order, decision) -> Held:
    """Удержанный план поздней оплаты: интервал из вопроса, минуты — отрезки заказа."""
    slot = db.execute(text("SELECT starts_at FROM pickup_slots WHERE id = :id"),
                      {"id": decision.proposed_pickup_slot_id}).scalar_one().astimezone(MSK)
    first = db.execute(text("SELECT min(starts_at) FROM kitchen_segments WHERE order_id = :id"),
                       {"id": order.id}).scalar_one()
    hold_min = db.execute(text("SELECT hold_min FROM cafes WHERE id = :id"), {"id": order.cafe_id}).scalar_one()
    return Held(slot_id=decision.proposed_pickup_slot_id, pickup_from=slot, start_cook_at=first,
                hold_until=slot + timedelta(minutes=SLOT + hold_min))
