"""Ассортимент точки питания: администратор кафе добавляет, меняет и снимает позиции меню.

Меню общее для всех кафе точки: позиция, добавленная администратором Юника на этаже 1, сразу появляется и на
этаже -1. Стоп-лист и квота на день остаются своими у каждой кухни (их ведёт повар, kitchen.update_dish).
Позиция не удаляется из базы, а снимается с продажи (in_menu = false): по ней остаются прошлые заказы и чеки.
"""

import io
import re
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.domain.days import lane_cap
from preorder.domain.menu import fits_two_windows, photo_path
from preorder.errors import AppError

CATEGORIES = {
    "hot": "Горячее", "soup": "Супы", "salad": "Салаты", "snack": "Перекусы и выпечка",
    "dessert": "Десерты", "drink": "Напитки",
}
ALLERGENS = {
    "gluten": "Глютен", "eggs": "Яйца", "milk": "Молоко", "celery": "Сельдерей",
    "soy": "Соя", "sesame": "Кунжут", "fish": "Рыба", "nuts": "Орехи",
}
PHOTO_MAX_BYTES = 2 * 1024 * 1024               # столько принимает API; в базу кладём уменьшенную копию
PHOTO_MAX_SIDE = 960
PHOTO_MAX_PIXELS = 40_000_000                   # защита от «бомбы распаковки»

TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                     "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"], strict=True))


def point_of(db: Session, cafe_id: str) -> dict:
    """Точка кафе и все её кафе. Кафе без точки - сама себе точка."""
    row = db.execute(
        text("""
            SELECT coalesce(c.point_id, c.id) AS id, coalesce(p.name, c.name) AS name
              FROM cafes c LEFT JOIN points p ON p.id = c.point_id WHERE c.id = :cafe
        """),
        {"cafe": cafe_id},
    ).first()
    if row is None:
        raise AppError("not_found", "Такого кафе нет")
    cafes = db.execute(
        text("SELECT id, name, floor, counter_label, preorder_share FROM cafes "
             "WHERE coalesce(point_id, id) = :point ORDER BY floor DESC, id"),
        {"point": row.id},
    ).all()
    return {"id": row.id, "name": row.name, "cafes": cafes}


def slug(name: str) -> str:
    latin = "".join(TRANSLIT.get(ch, ch) for ch in name.lower())
    return re.sub(r"[^a-z0-9]+", "-", latin).strip("-")[:40] or "dish"


def new_dish_id(db: Session, point_id: str, name: str) -> str:
    base = f"{point_id}-{slug(name)}"[:56].rstrip("-")
    taken = set(db.execute(text("SELECT id FROM dishes WHERE id LIKE :prefix"), {"prefix": base + "%"}).scalars())
    if base not in taken:
        return base
    return next(f"{base}-{n}" for n in range(2, 1000) if f"{base}-{n}" not in taken)


def check_fields(fields: dict, point: dict) -> None:
    """Проверки, общие для новой и изменённой позиции: категория, аллергены и время кухни."""
    if "category" in fields and fields["category"] not in CATEGORIES:
        raise AppError("validation_error", "Выберите категорию из списка")
    unknown = set(fields.get("allergens") or []) - set(ALLERGENS)
    if unknown:
        raise AppError("validation_error", "Неизвестный аллерген: " + ", ".join(sorted(unknown)))
    kind, work, lead = fields.get("item_kind"), fields.get("work_min"), fields.get("lead_min")
    if kind == "stock":
        return
    if work is not None and lead is not None and lead < work:
        raise AppError("validation_error", "Время до готовности не может быть меньше работы повара")
    if work is not None:
        if work < 1:
            raise AppError("validation_error", "Для блюда по заказу укажите минуты работы повара")
        for cafe in point["cafes"]:
            cap = lane_cap(cafe.preorder_share, busy=False)
            if not fits_two_windows(work, cap):
                raise AppError("validation_error",
                               f"Работа повара - не больше {2 * cap} мин: иначе блюдо не помещается в два окна кухни")


def kitchen_fields(item_kind: str, work_min: int | None, lead_min: int | None, hold: int | None) -> dict:
    """Витрине минуты повара не нужны: так требует ограничение таблицы cafe_menu."""
    if item_kind == "stock":
        return {"item_kind": "stock", "work_min": 0, "lead_min": 0, "ready_hold_min": 60 if hold is None else hold}
    work = work_min or 1
    return {"item_kind": "cook", "work_min": work, "lead_min": max(lead_min or work, work),
            "ready_hold_min": 15 if hold is None else hold}


