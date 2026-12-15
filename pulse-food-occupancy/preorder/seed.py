"""Тестовые кафе, график, меню и роли в отдельной БД каждого корпуса."""

import argparse
from datetime import time

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.config import get_settings
from preorder.db import make_engine

# Точки питания корпуса: id, название, подпись. У точки может быть несколько этажей.
POINTS = {
    "v78": [
        ("unik", "Юник", "Этажи 1 и -1"),
        ("panda", "Панда-кафе", "Этаж 1"),
        ("canteen", "Столовая", "Этаж -1"),
    ],
    "s20": [("s20", "Кафе С-20", "Этажи 1 и -1")],
    "mp1": [("mp1", "Буфет МП-1", "Этаж 1")],
}
# Кафе: id, точка, название, этаж, префикс ячеек, код зала, поваров на смене,
# название точки в модуле загруженности. Этаж выдачи может отличаться от этажа зала.
CAFES = {
    "v78": [
        ("floor-1", "unik", "Юник (1 этаж)", 1, "А", "cafe-1", 2, "Юник (1 этаж)"),
        ("floor-minus-1", "unik", "Юник (-1 этаж)", -1, "Б", "cafe-minus-1", 3, "Юник (-1 этаж)"),
        ("panda", "panda", "Панда-кафе", 1, "В", "panda", 2, "Панда-кафе"),
        ("canteen", "canteen", "Столовая", -1, "Г", "canteen", 4, "Столовая"),
    ],
    "s20": [
        ("floor-1", "s20", "Кофейня у ауд. 204", 1, "А", "cafe-1", 2, "Кофейня у ауд. 204 (новая)"),
        ("floor-minus-1", "s20", "Столовая корпуса С-20", -1, "Б", "cafe-minus-1", 3, "Столовая корпуса С-20"),
    ],
    "mp1": [("floor-1", "mp1", "Буфет МП-1", 1, "А", "cafe-1", 2, "Буфет МП-1")],
}
# Кафе корпуса -> точка в модуле загруженности (свежие замеры зала нужны варианту «В зале»).
CAMPUS_CANTEENS = {campus: {cafe[0]: cafe[7] for cafe in cafes} for campus, cafes in CAFES.items()}
OPENS, CLOSES = time(8, 0), time(18, 0)     # без выходных: демо и репетиции идут в любой день

# пары по шаблону расписания РТУ МИРЭА; большая перемена 12:10–12:40
BELLS = [
    (1, time(9, 0), time(10, 30)),
    (2, time(10, 40), time(12, 10)),
    (3, time(12, 40), time(14, 10)),
    (4, time(14, 20), time(15, 50)),
    (5, time(16, 20), time(17, 50)),
    (6, time(18, 0), time(19, 30)),
]

BOTH = ("floor-1", "floor-minus-1")
MINUS_1 = ("floor-minus-1",)
UNIK = BOTH                                 # у двух залов Юника одно меню
PANDA = ("panda",)
CANTEEN = ("canteen",)

# id, название, кафе, цена ₽, вид, минут работы, минут до готовности, допустимое ожидание, квота витрины,
# халяль подтверждён, аллергены (docs/decisions.md, решение 19), категория, описание
DISHES = [
    ("sandwich-chicken", "Сэндвич с курицей", BOTH, 260, "cook", 3, 3, 30, None, True, ["gluten"], "snack",
     "Курица гриль, томаты, салат, соус на хлебе чиабатта"),
    ("tea-black", "Чай", BOTH, 60, "cook", 1, 1, 15, None, False, [], "drink", "Чёрный чай, 300 мл"),
    ("omelet", "Омлет в духовке", BOTH, 190, "cook", 2, 8, 10, None, False, ["eggs", "milk"], "hot",
     "Пышный омлет с зеленью"),
    ("soup-day", "Суп дня", MINUS_1, 180, "cook", 2, 6, 15, None, False, ["celery"], "soup",
     "Куриный суп с лапшой и овощами"),
    ("pizza", "Пицца", MINUS_1, 290, "cook", 1, 11, 10, None, False, ["gluten", "milk"], "hot",
     "Пепперони, моцарелла, томатный соус"),
    ("plov", "Плов", MINUS_1, 240, "cook", 6, 6, 20, None, True, [], "hot", "Рис, говядина, морковь, специи"),
    ("croissant", "Круассан", BOTH, 90, "stock", 0, 0, 60, 15, False, ["gluten", "milk", "eggs"], "snack",
     "Сливочный круассан"),
    ("mors", "Морс", BOTH, 70, "stock", 0, 0, 60, 15, False, [], "drink", "Клюквенный морс, 300 мл"),
]

