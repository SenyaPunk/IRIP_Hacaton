"""Меню с ценой и наличием по каждому кафе (шаг 4, раздел 3).

Недоступные позиции не исчезают, а становятся серыми с причиной. Блюдо по заказу, которому не хватает
двух окон кухни при обычном лимите дорожки, в этот день не продаётся и в меню не попадает; при длинной
очереди у кассы (шаг 11) оно остаётся в меню с причиной «Много людей у кассы».
"""

from collections import defaultdict
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.cafes import floor_label
from preorder.domain.days import lane_cap
from preorder.errors import AppError

SOLD_OUT = "Закончилось сегодня"
BUSY_QUEUE = "Много людей у кассы"


def fits_two_windows(work_min: int, cap: int) -> bool:
    """Блюдо по заказу должно помещаться в два окна дорожки повара."""
    return work_min <= 2 * cap


def menu_rows(db: Session, today):
    return db.execute(
        text("""
            SELECT m.cafe_id, c.floor, c.preorder_share, c.queue_busy, coalesce(c.point_id, c.id) AS point_id,
                   m.dish_id, d.name, d.description, d.photo_url, d.category,
                   (SELECT extract(epoch FROM p.updated_at)::bigint FROM dish_photos p WHERE p.dish_id = d.id)
                     AS photo_version,
                   m.price_rub, m.allergens, m.item_kind, m.work_min, m.available, m.daily_quota,
                   CASE WHEN m.quota_date = :today THEN m.sold + m.reserved ELSE 0 END AS taken,
                   m.halal_confirmed_at IS NOT NULL AS halal
              FROM cafe_menu m
              JOIN dishes d ON d.id = m.dish_id
              JOIN cafes c ON c.id = m.cafe_id
             WHERE m.in_menu
             ORDER BY m.item_kind, d.name, c.floor DESC
        """),
        {"today": today},
    ).all()


def offer_view(row) -> dict | None:
    """Позиция в одном кафе; None — сегодня в этом кафе не продаётся."""
    if row.item_kind == "cook" and not fits_two_windows(row.work_min, lane_cap(row.preorder_share, busy=False)):
        return None
    left = None if row.daily_quota is None else max(row.daily_quota - row.taken, 0)
    reason = None
    if not row.available or left == 0:
        reason = SOLD_OUT
    elif row.item_kind == "cook" and row.queue_busy and not fits_two_windows(
            row.work_min, lane_cap(row.preorder_share, busy=True)):
        reason = BUSY_QUEUE
    return {
        "cafe_id": row.cafe_id,
        "point_id": row.point_id,
        "floor": row.floor,
        "price_rub": row.price_rub,
        "allergens": list(row.allergens),
        "halal": row.halal,
        "available": reason is None,
        "reason": reason,
        "left": left,
    }


def photo_path(dish_id: str, version: int | None) -> str | None:
    """Фото, загруженное администратором: путь внутри API корпуса, версия сбрасывает кэш браузера."""
    return None if version is None else f"/dishes/{dish_id}/photo?v={version}"


def where_label(floors: list[int]) -> str:
    labels = [floor_label(f) for f in sorted(floors, reverse=True)]
    return "этажи " + " и ".join(labels) if len(labels) > 1 else "только " + labels[0]


def menu_view(db: Session, now: datetime, cafe_id: str | None = None, halal_only: bool = False) -> list[dict]:
    cafes = dict(db.execute(text("SELECT id, floor FROM cafes")).all())
    if cafe_id is not None and cafe_id not in cafes:
        raise AppError("not_found", "Такого кафе нет")
    dishes: dict[str, dict] = {}
    offers: dict[str, list[dict]] = defaultdict(list)
    for row in menu_rows(db, now.date()):
        offer = offer_view(row)
        if offer is None:
            continue
        dishes.setdefault(row.dish_id, {
            "dish_id": row.dish_id, "name": row.name, "description": row.description,
            "photo_url": photo_path(row.dish_id, row.photo_version) or row.photo_url,
            "item_kind": row.item_kind, "category": row.category,
        })
        offers[row.dish_id].append(offer)

    items = []
    for dish_id, dish in dishes.items():
        dish_offers = offers[dish_id]
        if halal_only and not any(o["halal"] for o in dish_offers):
            continue
        floors = [o["floor"] for o in dish_offers]
        here = [o for o in dish_offers if cafe_id is None or o["cafe_id"] == cafe_id]
        if here:
            available = any(o["available"] for o in here)
            reason = None if available else here[0]["reason"]
        else:                                # блюда нет в выбранном кафе: серое, с подсказкой, где оно есть
            available, reason = False, f"Есть только на этаже {' и '.join(floor_label(f) for f in floors)}"
        items.append(dish | {
            "where": where_label(floors),
            "halal": any(o["halal"] for o in dish_offers),
            "available": available,
            "reason": reason,
            "offers": dish_offers,
        })
    return items


def dishes_not_fitting(db: Session, cafe_id: str, cap: int) -> list[str]:
    """Блюда кафе, которым при лимите cap не хватает двух окон: такую долю или блюдо админка не сохраняет."""
    rows = db.execute(
        text("""
            SELECT d.name, m.work_min FROM cafe_menu m JOIN dishes d ON d.id = m.dish_id
             WHERE m.cafe_id = :cafe_id AND m.in_menu AND m.item_kind = 'cook' ORDER BY d.name
        """),
        {"cafe_id": cafe_id},
    ).all()
    return [r.name for r in rows if not fits_two_windows(r.work_min, cap)]