def duplicate_name(db: Session, point_id: str, name: str, except_dish: str | None = None) -> bool:
    return db.execute(
        text("""
            SELECT 1 FROM cafe_menu m JOIN dishes d ON d.id = m.dish_id JOIN cafes c ON c.id = m.cafe_id
             WHERE coalesce(c.point_id, c.id) = :point AND m.in_menu AND lower(d.name) = lower(:name)
               AND d.id IS DISTINCT FROM :dish
             LIMIT 1
        """),
        {"point": point_id, "name": name, "dish": except_dish},
    ).first() is not None


def create_dish(db: Session, cafe_id: str, user_id: int, data: dict, now: datetime) -> dict:
    """Новая позиция во всех кафе точки. Халяль подтверждает тот, кто добавил позицию."""
    point = point_of(db, cafe_id)
    name = data["name"].strip()
    if duplicate_name(db, point["id"], name):
        raise AppError("validation_error", f"«{name}» уже есть в меню")
    kitchen = kitchen_fields(data["item_kind"], data.get("work_min"), data.get("lead_min"), data.get("ready_hold_min"))
    check_fields({**data, **kitchen}, point)
    dish_id = new_dish_id(db, point["id"], name)
    db.execute(
        text("INSERT INTO dishes (id, name, description, category) VALUES (:id, :name, :description, :category)"),
        {"id": dish_id, "name": name, "description": (data.get("description") or "").strip() or None,
         "category": data["category"]},
    )
    for cafe in point["cafes"]:
        db.execute(
            text("""
                INSERT INTO cafe_menu (cafe_id, dish_id, price_rub, allergens, item_kind, work_min, lead_min,
                                       ready_hold_min, daily_quota, halal_confirmed_by, halal_confirmed_at)
                VALUES (:cafe, :dish, :price, CAST(:allergens AS text[]), :item_kind, :work_min, :lead_min,
                        :ready_hold_min, :quota, :halal_by, :halal_at)
            """),
            {"cafe": cafe.id, "dish": dish_id, "price": data["price_rub"], "allergens": sorted(set(data["allergens"])),
             "quota": data.get("daily_quota"), "halal_by": user_id if data["halal"] else None,
             "halal_at": now if data["halal"] else None, **kitchen},
        )
    return assortment_item(db, cafe_id, dish_id)


def update_dish(db: Session, cafe_id: str, dish_id: str, user_id: int, data: dict, now: datetime) -> dict:
    """Изменить позицию во всех кафе точки. Новые цена и время кухни действуют для следующих заказов."""
    point = point_of(db, cafe_id)
    current = assortment_item(db, cafe_id, dish_id)
    if "name" in data:
        data["name"] = data["name"].strip()
        if duplicate_name(db, point["id"], data["name"], except_dish=dish_id):
            raise AppError("validation_error", f"«{data['name']}» уже есть в меню")
    kind = data.get("item_kind", current["item_kind"])
    if any(k in data for k in ("item_kind", "work_min", "lead_min", "ready_hold_min")):
        data |= kitchen_fields(kind, data.get("work_min", current["work_min"]),
                               data.get("lead_min", current["lead_min"]),
                               data.get("ready_hold_min", current["ready_hold_min"]))
    check_fields({"item_kind": kind, **data}, point)
    dish_fields = {k: data[k] for k in ("name", "description", "category") if k in data}
    if "description" in dish_fields:
        dish_fields["description"] = (dish_fields["description"] or "").strip() or None
    if dish_fields:
        assignments = ", ".join(f"{k} = :{k}" for k in dish_fields)
        db.execute(text(f"UPDATE dishes SET {assignments} WHERE id = :dish"),   # noqa: S608 - имена полей из списка
                   dish_fields | {"dish": dish_id})
    menu_fields = {k: data[k] for k in ("price_rub", "item_kind", "work_min", "lead_min", "ready_hold_min", "in_menu")
                   if k in data}
    if "allergens" in data:
        menu_fields["allergens"] = sorted(set(data["allergens"]))
    if data.get("clear_quota"):
        menu_fields["daily_quota"] = None
    elif data.get("daily_quota") is not None:
        menu_fields["daily_quota"] = data["daily_quota"]
    if "halal" in data:
        menu_fields["halal_confirmed_by"] = user_id if data["halal"] else None
        menu_fields["halal_confirmed_at"] = now if data["halal"] else None
    if menu_fields:
        assignments = ", ".join(
            f"{k} = CAST(:{k} AS text[])" if k == "allergens" else f"{k} = :{k}" for k in menu_fields)
        db.execute(
            text(f"UPDATE cafe_menu SET {assignments} WHERE dish_id = :dish AND cafe_id = ANY(:cafes)"),  # noqa: S608
            menu_fields | {"dish": dish_id, "cafes": [c.id for c in point["cafes"]]},
        )
    return assortment_item(db, cafe_id, dish_id)


