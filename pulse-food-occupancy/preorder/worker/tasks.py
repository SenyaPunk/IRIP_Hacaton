"""Цикл воркера: проход по задачам каждые 5 секунд.

Задачи добавляют шаги 4–11: окна и интервалы на день, снятие резервов, вопросы студенту, опрос платежей
и возвратов, вызовы банка из outbox, опоздания кухни, свежесть очереди у кассы и старые замеры залов. Вызовы банка идут вне транзакций с заказом.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as day_time

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from preorder import clock
from preorder.clock import real_now
from preorder.domain.days import prepare_days
from preorder.domain.decide import apply_defaults
from preorder.domain.lateness import check_lateness
from preorder.domain.occupancy import delete_old_readings, expire_stale_queues
from preorder.domain.orders import expire_reserves
from preorder.domain.payments import due_for_poll, poll_payment
from preorder.domain.refunds import due_refunds, refund_notified, send_refund
from preorder.domain.shelves import assign_shelves, invite_waiting, mark_not_picked_up, remind_waiting
from preorder.notify.push import PushChannel, send_pushes
from preorder.payments.provider import PaymentProvider, ProviderUnavailable

TICK_SECONDS = 5                            # вопросы с наступившим сроком — раз в 5 секунд (шаг 8 плана)
REFUNDS_PER_TICK = 50
CLEANUP_EVERY = timedelta(hours=1)          # старые замеры залов удаляются не чаще раза в час
DAY_START = day_time(6, 0)                  # каждый день в 06:00 — сброс квот и окна на сегодня и завтра

log = logging.getLogger("worker")


@dataclass
class WorkerState:
    prepared_day: date | None = None        # день, для которого уже сделаны сброс и окна
    provider: PaymentProvider | None = None # банк: симулятор в MVP
    push: PushChannel | None = None         # уведомления: Web Push в MVP, канал «Пульса» — в пилоте
    readings_cleaned_at: datetime | None = None


def prepare_days_if_needed(engine: Engine, state: WorkerState) -> None:
    """При старте — сразу, дальше — каждый день в 06:00: дневной сброс и окна на сегодня и завтра."""
    now = clock.now()
    if state.prepared_day == now.date() or (state.prepared_day is not None and now.time() < DAY_START):
        return
    with Session(engine) as db:
        prepare_days(db, now.date())
        db.commit()
    state.prepared_day = now.date()
    log.info("День подготовлен: окна кухни и интервалы выдачи на %s и следующий день", now.date())


def expire_unpaid(engine: Engine, state: WorkerState) -> None:
    """«Снятие резервов»: заказ без оплаты после срока — «Не оплачен», резерв возвращается (шаг 6)."""
    with Session(engine) as db:
        expired = expire_reserves(db, clock.now())
        db.commit()
    if expired:
        log.info("Сняты неоплаченные резервы: %s", expired)


def poll_payments(engine: Engine, state: WorkerState) -> None:
    """Платежи без уведомления дольше 20 секунд: спросить банк и обработать тем же кодом, что вебхук (шаг 7)."""
    now = clock.now()
    with Session(engine) as db:
        due = due_for_poll(db, now)
    for row in due:
        with Session(engine) as db:
            poll_payment(db, state.provider, row, now)
            db.commit()


def send_refunds(engine: Engine, state: WorkerState) -> None:
    """Задачи create_refund из outbox: вызвать банк с ключом идемпотентности, при сбое — повтор с паузой."""
    now = clock.now()
    for _ in range(REFUNDS_PER_TICK):
        with Session(engine) as db:
            more = send_refund(db, state.provider, now)
            db.commit()
        if not more:
            return


def poll_refunds(engine: Engine, state: WorkerState) -> None:
    """Возвраты без уведомления дольше 20 секунд: спросить банк."""
    now = clock.now()
    with Session(engine) as db:
        due = due_refunds(db, now)
    for row in due:
        try:
            bank = state.provider.get_refund(row.provider_refund_id)
        except ProviderUnavailable:
            continue
        with Session(engine) as db:
            refund_notified(db, bank.id, bank.status, now)
            db.commit()


def default_decisions(engine: Engine, state: WorkerState) -> None:
    """Вопросы студенту с наступившим сроком: решение по умолчанию (шаги 7–8)."""
    applied = apply_defaults(engine, clock.now())
    if applied:
        log.info("Решение по умолчанию применено: %s", applied)


def kitchen_late(engine: Engine, state: WorkerState) -> None:
    """Опоздание кухни: 3 минуты без «Начать» или 2 минуты после сборки без «Готово» — новые минуты (шаг 9)."""
    replanned = check_lateness(engine, clock.now())
    if replanned:
        log.info("Перепланированы опоздавшие заказы: %s", replanned)


def shelves_at_assembly(engine: Engine, state: WorkerState) -> None:
    """Ячейка в начале сборки — заказам «С собой» в «Готовится» (шаг 9)."""
    assign_shelves(engine, clock.now())


def pickup_deadlines(engine: Engine, state: WorkerState) -> None:
    """«Не забран» по концу хранения, одно напоминание и раннее приглашение, если у стойки освободилось место."""
    now = clock.now()
    mark_not_picked_up(engine, now)
    remind_waiting(engine, now)
    invite_waiting(engine, now)


def send_push_notifications(engine: Engine, state: WorkerState) -> None:
    """Push из outbox на экран блокировки: срок доставки — заново при каждой попытке (шаг 10)."""
    if state.push is not None:
        send_pushes(engine, state.push, clock.now(), clock.speed())


def queue_freshness(engine: Engine, state: WorkerState) -> None:
    """Очередь у кассы не приходила 45 настоящих секунд — отметка длинной очереди снята, лимит обычный (шаг 11)."""
    with Session(engine) as db:
        cleared = expire_stale_queues(db, real_now(), clock.now())
        db.commit()
    if cleared:
        log.info("Очередь у кассы давно не видна, лимит дорожки снова обычный: %s", cleared)


def old_readings(engine: Engine, state: WorkerState) -> None:
    """Замеры залов хранятся 7 дней (раздел 12): раз в час удаляются более старые."""
    now_real = real_now()
    if state.readings_cleaned_at is not None and now_real - state.readings_cleaned_at < CLEANUP_EVERY:
        return
    with Session(engine) as db:
        deleted = delete_old_readings(db, now_real)
        db.commit()
    state.readings_cleaned_at = now_real
    if deleted:
        log.info("Удалены замеры залов старше 7 дней: %s", deleted)


TASKS = [prepare_days_if_needed, expire_unpaid, poll_payments, send_refunds, poll_refunds, default_decisions,
         kitchen_late, shelves_at_assembly, pickup_deadlines, send_push_notifications, queue_freshness, old_readings]


def tick(engine: Engine, state: WorkerState) -> None:
    """Один проход по задачам воркера. Ошибка одной задачи не останавливает остальные."""
    for task in TASKS:
        try:
            task(engine, state)
        except Exception:
            log.exception("Задача %s упала, повтор на следующем проходе", task.__name__)
