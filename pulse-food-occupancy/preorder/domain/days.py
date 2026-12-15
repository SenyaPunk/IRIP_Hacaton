"""Рабочий день кафе (шаг 4): дневной сброс квот и стоп-листа, окна кухни по 5 минут и интервалы выдачи.

Воркер готовит день при старте — сегодня и завтра — и каждый день в 06:00. Повторный запуск ничего
не дублирует: вставки заканчиваются ON CONFLICT (cafe_id, starts_at) DO NOTHING.
"""

import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK

WINDOW = timedelta(minutes=5)

INSERT_WINDOW = text("""
    INSERT INTO kitchen_windows (cafe_id, starts_at, ends_at, lanes, lane_cap_min)
    VALUES (:cafe_id, :starts_at, :ends_at, :lanes, :lane_cap_min)
    ON CONFLICT (cafe_id, starts_at) DO NOTHING
""")
INSERT_SLOT = text("""
    INSERT INTO pickup_slots (cafe_id, starts_at, ends_at, counter_cap)
    VALUES (:cafe_id, :starts_at, :ends_at, :counter_cap)
    ON CONFLICT (cafe_id, starts_at) DO NOTHING
""")


@dataclass(frozen=True)
class DayCafe:
    id: str
    preorder_share: Decimal
    counter_cap: int
    queue_busy: bool


def lane_cap(share: Decimal | float, busy: bool) -> int:
    """Минут предзаказа на дорожку в 5-минутном окне."""
    cap = math.floor(5 * share)                       # 0,8 → 4, 0,6 → 3: всегда вниз
    return max(cap - 1, 1) if busy else cap           # длинная очередь — на 1 минуту меньше


def cafes_for_days(db: Session) -> list[DayCafe]:
    rows = db.execute(text("SELECT id, preorder_share, counter_cap, queue_busy FROM cafes ORDER BY id")).all()
    return [DayCafe(r.id, r.preorder_share, r.counter_cap, r.queue_busy) for r in rows]


def daily_reset(db: Session, day: date) -> None:                # в 06:00 и при старте воркера, до build_day
    db.execute(text("""UPDATE cafe_menu SET sold = 0, reserved = 0, quota_date = :day, available = true
                        WHERE quota_date IS DISTINCT FROM :day"""), {"day": day})
    # только строки, которые сегодня ещё не сбрасывались: перезапуск воркера днём ничего не меняет;
    # снятое насовсем (in_menu = false) сброс не трогает, отметку очереди снимает проверка свежести (шаг 11)


def cafe_hours(db: Session, cafe_id: str, weekday: int):
    return db.execute(
        text("SELECT opens_at, closes_at FROM cafe_hours WHERE cafe_id = :cafe_id AND weekday = :weekday"),
        {"cafe_id": cafe_id, "weekday": weekday},
    ).first()


def five_minute_steps(day: date, opens_at: time, closes_at: time) -> Iterator[datetime]:
    start, end = datetime.combine(day, opens_at, tzinfo=MSK), datetime.combine(day, closes_at, tzinfo=MSK)
    while start < end:
        yield start
        start += WINDOW


def cooks_on_shift(db: Session, cafe_id: str, start: datetime) -> int:
    """Поваров, чья смена покрывает всё окно [start, start + 5 минут): столько дорожек в окне."""
    local = start.astimezone(MSK)
    return db.execute(
        text("""
            SELECT coalesce(sum(cooks), 0) FROM cafe_shifts
             WHERE cafe_id = :cafe_id AND starts_at <= :starts AND ends_at >= :ends
        """),
        {"cafe_id": cafe_id, "starts": local.time(), "ends": (local + WINDOW).time()},
    ).scalar_one()


def build_day(db: Session, cafe: DayCafe, day: date) -> None:
    hours = cafe_hours(db, cafe.id, day.isoweekday())    # нет строки — кафе в этот день закрыто
    if hours is None:
        return
    cap = lane_cap(cafe.preorder_share, busy=False)      # 0,8 → 4, 0,6 → 3: всегда вниз
    for start in five_minute_steps(day, hours.opens_at, hours.closes_at):
        end = start + WINDOW
        db.execute(INSERT_WINDOW, dict(
            cafe_id=cafe.id, starts_at=start, ends_at=end,
            lanes=cooks_on_shift(db, cafe.id, start),        # из cafe_shifts
            lane_cap_min=cap))
        db.execute(INSERT_SLOT, dict(
            cafe_id=cafe.id, starts_at=start, ends_at=end,
            counter_cap=cafe.counter_cap))
# блюда длиннее двух окон при текущем лимите отсекает preorder_dishes (шаг 11): стоп-лист для этого не нужен.
# интервалы строятся до закрытия, а выбрать можно только до последнего: закрытие − 5 − hold_min (17:40 при 18:00),
# иначе пакету не хватит строк полки на срок хранения (find_slot, шаг 5).


def prepare_days(db: Session, today: date) -> None:
    """Дневной сброс и окна с интервалами на сегодня и завтра. Повтор ничего не меняет."""
    daily_reset(db, today)
    for cafe in cafes_for_days(db):
        build_day(db, cafe, today)
        build_day(db, cafe, today + timedelta(days=1))


def recalc_future_windows(db: Session, cafe_id: str, cap: int, now: datetime) -> None:
    """Лимит изменился: пересчитать только окна, которые ещё не начались (шаг 4).

    Закреплённые минуты не трогаем: если занято больше нового лимита, экран кухни покажет «Сверх лимита».
    """
    db.execute(
        text("UPDATE kitchen_windows SET lane_cap_min = :cap WHERE cafe_id = :cafe_id AND starts_at > :now"),
        {"cap": cap, "cafe_id": cafe_id, "now": now},
    )