COFFEE_SHOP = [
    ("coffee", "Капучино", ("floor-1",), 140, "cook", 2, 2, 10, None, False, ["milk"], "drink", "Капучино, 300 мл"),
    ("apple-puff", "Слойка с яблоком", ("floor-1",), 110, "stock", 0, 0, 60, 20, False, ["gluten", "eggs", "milk"],
     "snack", "Слоёное тесто, печёные яблоки"),
]

# Панда-кафе: азиатская кухня, своё меню
PANDA_MENU = [
    ("panda-wok", "Вок с курицей терияки", PANDA, 320, "cook", 4, 6, 10, None, False, ["gluten", "soy", "sesame"],
     "hot", "Лапша удон, курица, овощи, соус терияки, кунжут"),
    ("panda-rice", "Жареный рис с овощами", PANDA, 210, "cook", 3, 5, 15, None, True, ["eggs", "soy"], "hot",
     "Рис, яйцо, морковь, кукуруза, зелёный горошек"),
    ("panda-gyoza", "Гёдза с курицей, 6 шт.", PANDA, 260, "cook", 2, 7, 10, None, True, ["gluten", "soy"], "hot",
     "Обжаренные пельмени с соусом понзу"),
    ("panda-ramen", "Рамен с говядиной", PANDA, 360, "cook", 3, 8, 10, None, False, ["gluten", "soy", "eggs"], "soup",
     "Бульон, лапша, говядина, яйцо, зелёный лук"),
    ("panda-rolls", "Спринг-роллы с овощами", PANDA, 190, "stock", 0, 0, 60, 20, True, ["gluten"], "snack",
     "Рисовая бумага, овощи, кисло-сладкий соус"),
    ("panda-mochi", "Моти манго, 2 шт.", PANDA, 170, "stock", 0, 0, 120, 24, False, ["milk"], "dessert",
     "Рисовое тесто, манговый крем"),
    ("panda-bubble-tea", "Бабл-ти молочный", PANDA, 230, "cook", 2, 2, 10, None, False, ["milk"], "drink",
     "Чёрный чай, молоко, шарики тапиоки, 400 мл"),
    ("panda-green-tea", "Зелёный чай", PANDA, 90, "cook", 1, 1, 15, None, False, [], "drink", "Сенча, 300 мл"),
]

# Столовая: супы и комплексные обеды, своё меню
CANTEEN_MENU = [
    ("canteen-borscht", "Борщ со сметаной", CANTEEN, 150, "cook", 1, 3, 15, None, False, ["milk", "celery"], "soup",
     "Свёкла, капуста, говядина, сметана"),
    ("canteen-noodle", "Куриная лапша", CANTEEN, 130, "cook", 1, 3, 15, None, True, ["gluten", "eggs", "celery"],
     "soup", "Домашняя лапша, курица, морковь"),
    ("canteen-cutlet", "Котлета с картофельным пюре", CANTEEN, 240, "cook", 2, 5, 15, None, False,
     ["gluten", "eggs", "milk"], "hot", "Котлета из говядины и свинины, пюре на молоке"),
    ("canteen-buckwheat", "Гречка с говядиной", CANTEEN, 220, "cook", 2, 4, 15, None, True, [], "hot",
     "Гречка, тушёная говядина, лук"),
    ("canteen-syrniki", "Сырники со сметаной", CANTEEN, 170, "cook", 3, 8, 10, None, False, ["gluten", "eggs", "milk"],
     "hot", "Три сырника, сметана"),
    ("canteen-olivier", "Салат «Оливье»", CANTEEN, 120, "stock", 0, 0, 120, 30, False, ["eggs"], "salad",
     "Картофель, курица, огурец, горошек, майонез"),
    ("canteen-vinegret", "Винегрет", CANTEEN, 100, "stock", 0, 0, 120, 30, True, [], "salad",
     "Свёкла, картофель, морковь, квашеная капуста"),
    ("canteen-pie", "Пирожок с капустой", CANTEEN, 60, "stock", 0, 0, 120, 40, True, ["gluten", "eggs"], "snack",
     "Печёный пирожок"),
    ("canteen-kompot", "Компот из сухофруктов", CANTEEN, 60, "stock", 0, 0, 120, 40, True, [], "drink", "300 мл"),
    ("canteen-tea", "Чай с лимоном", CANTEEN, 40, "cook", 1, 1, 15, None, False, [], "drink", "Чёрный чай, лимон"),
]


