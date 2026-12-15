"""Кафе для экрана «Питание»: открыто ли, принимает ли заказы, последняя и ближайшая выдача (шаг 4),
свободные места в зале по последнему замеру (шаг 11)."""

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import real_now
from preorder.domain.days import WINDOW
from preorder.domain.occupancy import hall_view, latest_readings

PICKUP_LEAD = timedelta(minutes=5)   # раньше чем через 5 минут заказ не забрать: оплата и сборка


def floor_label(floor: int) -> str:
    """Этаж как в тексте документа: 1, −1 (с типографским минусом)."""
    return str(floor).replace("-", "−")


def ceil_minute(moment: datetime) -> datetime:
    """Вверх до целой минуты: планировщик считает целыми минутами."""
    floor = moment.replace(second=0, microsecond=0)
    return floor if floor == moment else floor + timedelta(minutes=1)


def last_pickup(closes_at: datetime, hold_min: int) -> datetime:
    """Последняя выдача: закрытие − 5 − hold_min (17:40 при закрытии в 18:00), иначе пакету не хватит полки."""
    return closes_at - WINDOW - timedelta(minutes=hold_min)


def next_slot_start(moment: datetime) -> datetime:
    """Начало ближайшего интервала выдачи не раньше moment: интервалы идут по 5 минут от начала часа."""
    moment = ceil_minute(moment)
    return moment + timedelta(minutes=(-moment.minute) % 5)


def cafes_view(db: Session, now: datetime) -> list[dict]:
    rows = db.execute(
        text("""
            SELECT c.id, c.name, c.floor, c.counter_label, c.accepting, c.paused_until, c.hold_min, c.hall_code,
                   h.opens_at, h.closes_at
              FROM cafes c
              LEFT JOIN cafe_hours h ON h.cafe_id = c.id AND h.weekday = :weekday
             ORDER BY c.floor DESC
        """),
        {"weekday": now.isoweekday()},
    ).all()
    readings, now_real = latest_readings(db), real_now()
    return [cafe_view(db, row, now, hall_brief(readings.get(row.hall_code), now_real, now)) for row in rows]


def hall_brief(reading, now_real: datetime, now: datetime) -> dict | None:
    """«Свободно 18 из 60 · 12:31» или «Нет свежих данных» (stale): замер старше 45 настоящих секунд."""
    if reading is None:
        return None
    view = hall_view(reading, now_real, now)
    return {"free": view["free"], "total": view["capacity"], "measured_at": view["shown_at"],
            "queue_len": view["queue_len"], "stale": view["stale"]}


def cafe_view(db: Session, row, now: datetime, hall: dict | None = None) -> dict:
    accepting = row.accepting and (row.paused_until is None or row.paused_until <= now)
    view = {
        "id": row.id,
        "name": row.name,
        "floor": row.floor,
        "counter": row.counter_label,
        "open": False,
        "accepting": accepting,
        "opens_at": None,
        "closes_at": None,
        "last_pickup": None,
        "nearest_pickup": None,
        "hall": hall,                       # последний замер зала (шаг 11)
    }
    if row.opens_at is None:                # в этот день кафе закрыто
        return view
    opens = datetime.combine(now.date(), row.opens_at, tzinfo=now.tzinfo)
    closes = datetime.combine(now.date(), row.closes_at, tzinfo=now.tzinfo)
    last = last_pickup(closes, row.hold_min)
    view |= {
        "open": opens <= now < closes,
        "opens_at": row.opens_at.strftime("%H:%M"),
        "closes_at": row.closes_at.strftime("%H:%M"),
        "last_pickup": last.isoformat(),
    }
    if view["open"] and accepting:
        slot = nearest_free_slot(db, row.id, next_slot_start(now + PICKUP_LEAD), last)
        if slot is not None:
            view["nearest_pickup"] = {"from": slot.starts_at.isoformat(), "to": slot.ends_at.isoformat()}
    return view


def nearest_free_slot(db: Session, cafe_id: str, earliest: datetime, last: datetime):
    """Ближайший интервал с местом у стойки. Точное время для корзины считает планировщик (шаги 5–6)."""
    return db.execute(
        text("""
            SELECT starts_at, ends_at FROM pickup_slots
             WHERE cafe_id = :cafe_id AND starts_at >= :earliest AND starts_at <= :last
               AND counter_used < counter_cap
             ORDER BY starts_at LIMIT 1
        """),
        {"cafe_id": cafe_id, "earliest": earliest, "last": last},
    ).first()
