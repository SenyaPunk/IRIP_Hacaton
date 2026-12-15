"""Тестовые кафе, график, меню и роли в отдельной БД каждого корпуса."""

import argparse
from datetime import time

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.config import get_settings
from preorder.db import make_engine

# Идентификаторы точек в модуле загруженности. Этаж стойки выдачи
# может отличаться от этажа самой столовой.
CAMPUS_CANTEENS = {
    "v78": {"floor-1": 2, "floor-minus-1": 1},
    "s20": {"floor-1": 4, "floor-minus-1": 3},
    "mp1": {"floor-1": 5},
}
CANTEEN_NAMES = {
    1: "Столовая №1",
    2: "Буфет у главного входа",
    3: "Столовая корпуса С-20",
    4: "Кофейня у ауд. 204",
    5: "Буфет МП-1",
}
# Этаж, стойка, код зала, поваров на смене.
COUNTERS = {"floor-1": (1, "А", "cafe-1", 2), "floor-minus-1": (-1, "Б", "cafe-minus-1", 3)}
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

# id, название, кафе, цена ₽, вид, минут работы, минут до готовности, допустимое ожидание, квота витрины,
# халяль подтверждён, аллергены (docs/decisions.md, решение 19)
DISHES = [
    ("sandwich-chicken", "Сэндвич с курицей", BOTH, 260, "cook", 3, 3, 30, None, True, ["gluten"]),
    ("tea-black", "Чай", BOTH, 60, "cook", 1, 1, 15, None, False, []),
    ("omelet", "Омлет в духовке", BOTH, 190, "cook", 2, 8, 10, None, False, ["eggs", "milk"]),
    ("soup-day", "Суп дня", MINUS_1, 180, "cook", 2, 6, 15, None, False, ["celery"]),
    ("pizza", "Пицца", MINUS_1, 290, "cook", 1, 11, 10, None, False, ["gluten", "milk"]),
    ("plov", "Плов", MINUS_1, 240, "cook", 6, 6, 20, None, True, []),
    ("croissant", "Круассан", BOTH, 90, "stock", 0, 0, 60, 15, False, ["gluten", "milk", "eggs"]),
    ("mors", "Морс", BOTH, 70, "stock", 0, 0, 60, 15, False, []),
]

COFFEE_SHOP = [
    ("coffee", "Капучино", ("floor-1",), 140, "cook", 2, 2, 10, None, False, ["milk"]),
    ("apple-puff", "Слойка с яблоком", ("floor-1",), 110, "stock", 0, 0, 60, 20, False, ["gluten", "eggs", "milk"]),
]


def campus_menu(campus_id: str):
    if campus_id == "v78":
        yield from DISHES
        return
    for dish_id, name, cafes, *details in DISHES:
        if dish_id == "pizza" or (campus_id == "mp1" and dish_id == "plov"):
            continue
        yield dish_id, name, ("floor-1",) if campus_id == "mp1" else cafes, *details
    yield from COFFEE_SHOP


# девять тестовых аккаунтов из раздела 14: имя для входа, роль, кафе, «Только 1-й этаж», подпись на экране входа
ACCOUNTS = [
    ("student-1", "student", None, False, "Студент"),
    ("student-2", "student", None, True, "Студент (только 1-й этаж)"),
    ("cook-floor-1", "cook", "floor-1", False, "Повар этажа 1"),
    ("cashier-floor-1", "cashier", "floor-1", False, "Кассир этажа 1"),
    ("cook-floor-minus-1", "cook", "floor-minus-1", False, "Повар этажа −1"),
    ("cashier-floor-minus-1", "cashier", "floor-minus-1", False, "Кассир этажа −1"),
    ("admin-floor-1", "cafe_admin", "floor-1", False, "Администратор кафе этажа 1"),
    ("admin-floor-minus-1", "cafe_admin", "floor-minus-1", False, "Администратор кафе этажа −1"),
    ("service-admin", "service_admin", None, False, "Администратор сервиса"),
]
RUSH_STUDENTS = 20
RUSH_FLOOR1_ONLY = {5, 12, 18}              # трое с отметкой «Только 1-й этаж» (таблица наплыва, шаг 11)
SHELF_CELLS = 30


def seed(db: Session, load_students: int = 0, *, campus_id: str = "v78") -> None:
    now = clock.now()
    counters = CAMPUS_CANTEENS[campus_id]
    for cafe_id, canteen_id in counters.items():
        name = CANTEEN_NAMES[canteen_id]
        floor, counter, hall, cooks = COUNTERS[cafe_id]
        db.execute(
            text("""
                INSERT INTO cafes (id, name, floor, counter_label, hall_code, assembly_by_cook, preorder_share,
                                   counter_cap, shelf_cells, hold_min, max_cook_items, max_bags, items_per_bag)
                VALUES (:id, :name, :floor, :counter, :hall, true, 0.8, 6, :cells, 15, 5, 2, 4)
                ON CONFLICT (id) DO NOTHING
            """),
            {"id": cafe_id, "name": name, "floor": floor, "counter": counter, "hall": hall, "cells": SHELF_CELLS},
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

    for dish_id, name, cafes, price, kind, work, lead, hold, quota, halal, allergens in campus_menu(campus_id):
        db.execute(text("INSERT INTO dishes (id, name) VALUES (:id, :name) ON CONFLICT DO NOTHING"),
                   {"id": dish_id, "name": name})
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
    parser = argparse.ArgumentParser(description="Тестовые данные двух кафе")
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