def campus_menu(campus_id: str):
    if campus_id == "v78":
        for dish_id, name, _cafes, *details in DISHES:
            yield dish_id, name, UNIK, *details            # в обоих залах Юника меню одинаковое
        yield from PANDA_MENU
        yield from CANTEEN_MENU
        return
    for dish_id, name, cafes, *details in DISHES:
        if dish_id == "pizza" or (campus_id == "mp1" and dish_id == "plov"):
            continue
        yield dish_id, name, ("floor-1",) if campus_id == "mp1" else cafes, *details
    yield from COFFEE_SHOP


# тестовые аккаунты из раздела 14 и сотрудники новых точек В-78: имя для входа, роль, кафе, «Только 1-й этаж», подпись на экране входа
ACCOUNTS = [
    ("student-1", "student", None, False, "Студент"),
    ("student-2", "student", None, True, "Студент (только 1-й этаж)"),
    ("cook-floor-1", "cook", "floor-1", False, "Повар этажа 1"),
    ("cashier-floor-1", "cashier", "floor-1", False, "Кассир этажа 1"),
    ("cook-floor-minus-1", "cook", "floor-minus-1", False, "Повар этажа -1"),
    ("cashier-floor-minus-1", "cashier", "floor-minus-1", False, "Кассир этажа -1"),
    ("admin-floor-1", "cafe_admin", "floor-1", False, "Администратор кафе этажа 1"),
    ("admin-floor-minus-1", "cafe_admin", "floor-minus-1", False, "Администратор кафе этажа -1"),
    ("cook-panda", "cook", "panda", False, "Повар Панда-кафе"),
    ("cashier-panda", "cashier", "panda", False, "Кассир Панда-кафе"),
    ("admin-panda", "cafe_admin", "panda", False, "Администратор Панда-кафе"),
    ("cook-canteen", "cook", "canteen", False, "Повар Столовой"),
    ("cashier-canteen", "cashier", "canteen", False, "Кассир Столовой"),
    ("admin-canteen", "cafe_admin", "canteen", False, "Администратор Столовой"),
    ("service-admin", "service_admin", None, False, "Администратор сервиса"),
]
RUSH_STUDENTS = 20
RUSH_FLOOR1_ONLY = {5, 12, 18}              # трое с отметкой «Только 1-й этаж» (таблица наплыва, шаг 11)
SHELF_CELLS = 30


