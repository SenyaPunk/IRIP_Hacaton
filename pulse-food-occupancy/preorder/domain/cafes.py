"""Кафе для экрана «Питание»: открыто ли, принимает ли заказы, последняя и ближайшая выдача (шаг 4),
свободные места в зале по последнему замеру (шаг 11)."""

from datetime import datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK, real_now
from preorder.domain.days import WINDOW
from preorder.domain.occupancy import hall_view, latest_readings

PICKUP_LEAD = timedelta(minutes=5)   # раньше чем через 5 минут заказ не забрать: оплата и сборка


def floor_label(floor: int) -> str:
    return str(floor)


def pickup_floor(point_id: str | None, floor: int, counter: str) -> str:
    """В «Юнике» выдача различается только по этажу. Буква нужна для кода ячейки."""
    return floor_label(floor) if point_id == "unik" else f"{floor_label(floor)}, стойка {counter}"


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


def next_opening(now: datetime, weekday: int, opens_at: time) -> datetime:
    """Ближайшее будущее открытие для одного дня еженедельного расписания."""
    local = now.astimezone(MSK)
    day = local.date() + timedelta(days=(weekday - local.isoweekday()) % 7)
    start = datetime.combine(day, opens_at, tzinfo=MSK)
    return start if start > local else start + timedelta(days=7)


def cafes_view(db: Session, now: datetime) -> list[dict]:
    now = now.astimezone(MSK)
    rows = db.execute(
        text("""
            SELECT c.id, c.name, c.floor, c.counter_label, c.accepting, c.paused_until, c.hold_min, c.hall_code,
                   coalesce(c.point_id, c.id) AS point_id, h.opens_at, h.closes_at
              FROM cafes c
              LEFT JOIN points p ON p.id = c.point_id
              LEFT JOIN cafe_hours h ON h.cafe_id = c.id AND h.weekday = :weekday
             ORDER BY p.position, c.floor DESC, c.id
        """),
        {"weekday": now.isoweekday()},
    ).all()
    openings: dict[str, datetime] = {}
    for cafe, weekday, opens_at in db.execute(text("SELECT cafe_id, weekday, opens_at FROM cafe_hours")):
        start = next_opening(now, weekday, opens_at)
        if cafe not in openings or start < openings[cafe]:
            openings[cafe] = start
    readings, now_real = latest_readings(db), real_now()
    return [cafe_view(db, row, now, hall_brief(readings.get(row.hall_code), now_real, now),
                      next_open_at=openings.get(row.id)) for row in rows]


def hall_brief(reading, now_real: datetime, now: datetime) -> dict | None:
    """«Свободно 18 из 60 · 12:31» или «Нет свежих данных» (stale): замер старше 45 настоящих секунд."""
    if reading is None:
        return None
    view = hall_view(reading, now_real, now)
    return {"free": view["free"], "total": view["capacity"], "measured_at": view["shown_at"],
            "queue_len": view["queue_len"], "stale": view["stale"]}


def cafe_view(db: Session, row, now: datetime, hall: dict | None = None, *,
              next_open_at: datetime | None = None) -> dict:
    accepting = row.accepting and (row.paused_until is None or row.paused_until <= now)
    view = {
        "id": row.id,
        "name": row.name,
        "point_id": row.point_id,
        "floor": row.floor,
        "counter": row.counter_label,
        "open": False,
        "accepting": accepting,
        "opens_at": None,
        "closes_at": None,
        "next_open_at": next_open_at.isoformat() if next_open_at else None,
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


def points_view(db: Session) -> list[dict]:
    """Точки питания по порядку: название, подпись и кафе (стойки) точки. Кафе без точки — сама себе точка."""
    rows = db.execute(
        text("""
            SELECT coalesce(p.id, c.id) AS id, coalesce(p.name, c.name) AS name, p.about,
                   array_agg(c.id ORDER BY c.floor DESC, c.id) AS cafes, min(c.floor) AS low, max(c.floor) AS high
              FROM cafes c LEFT JOIN points p ON p.id = c.point_id
             GROUP BY coalesce(p.id, c.id), coalesce(p.name, c.name), p.about, p.position
             ORDER BY coalesce(p.position, 1000), 1
        """),
    ).all()
    return [{"id": r.id, "name": r.name, "about": r.about, "cafes": list(r.cafes),
             "floors": sorted({r.low, r.high}, reverse=True)} for r in rows]
