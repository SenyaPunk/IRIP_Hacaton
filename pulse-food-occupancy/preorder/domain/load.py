"""Панель нагрузки (шаг 10): окна кухни по дорожкам поваров, интервалы выдачи, «Закрыт для новых»,
«Сверх лимита» и план одного заказа — его минуты и интервал подсвечиваются по нажатию на номер.

Дорожка закрыта для новых, когда в окне на ней занято столько минут, сколько разрешает лимит; «Сверх лимита» —
когда занято больше (лимит снизили после брони, раздел 4). Интервал выдачи закрыт для новых, когда место
у стойки занято по плану или кафе не принимает заказы. Заказы «Наплыва» на панели видны: это нагрузка.
"""

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.cafes import floor_label
from preorder.domain.slots import window_start
from preorder.errors import AppError

BEFORE = timedelta(minutes=10)        # панель по умолчанию: от 10 минут назад…
AHEAD = timedelta(minutes=50)         # …до 50 минут вперёд
ACTIVE = ("awaiting_payment", "paid", "awaiting_decision", "cooking", "ready")


def minutes(start: datetime, end: datetime) -> int:
    return int((end - start).total_seconds() // 60)


def load_view(db: Session, cafe_ids: list[str], now: datetime, since: datetime | None = None,
              until: datetime | None = None) -> dict:
    since = since or window_start(now) - BEFORE
    until = until or since + BEFORE + AHEAD
    cafes = db.execute(
        text("SELECT id, name, floor, counter_label, accepting, paused_until, shelf_cells, preorder_share FROM cafes "
             "WHERE id = ANY(:ids) ORDER BY floor DESC"),
        {"ids": cafe_ids},
    ).all()
    return {"since": since.isoformat(), "until": until.isoformat(), "now": now.isoformat(),
            "cafes": [cafe_load(db, cafe, since, until, now) for cafe in cafes]}


def cafe_load(db: Session, cafe, since: datetime, until: datetime, now: datetime) -> dict:
    accepting = cafe.accepting and (cafe.paused_until is None or cafe.paused_until <= now)
    params = {"cafe_id": cafe.id, "since": since, "until": until}
    segments = db.execute(
        text("""
            SELECT s.order_id, s.lane, s.starts_at, s.ends_at, s.kind, o.number, o.status, i.name_snapshot AS dish
              FROM kitchen_segments s
              JOIN orders o ON o.id = s.order_id
              LEFT JOIN order_items i ON i.id = s.order_item_id
             WHERE s.cafe_id = :cafe_id AND s.ends_at > :since AND s.starts_at < :until
             ORDER BY s.lane, s.starts_at
        """),
        params,
    ).all()
    windows = db.execute(
        text("SELECT starts_at, ends_at, lanes, lane_cap_min FROM kitchen_windows "
             "WHERE cafe_id = :cafe_id AND ends_at > :since AND starts_at < :until ORDER BY starts_at"),
        params,
    ).all()
    slots = db.execute(
        text("SELECT id, starts_at, ends_at, counter_cap, counter_used, shelf_used FROM pickup_slots "
             "WHERE cafe_id = :cafe_id AND ends_at > :since AND starts_at < :until ORDER BY starts_at"),
        params,
    ).all()
    numbers = defaultdict(list)
    for row in db.execute(
        text("SELECT pickup_slot_id, number, id FROM orders WHERE cafe_id = :cafe_id AND status = ANY(:active) "
             "AND pickup_slot_id = ANY(:slots) ORDER BY number"),
        {"cafe_id": cafe.id, "active": list(ACTIVE), "slots": [s.id for s in slots]},
    ):
        numbers[row.pickup_slot_id].append({"order_id": row.id, "number": row.number})
    lanes = max([w.lanes for w in windows] + [s.lane for s in segments] + [0])
    return {
        "cafe_id": cafe.id,
        "name": cafe.name,
        "floor": floor_label(cafe.floor),
        "counter": cafe.counter_label,
        "accepting": accepting,
        "lanes": lanes,
        "shelf_cells": cafe.shelf_cells,
        "preorder_share": float(cafe.preorder_share),      # доля предзаказа: лимит дорожки floor(5 × доля)
        "segments": [{"order_id": s.order_id, "number": s.number, "status": s.status, "lane": s.lane,
                      "starts_at": s.starts_at.isoformat(), "ends_at": s.ends_at.isoformat(), "kind": s.kind,
                      "dish": s.dish or "Сборка"} for s in segments],
        "windows": [window_load(w, segments) for w in windows],
        "slots": [{"slot_id": s.id, "starts_at": s.starts_at.isoformat(), "ends_at": s.ends_at.isoformat(),
                   "counter_used": s.counter_used, "counter_cap": s.counter_cap, "shelf_used": s.shelf_used,
                   "closed": not accepting or s.counter_used >= s.counter_cap,
                   "orders": numbers[s.id]} for s in slots],
    }


def window_load(window, segments) -> dict:
    used = defaultdict(int)
    for s in segments:
        overlap = minutes(max(s.starts_at, window.starts_at), min(s.ends_at, window.ends_at))
        if overlap > 0:
            used[s.lane] += overlap
    lanes = [{"lane": lane, "used_min": used[lane], "cap_min": window.lane_cap_min,
              "closed": used[lane] >= window.lane_cap_min, "over": used[lane] > window.lane_cap_min}
             for lane in range(1, window.lanes + 1)]
    return {
        "starts_at": window.starts_at.isoformat(), "ends_at": window.ends_at.isoformat(),
        "lane_cap_min": window.lane_cap_min, "lanes": lanes,
        "closed": all(lane["closed"] for lane in lanes),
        "over_limit": [f"Сверх лимита: {lane['used_min']} из {lane['cap_min']}" for lane in lanes if lane["over"]],
    }


def order_plan(db: Session, order_id: int, cafe_ids: list[str]) -> dict:
    """Минуты повара и интервал выдачи одного заказа — для подсветки на панели."""
    order = db.execute(
        text("SELECT o.id, o.number, o.status, o.cafe_id, o.pickup_slot_id, s.starts_at, s.ends_at "
             "FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id WHERE o.id = :id"),
        {"id": order_id},
    ).first()
    if order is None or order.cafe_id not in cafe_ids:
        raise AppError("not_found", "Заказ не найден")
    segments = db.execute(
        text("""
            SELECT s.lane, s.starts_at, s.ends_at, s.kind, i.name_snapshot AS dish
              FROM kitchen_segments s LEFT JOIN order_items i ON i.id = s.order_item_id
             WHERE s.order_id = :id ORDER BY s.starts_at, s.lane
        """),
        {"id": order_id},
    ).all()
    return {"order_id": order.id, "number": order.number, "status": order.status, "cafe_id": order.cafe_id,
            "slot_id": order.pickup_slot_id, "pickup_from": order.starts_at.isoformat(),
            "pickup_to": order.ends_at.isoformat(),
            "segments": [{"lane": s.lane, "starts_at": s.starts_at.isoformat(), "ends_at": s.ends_at.isoformat(),
                          "kind": s.kind, "dish": s.dish or "Сборка"} for s in segments]}