def assortment(db: Session, cafe_id: str) -> dict:
    """Меню точки для администратора: всё, что в продаже, и снятые позиции (их можно вернуть)."""
    point = point_of(db, cafe_id)
    rows = db.execute(ITEMS_SQL, {"cafe": cafe_id, "dish": None}).all()
    return {
        "point": {"id": point["id"], "name": point["name"],
                  "cafes": [{"id": c.id, "name": c.name, "floor": c.floor, "counter": c.counter_label}
                            for c in point["cafes"]]},
        "categories": CATEGORIES, "allergens": ALLERGENS,
        "max_work_min": min(2 * lane_cap(c.preorder_share, busy=False) for c in point["cafes"]),
        "items": [item_view(r) for r in rows],
    }


ITEMS_SQL = text("""
    SELECT m.dish_id, d.name, d.description, d.category, d.photo_url AS stock_photo_url, m.price_rub, m.item_kind, m.work_min, m.lead_min,
           m.ready_hold_min, m.daily_quota, m.allergens, m.in_menu, m.halal_confirmed_at IS NOT NULL AS halal,
           (SELECT extract(epoch FROM p.updated_at)::bigint FROM dish_photos p WHERE p.dish_id = d.id) AS photo_version
      FROM cafe_menu m JOIN dishes d ON d.id = m.dish_id
     WHERE m.cafe_id = :cafe AND (CAST(:dish AS text) IS NULL OR m.dish_id = :dish)
     ORDER BY NOT m.in_menu, d.category, d.name
""")


def item_view(r) -> dict:
    return {"dish_id": r.dish_id, "name": r.name, "description": r.description, "category": r.category,
            "price_rub": r.price_rub, "item_kind": r.item_kind, "work_min": r.work_min, "lead_min": r.lead_min,
            "ready_hold_min": r.ready_hold_min, "daily_quota": r.daily_quota, "allergens": list(r.allergens),
            "halal": r.halal, "in_menu": r.in_menu, "photo_url": photo_path(r.dish_id, r.photo_version),
            "stock_photo_url": r.stock_photo_url}


def assortment_item(db: Session, cafe_id: str, dish_id: str) -> dict:
    row = db.execute(ITEMS_SQL, {"cafe": cafe_id, "dish": dish_id}).first()
    if row is None:
        raise AppError("not_found", "Такой позиции в меню этой точки нет")
    return item_view(row)


def prepare_photo(data: bytes) -> bytes:
    """Проверить картинку и сохранить уменьшенный JPEG без метаданных (в EXIF бывает геопозиция)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not data:
        raise AppError("validation_error", "Выберите фото")
    if len(data) > PHOTO_MAX_BYTES:
        raise AppError("validation_error", "Фото - не больше 2 МБ")
    signatures = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")
    if not data.startswith(signatures) and not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        raise AppError("validation_error", "Подойдёт фото в формате JPEG, PNG или WebP")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.width * probe.height > PHOTO_MAX_PIXELS:
                raise AppError("validation_error", "Слишком большое изображение")
            probe.verify()
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=84, optimize=False, progressive=True)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise AppError("validation_error", "Не удалось прочитать фото") from exc
    return out.getvalue()


def save_photo(db: Session, cafe_id: str, dish_id: str, data: bytes, now: datetime) -> dict:
    assortment_item(db, cafe_id, dish_id)            # позиция есть в меню точки этого сотрудника
    jpeg = prepare_photo(data)
    db.execute(
        text("""
            INSERT INTO dish_photos (dish_id, mime, data, updated_at) VALUES (:dish, 'image/jpeg', :data, :now)
            ON CONFLICT (dish_id) DO UPDATE SET mime = EXCLUDED.mime, data = EXCLUDED.data,
                                                updated_at = EXCLUDED.updated_at
        """),
        {"dish": dish_id, "data": jpeg, "now": now},
    )
    return assortment_item(db, cafe_id, dish_id)


def delete_photo(db: Session, cafe_id: str, dish_id: str) -> dict:
    assortment_item(db, cafe_id, dish_id)
    db.execute(text("DELETE FROM dish_photos WHERE dish_id = :dish"), {"dish": dish_id})
    return assortment_item(db, cafe_id, dish_id)
