"""Выбор кафе и времени выдачи для всей корзины (шаг 6; раздел 4, шаги 1 и 3).

filter_cafes отбрасывает кафе, которые не берут корзину целиком, и называет мешающие позиции с причиной;
choose_option для каждого подходящего кафе ищет интервал (find_slot, шаг 5) и выбирает основной вариант
и запасной — другое кафе. Сведения о халяле и исключённых аллергенах нигде не сохраняются.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK, real_now
from preorder.domain.cafes import floor_label, last_pickup, next_slot_start
from preorder.domain.menu import menu_rows, offer_view
from preorder.domain.occupancy import free_shares
from preorder.domain.planner import SLOT
from preorder.domain.slots import SlotOption, cart_lines, find_slot, load_cafe
from preorder.errors import AppError

FLOOR_1 = 1


@dataclass(frozen=True)
class CartItem:
    dish_id: str
    qty: int
    halal: bool = False             # студент требует халяль у этой строки: строки с разным требованием не сливаются


@dataclass(frozen=True)
class Student:
    id: int
    floor1_only: bool


@dataclass(frozen=True)
class Cafe:
    id: str
    floor: int
    counter: str
    open: bool                      # открыто, принимает заказы и не стоит на паузе
    max_cook_items: int
    max_bags: int
    items_per_bag: int
    point: str = ""                 # точка питания: у двух залов Юника она общая


@dataclass(frozen=True)
class Offer:
    """Позиция в одном кафе сегодня: цена, состав и наличие — свои в каждом кафе."""
    name: str
    price_rub: int
    allergens: list[str]
    halal: bool
    available: bool
    reason: str | None
    left: int | None
    item_kind: str


def load_student(db: Session, user_id: int) -> Student:
    row = db.execute(text("SELECT id, floor1_only FROM users WHERE id = :id"), {"id": user_id}).first()
    if row is None:                     # токен подписан, но аккаунта уже нет (база пересоздана): войти заново
        raise AppError("unauthorized", "Войдите заново")
    return Student(row.id, row.floor1_only)


def load_cafes(db: Session, now: datetime) -> list[Cafe]:
    """Кафе по порядку этажей (1, затем −1) с признаком «открыто и принимает заказы» на сейчас."""
    local = now.astimezone(MSK)
    rows = db.execute(
        text("""
            SELECT c.id, c.floor, c.counter_label, c.accepting, c.paused_until, c.max_cook_items, c.max_bags,
                   c.items_per_bag, coalesce(c.point_id, c.id) AS point_id, h.opens_at, h.closes_at
              FROM cafes c
              LEFT JOIN cafe_hours h ON h.cafe_id = c.id AND h.weekday = :weekday
             ORDER BY c.floor DESC, c.id
        """),
        {"weekday": local.isoweekday()},
    ).all()
    return [Cafe(r.id, r.floor, r.counter_label,
                 r.opens_at is not None and r.opens_at <= local.time() < r.closes_at and r.accepting
                 and (r.paused_until is None or r.paused_until <= now),
                 r.max_cook_items, r.max_bags, r.items_per_bag, r.point_id) for r in rows]


def load_offers(db: Session, now: datetime) -> dict[tuple[str, str], Offer]:
    """(кафе, блюдо) -> позиция. Блюда, которые сегодня в кафе не продаются, сюда не попадают (шаг 4)."""
    offers = {}
    for row in menu_rows(db, now.astimezone(MSK).date()):
        view = offer_view(row)
        if view is not None:
            offers[(row.cafe_id, row.dish_id)] = Offer(row.name, view["price_rub"], view["allergens"], view["halal"],
                                                       view["available"], view["reason"], view["left"], row.item_kind)
    return offers


def item_problem(item: CartItem, cafe: Cafe, offers: dict, exclude: frozenset[str]) -> str | None:
    """Почему строка корзины не собирается в этом кафе; None — собирается."""
    offer = offers.get((cafe.id, item.dish_id))
    if offer is None:
        return "absent"
    if not offer.available:
        return offer.reason                          # «Закончилось сегодня» или «Много людей у кассы»
    if offer.left is not None and offer.left < item.qty:
        return f"Осталось {offer.left}"
    if item.halal and not offer.halal:
        return "halal"
    if exclude & set(offer.allergens):
        return "allergens"
    return None


def dish_name(db: Session, dish_id: str) -> str:
    name = db.execute(text("SELECT name FROM dishes WHERE id = :id"), {"id": dish_id}).scalar()
    if name is None:
        raise AppError("validation_error", "Такого блюда нет")
    return name


def floors_text(floors: list[int]) -> str:
    return " и ".join(floor_label(f) for f in floors)


def reason_text(db: Session, item: CartItem, problem: str, student: Student, cafes: list[Cafe], offers: dict) -> str:
    name = dish_name(db, item.dish_id)
    if problem == "absent":
        floors = [c.floor for c in cafes if (c.id, item.dish_id) in offers]
        if not floors:
            return f"{name} сегодня не продаётся"
        if student.floor1_only and FLOOR_1 not in floors:
            return f"{name} есть только на этаже {floors_text(floors)}, а вам доступен только 1-й этаж"
        return f"{name} есть только на этаже {floors_text(floors)}"
    if problem == "halal":
        floors = [c.floor for c in cafes if (o := offers.get((c.id, item.dish_id))) is not None and o.halal]
        if not floors:
            return f"{name}: халяль не подтверждён ни в одном кафе"
        return f"{name}: халяль подтверждён только на этаже {floors_text(floors)}"
    if problem == "allergens":
        return f"{name}: в составе есть аллергены, которые вы исключили"
    return f"{name}: {problem[0].lower()}{problem[1:]}"


def size_error(cafe: Cafe, items: list[CartItem], offers: dict) -> AppError | None:
    """В одном заказе не больше max_cook_items порций блюд по заказу и max_bags пакетов; витрина в лимит не входит."""
    cooked = sum(i.qty for i in items
                 if (o := offers.get((cafe.id, i.dish_id))) is None or o.item_kind == "cook")
    if cooked > cafe.max_cook_items:
        return AppError("cart_too_big", f"В одном заказе - не больше {cafe.max_cook_items} блюд, которые готовят по заказу",
                        extra={"cook_items": cooked, "max_cook_items": cafe.max_cook_items,
                              "remove": cooked - cafe.max_cook_items})
    bags = sum(i.qty for i in items)
    bags = -(-bags // cafe.items_per_bag)
    if bags > cafe.max_bags:
        portions = cafe.max_bags * cafe.items_per_bag
        return AppError("cart_too_big", f"В одном заказе - не больше {cafe.max_bags} пакетов",
                        extra={"bags": bags, "max_bags": cafe.max_bags,
                              "remove": sum(i.qty for i in items) - portions})
    return None


def point_cafes(db: Session, cafes: list[Cafe], point: str | None) -> list[Cafe]:
    """Кафе выбранной точки питания: корзина Панда-кафе не уходит в Юник, даже если блюдо называется так же."""
    if point is None:
        return cafes
    chosen = [c for c in cafes if c.point == point]
    if not chosen:
        raise AppError("not_found", "Такой точки питания нет")
    return chosen


def point_name(db: Session, point: str | None) -> str:
    name = db.execute(text("SELECT name FROM points WHERE id = :id"), {"id": point}).scalar() if point else None
    return name or "Кафе"


def filter_cafes(db: Session, items: list[CartItem], student: Student, now: datetime,
                 exclude: frozenset[str] = frozenset(), point: str | None = None) -> tuple[list[Cafe], list[dict]]:
    """Шаг 1 раздела 4: кафе, которые берут корзину целиком, или мешающие позиции с причиной.

    Корзина на два заказа не делится: если ни одно кафе не берёт всё, вариантов нет, а blocking_items
    называют позиции, которые мешают в самом подходящем кафе. С point выбор идёт только среди кафе этой точки.
    """
    cafes = point_cafes(db, load_cafes(db, now), point)
    allowed = [c for c in cafes if not student.floor1_only or c.floor == FLOOR_1]   # «Только 1-й этаж»
    if not allowed:
        raise AppError("cafe_closed", f"{point_name(db, point)} - только на этаже -1, "
                                      "а у вас включено «Только 1-й этаж»")
    open_cafes = [c for c in allowed if c.open]
    if not open_cafes:
        raise AppError("cafe_closed", "Кафе на этаже 1 сейчас не принимает заказы" if student.floor1_only
                       else "Сейчас кафе не принимают заказы")
    offers = load_offers(db, now)
    sized = [c for c in open_cafes if size_error(c, items, offers) is None]
    if not sized:
        raise size_error(open_cafes[0], items, offers)               # «сразу 422 cart_too_big»: корзина пишет, сколько убрать
    problems = {c.id: [(item, item_problem(item, c, offers, exclude)) for item in items] for c in sized}
    fitting = [c for c in sized if all(problem is None for _, problem in problems[c.id])]
    if fitting:
        return fitting, []
    # самое подходящее кафе — где меньше мешающих позиций, а при равенстве — где они хотя бы есть в меню:
    # «Плов: много людей у кассы» полезнее, чем «Плов есть только на этаже −1»
    closest = min(sized, key=lambda c: (sum(problem is not None for _, problem in problems[c.id]),
                                        sum(problem == "absent" for _, problem in problems[c.id])))
    return [], [{"item": item.dish_id, "reason": reason_text(db, item, problem, student, cafes, offers)}
                for item, problem in problems[closest.id] if problem is not None]


def last_order_cafe(db: Session, now: datetime) -> str | None:
    """Кафе последнего заказа дня: при равной нагрузке следующий заказ уходит в другое кафе («по очереди»)."""
    return db.execute(
        text("SELECT cafe_id FROM orders WHERE order_date = :today ORDER BY id DESC LIMIT 1"),
        {"today": now.astimezone(MSK).date()},
    ).scalar()


def last_pickup_error(last: datetime) -> AppError:
    """«Последняя выдача сегодня — 17:40–17:45»: на более позднее время и на завтра заказ не принимается."""
    return AppError("after_last_pickup", f"Последняя выдача сегодня - {last:%H:%M}-{last + timedelta(minutes=SLOT):%H:%M}",
                    extra={"last_pickup": last.isoformat()})


def check_wanted(db: Session, cafes: list[Cafe], wanted: datetime, now: datetime) -> None:
    lasts = [last_pickup(sc.closes_at, sc.hold_min) for c in cafes if (sc := load_cafe(db, c.id, now)).closes_at]
    if not lasts:
        return
    target = next_slot_start(wanted).astimezone(MSK)
    if target.date() != now.astimezone(MSK).date() or target > max(lasts):
        raise last_pickup_error(max(lasts))


def choose_option(db: Session, items: list[CartItem], student: Student, mode: str, wanted: datetime | None,
                  now: datetime, allow_earlier: bool = False, dine_in: bool = False,
                  exclude: frozenset[str] = frozenset(),
                  available: set[datetime] | None = None,
                  point: str | None = None) -> tuple[list[tuple[Cafe, SlotOption]], list[dict]]:
    """Шаг 3 раздела 4: основной вариант и запасной (другое кафе), а если вариантов нет — мешающие позиции.

    «Как можно скорее» — самый ранний интервал, при равенстве меньшая L, затем кафе по очереди; у заказа
    «В зале» при равном времени сначала больше свободных мест по последнему замеру (шаг 11).
    «Ко времени» — выбранный интервал в обоих кафе, из подходящих меньшая L; если мест нет — ближайший
    подходящий интервал, а с «Можно раньше» — ближайший к выбранному.
    """
    cafes, blocking = filter_cafes(db, items, student, now, exclude, point)
    if mode == "scheduled" and wanted is not None:
        check_wanted(db, cafes, wanted, now)
    found = []
    for cafe in cafes:
        lines = cart_lines(db, cafe.id, [(item.dish_id, item.qty) for item in items])
        option = find_slot(db, lines, load_cafe(db, cafe.id, now), mode, wanted, now, allow_earlier, dine_in, available)
        if option is not None:
            found.append((cafe, option))
    last = last_order_cafe(db, now)
    target = next_slot_start(wanted) if mode == "scheduled" and wanted is not None else None
    # «В зале» при равном времени — туда, где больше свободных мест; сравниваем, только если оба замера свежие
    shares = free_shares(db, real_now(), now) if dine_in else {}
    by_seats = dine_in and all(shares.get(cafe.id) is not None for cafe, _ in found)

    def rank(pair):
        cafe, option = pair
        distance = abs(option.pickup_from - target) if target is not None else timedelta(0)
        seats = -shares[cafe.id] if by_seats else 0
        return distance, option.pickup_from, seats, option.load, cafe.id == last
    found.sort(key=rank)                             # sort устойчив: при полном равенстве — этаж 1, затем −1
    return found[:2], blocking


def total_rub(cafe_id: str, items: list[CartItem], offers: dict) -> int:
    return sum(offers[(cafe_id, item.dish_id)].price_rub * item.qty for item in items)


def option_view(cafe: Cafe, option: SlotOption, items: list[CartItem], offers: dict) -> dict:
    """Вариант для корзины: кафе, интервал, сумма и состав блюд именно этого кафе."""
    return {
        "cafe_id": cafe.id,
        "floor": cafe.floor,
        "counter": cafe.counter,
        "pickup_from": option.pickup_from.isoformat(),
        "pickup_to": option.pickup_to.isoformat(),
        "total_rub": total_rub(cafe.id, items, offers),
        "bags": option.bags,
        "items": [{"dish_id": item.dish_id, "name": offers[(cafe.id, item.dish_id)].name, "qty": item.qty,
                   "halal": item.halal, "price_rub": offers[(cafe.id, item.dish_id)].price_rub,
                   "allergens": offers[(cafe.id, item.dish_id)].allergens} for item in items],
    }