def seed(db: Session, load_students: int = 0, *, campus_id: str = "v78") -> None:
    now = clock.now()
    counters = CAMPUS_CANTEENS[campus_id]
    # До миграции 0005 точек не было. Только при первом заполнении добавляем
    # описания к старым позициям. Позже администратор может очистить описание.
    first_points_seed = db.scalar(text("SELECT NOT EXISTS (SELECT 1 FROM points)"))
    for position, (point_id, point_name, about) in enumerate(POINTS[campus_id]):
        db.execute(
            text("""
                INSERT INTO points (id, name, about, position) VALUES (:id, :name, :about, :position)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, about = EXCLUDED.about,
                                               position = EXCLUDED.position
            """),
            {"id": point_id, "name": point_name, "about": about, "position": position},
        )
    for cafe_id, point_id, name, floor, counter, hall, cooks, _place in CAFES[campus_id]:
        # Название и точка обновляются и в базе прежнего стенда.
        db.execute(
            text("""
                INSERT INTO cafes (id, name, floor, counter_label, hall_code, assembly_by_cook, preorder_share,
                                   counter_cap, shelf_cells, hold_min, max_cook_items, max_bags, items_per_bag,
                                   point_id)
                VALUES (:id, :name, :floor, :counter, :hall, true, 0.8, 6, :cells, 15, 5, 2, 4, :point)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, point_id = EXCLUDED.point_id
            """),
            {"id": cafe_id, "name": name, "floor": floor, "counter": counter, "hall": hall, "cells": SHELF_CELLS,
             "point": point_id},
        )
        for weekday in range(1, 8):
            db.execute(
                text("""
                    INSERT INTO cafe_hours (cafe_id, weekday, opens_at, closes_at) VALUES (:cafe, :day, :opens, :closes)
                    ON CONFLICT DO NOTHING
                """),
                {"cafe": cafe_id, "day": weekday, "opens": OPENS, "closes": CLOSES},
            )
        db.execute(
            text("""
                INSERT INTO cafe_shifts (cafe_id, starts_at, ends_at, cooks)
                SELECT :cafe, :starts, :ends, :cooks
                 WHERE NOT EXISTS (SELECT 1 FROM cafe_shifts WHERE cafe_id = :cafe)
            """),
            {"cafe": cafe_id, "starts": OPENS, "ends": CLOSES, "cooks": cooks},
        )
        for cell in range(1, SHELF_CELLS + 1):
            db.execute(
                text("INSERT INTO shelves (cafe_id, code) VALUES (:cafe, :code) ON CONFLICT DO NOTHING"),
                {"cafe": cafe_id, "code": f"{counter}-{cell}"},
            )

    for pair, starts, ends in BELLS:
        db.execute(
            text("INSERT INTO bell_schedule (pair, starts_at, ends_at) VALUES (:pair, :s, :e) ON CONFLICT DO NOTHING"),
            {"pair": pair, "s": starts, "e": ends},
        )

    for pulse_id, role, cafe_id, floor1_only, _label in ACCOUNTS:
        if cafe_id is None or cafe_id in counters:
            add_user(db, pulse_id, role, cafe_id, floor1_only, now)
    for n in range(1, RUSH_STUDENTS + 1):
        add_user(db, f"rush-{n:02d}", "student", None, n in RUSH_FLOOR1_ONLY, now)
    for n in range(1, load_students + 1):
        add_user(db, f"load-{n:03d}", "student", None, False, now)
    for pulse_id in ("student-1", "student-2"):      # «Сохранённая карта» в демо: только ID способа оплаты, без номера
        db.execute(
            text("""
                INSERT INTO saved_payment_methods (user_id, provider_method_id, title, consent_at)
                SELECT u.id, 'sim-method-' || u.pulse_id, 'Учебная карта', :now FROM users u
                 WHERE u.pulse_id = :pulse_id
                   AND NOT EXISTS (SELECT 1 FROM saved_payment_methods s WHERE s.user_id = u.id)
            """),
            {"pulse_id": pulse_id, "now": now},
        )

    for (dish_id, name, cafes, price, kind, work, lead, hold, quota, halal, allergens,
         category, description) in campus_menu(campus_id):
        db.execute(
            text("""
                INSERT INTO dishes (id, name, category, description) VALUES (:id, :name, :category, :description)
                ON CONFLICT (id) DO UPDATE SET description = EXCLUDED.description
                    WHERE :first_points_seed AND dishes.description IS NULL
            """),
            {"id": dish_id, "name": name, "category": category, "description": description,
             "first_points_seed": first_points_seed})
        for cafe_id in cafes:
            db.execute(
                text("""
                    INSERT INTO cafe_menu (cafe_id, dish_id, price_rub, allergens, item_kind, work_min, lead_min,
                                           ready_hold_min, daily_quota, halal_confirmed_by, halal_confirmed_at)
                    VALUES (:cafe, :dish, :price, CAST(:allergens AS text[]), :kind, :work, :lead, :hold, :quota,
                            CASE WHEN :halal THEN (SELECT min(id) FROM users                -- халяль подтверждает
                                                    WHERE role = 'cafe_admin' AND cafe_id = :cafe) END,   -- админ кафе
                            CASE WHEN :halal THEN CAST(:now AS timestamptz) END)
                    ON CONFLICT DO NOTHING
                """),
                {"cafe": cafe_id, "dish": dish_id, "price": price, "allergens": allergens, "kind": kind,
                 "work": work, "lead": lead, "hold": hold, "quota": quota, "halal": halal, "now": now},
            )


def add_user(db: Session, pulse_id: str, role: str, cafe_id: str | None, floor1_only: bool, now) -> None:
    """Тестовый аккаунт. «Только 1-й этаж» — сразу с отметкой о согласии, как после переключателя в корзине."""
    db.execute(
        text("""
            INSERT INTO users (pulse_id, email, role, cafe_id, floor1_only, floor1_consent_at)
            VALUES (:pulse_id, :email, :role, :cafe_id, :floor1_only, CASE WHEN :floor1_only THEN CAST(:now AS timestamptz) END)
            ON CONFLICT (pulse_id) DO NOTHING
        """),
        {"pulse_id": pulse_id, "email": f"{pulse_id}@example.com", "role": role, "cafe_id": cafe_id,
         "floor1_only": floor1_only, "now": now},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Тестовые данные точек питания")
    parser.add_argument("--campus", choices=CAMPUS_CANTEENS, default="v78")
    parser.add_argument("--load-students", type=int, default=0, help="добавить студентов load-001…load-N")
    args = parser.parse_args()
    engine = make_engine(get_settings().database_url)
    with Session(engine) as db:
        seed(db, load_students=args.load_students, campus_id=args.campus)
        db.commit()
    print("Тестовые данные загружены" + (f", студентов для нагрузки: {args.load_students}" if args.load_students else ""))


if __name__ == "__main__":
    main()
