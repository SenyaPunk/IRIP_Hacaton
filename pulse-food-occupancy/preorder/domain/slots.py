"""Интервал выдачи для корзины (шаг 5): find_slot вокруг планировщика.

Планировщик (app/domain/planner.py) считает целыми минутами от полуночи и ничего не знает о базе. Здесь —
всё остальное: перевод времени, занятые минуты из kitchen_segments, лимиты окон из kitchen_windows,
место у стойки и ячейки полки из pickup_slots и нагрузка L (раздел 4, шаги 2 и 3).
"""

import math
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.cafes import ceil_minute, last_pickup, next_slot_start
from preorder.domain.planner import SLOT, WINDOW, Dish, Kitchen, Segment, fits, plan_order

PAY_MIN = 2              # минуты на оплату: вариант показывается, только если на оплату остаётся не меньше 2 минут
ASSEMBLY_WAIT = 20       # собранный пакет ждёт начала интервала не дольше 20 минут (horizon планировщика)
ASAP_AHEAD = 60          # «Как можно скорее» ищет интервал в ближайший час
RESERVE_MIN = 5          # резерв держится до срока оплаты: не дольше 5 минут


@dataclass(frozen=True)
class CartLine:
    """Строка корзины с минутами этого кафе: рецепты в двух кафе могут различаться (cafe_menu)."""
    dish_id: str
    qty: int
    work: int            # минуты повара; 0 — готовое с витрины
    lead: int            # минуты до готового блюда
    hold: int            # допустимое ожидание до конца интервала выдачи


@dataclass(frozen=True)
class SlotCafe:
    id: str
    assembly_by_cook: bool
    shelf_cells: int
    hold_min: int
    items_per_bag: int
    closes_at: datetime | None       # сегодня; None — в этот день кафе закрыто


@dataclass(frozen=True)
class SlotOption:
    """Подходящий интервал: план минут, нагрузка L и срок оплаты, если оформить заказ сейчас."""
    cafe_id: str
    slot_id: int
    pickup_from: datetime
    pickup_to: datetime
    plan: list[Segment]              # минуты от полуночи; дорожки с 0, в kitchen_segments — с 1
    load: float                      # L из раздела 4
    bags: int
    start_cook_at: datetime          # первая закреплённая минута
    pay_until: datetime              # 5 минут или первая закреплённая минута — что раньше


@dataclass(frozen=True)
class PickupSlot:
    id: int
    counter_cap: int
    counter_used: int
    shelf_used: int


def to_min(moment: datetime) -> int:
    """Минуты от полуночи по Москве: 12:30 → 750. Секунды отбрасываются: на вход идут целые минуты."""
    local = moment.astimezone(MSK)
    return local.hour * 60 + local.minute


def to_dt(day: date, minute: int) -> datetime:
    return datetime.combine(day, time(0), tzinfo=MSK) + timedelta(minutes=minute)


def window_start(moment: datetime) -> datetime:
    """Начало 5-минутного окна кухни, в которое попадает moment."""
    local = moment.astimezone(MSK).replace(second=0, microsecond=0)
    return local - timedelta(minutes=local.minute % WINDOW)


def expand(lines: Iterable[CartLine]) -> list[Dish]:
    """Порции разворачиваются: два сэндвича — два блюда со своими минутами. Номер порции идёт по строкам."""
    dishes = []
    for line in lines:
        for _ in range(line.qty):
            dishes.append(Dish(len(dishes), line.work, line.lead, line.hold))
    return dishes


def bags_for(lines: Iterable[CartLine], items_per_bag: int) -> int:
    """Пакетов в заказе: один на каждые items_per_bag порций, витрина едет в том же пакете (решение 18)."""
    return max(1, math.ceil(sum(line.qty for line in lines) / items_per_bag))


def cart_lines(db: Session, cafe_id: str, items: Iterable[tuple[str, int]]) -> list[CartLine] | None:
    """Строки корзины с минутами и ожиданием этого кафе; None — какого-то блюда в кафе нет."""
    items = list(items)
    rows = {row.dish_id: row for row in db.execute(
        text("""
            SELECT dish_id, work_min, lead_min, ready_hold_min FROM cafe_menu
             WHERE cafe_id = :cafe_id AND dish_id = ANY(:dish_ids) AND in_menu
        """),
        {"cafe_id": cafe_id, "dish_ids": [dish_id for dish_id, _ in items]},
    )}
    if any(dish_id not in rows for dish_id, _ in items):
        return None
    return [CartLine(dish_id, qty, rows[dish_id].work_min, rows[dish_id].lead_min, rows[dish_id].ready_hold_min)
            for dish_id, qty in items]


def load_cafe(db: Session, cafe_id: str, now: datetime) -> SlotCafe:
    row = db.execute(
        text("""
            SELECT c.id, c.assembly_by_cook, c.shelf_cells, c.hold_min, c.items_per_bag, h.closes_at
              FROM cafes c
              LEFT JOIN cafe_hours h ON h.cafe_id = c.id AND h.weekday = :weekday
             WHERE c.id = :cafe_id
        """),
        {"cafe_id": cafe_id, "weekday": now.astimezone(MSK).isoweekday()},
    ).one()
    closes = None if row.closes_at is None else datetime.combine(now.astimezone(MSK).date(), row.closes_at, tzinfo=MSK)
    return SlotCafe(row.id, row.assembly_by_cook, row.shelf_cells, row.hold_min, row.items_per_bag, closes)


@dataclass
class KitchenDay:
    """Окна кухни и закреплённые минуты кафе за промежуток: один запрос на весь поиск интервала."""
    windows: dict[int, tuple[int, int]]      # начало окна, минуты -> (поваров, лимит дорожки)
    busy: dict[int, set[int]]                # дорожка с 0 -> закреплённые минуты

    def kitchen(self, since: int, until: int) -> Kitchen:
        """Kitchen для планировщика на [since, until): лимиты окон в cap_at, вне окон кухни лимит 0."""
        starts = range(since, until, WINDOW)
        lanes = max((self.windows[w][0] for w in starts if w in self.windows), default=0)
        cap_at = {(lane, w): (self.windows[w][1] if lane < self.windows[w][0] else 0)   # 0 — повара нет
                  for w in starts if w in self.windows for lane in range(lanes)}
        busy = {lane: {m for m in minutes if since <= m < until} for lane, minutes in self.busy.items() if lane < lanes}
        return Kitchen(lanes, 0, busy, cap_at)

    def used(self, w: int) -> int:
        """Закреплённые минуты окна на всех дорожках (U_w)."""
        return sum(1 for minutes in self.busy.values() for m in minutes if w <= m < w + WINDOW)

    def capacity(self, w: int) -> int:
        """Лимит окна по всем дорожкам (C_w)."""
        lanes, cap = self.windows.get(w, (0, 0))
        return lanes * cap


def load_kitchen_day(db: Session, cafe_id: str, since: datetime, until: datetime) -> KitchenDay:
    """Окна и закреплённые минуты на [since, until); since — начало окна, а не текущая минута:
    лимит окна учитывает и уже прошедшие минуты."""
    params = {"cafe_id": cafe_id, "since": since, "until": until}
    windows = {to_min(row.starts_at): (row.lanes, row.lane_cap_min) for row in db.execute(text("""
        SELECT starts_at, lanes, lane_cap_min FROM kitchen_windows
         WHERE cafe_id = :cafe_id AND starts_at >= :since AND starts_at < :until
    """), params)}
    busy: dict[int, set[int]] = {}
    for row in db.execute(text("""
        SELECT lane, starts_at, ends_at FROM kitchen_segments
         WHERE cafe_id = :cafe_id AND ends_at > :since AND starts_at < :until
    """), params):
        busy.setdefault(row.lane - 1, set()).update(range(to_min(row.starts_at), to_min(row.ends_at)))
    return KitchenDay(windows, busy)


def load_kitchen(db: Session, cafe_id: str, since: datetime, until: datetime) -> Kitchen:
    """Kitchen для одного интервала (оформление заказа, шаг 6): занятые минуты с начала окна since."""
    return load_kitchen_day(db, cafe_id, since, until).kitchen(to_min(since), to_min(until))


def load_slots(db: Session, cafe_id: str, since: datetime, until: datetime) -> dict[int, PickupSlot]:
    rows = db.execute(text("""
        SELECT id, starts_at, counter_cap, counter_used, shelf_used FROM pickup_slots
         WHERE cafe_id = :cafe_id AND starts_at >= :since AND starts_at < :until
    """), {"cafe_id": cafe_id, "since": since, "until": until})
    return {to_min(r.starts_at): PickupSlot(r.id, r.counter_cap, r.counter_used, r.shelf_used) for r in rows}


def count_to_remove(db: Session, cafe_id: str) -> int:
    """Ячейки «Убрать»: заняты, пока кассир не снимет пакет, — и в плане тоже."""
    return db.execute(text("SELECT count(*) FROM shelves WHERE cafe_id = :cafe_id AND state = 'to_remove'"),
                      {"cafe_id": cafe_id}).scalar_one()


def shelf_free(slots: dict[int, PickupSlot], first: int, hold_end: int, cells: int, stuck: int) -> bool:
    """Свободная ячейка во всех интервалах [first, hold_end): так же проверяет TAKE_SHELF при оформлении."""
    for start in range(first, hold_end, SLOT):
        slot = slots.get(start)
        if slot is None or slot.shelf_used + 1 + stuck > cells:
            return False
    return True


def load_of(plan: list[Segment], day: KitchenDay, slot: PickupSlot, bags: int) -> float:
    """L = max( max_w (U_w + a_w) / C_w , (S + b) / S_max ) по окнам, куда легла работа заказа."""
    added = Counter(m - m % WINDOW for seg in plan for m in range(seg.start, seg.end))
    kitchen = max(((day.used(w) + a) / day.capacity(w) for w, a in added.items() if day.capacity(w) > 0), default=0.0)
    return max(kitchen, (slot.counter_used + bags) / slot.counter_cap)


def earliest_minute(dishes: list[Dish], T: int, start: int) -> int:
    """Самая ранняя минута, которую может занять заказ к интервалу T: сборка или самое раннее блюдо."""
    lows = [T - ASSEMBLY_WAIT] + [T + SLOT - d.lead - d.hold for d in dishes if d.work > 0]
    return max(start + PAY_MIN, min(lows))


def surely_no_plan(dishes: list[Dish], T: int, now_min: int, kitchen: Kitchen) -> bool:
    """Быстрый отказ до перебора: интервал заведомо пустой (только необходимые условия плана).

    Ответ планировщика это не меняет: если не хватает свободных минут в окнах или какое-то блюдо
    не встаёт ни на одну дорожку даже само по себе, плана нет. Зато перебор с бюджетом 20 000 шагов
    не тратится на интервалы, где кухня заполнена, и find_slot укладывается в 50 мс (шаг 5).
    """
    lanes = range(kitchen.lanes)
    used = {lane: set(kitchen.busy.get(lane, ())) for lane in lanes}
    low = earliest_minute(dishes, T, now_min)
    free = sum(max(0, kitchen.cap_at.get((lane, w), kitchen.lane_cap) - sum(1 for m in used[lane] if w <= m < w + WINDOW))
               for w in range(low - low % WINDOW, T, WINDOW) for lane in lanes)
    if free < 1 + sum(d.work for d in dishes):           # работа блюд и минута сборки
        return True
    assembly = range(max(now_min + PAY_MIN, T - ASSEMBLY_WAIT), T)
    if not any(fits(kitchen, used, lane, s, 1) for s in assembly for lane in lanes):
        return True
    # У одинаковых порций одно и то же окно готовки. Проверяем его вместимость до перебора:
    # например, свободные минуты за полчаса до выдачи не помогут приготовить горячий кофе.
    for (work, lead, hold), qty in Counter((d.work, d.lead, d.hold) for d in dishes if d.work > 0).items():
        starts = range(max(now_min + PAY_MIN, T + SLOT - lead - hold), T - 1 - lead + 1)   # сборка не позже T − 1
        if qty > 1:
            end = starts.stop - 1 + work
            possible = 0
            for w in range(starts.start - starts.start % WINDOW, end, WINDOW):
                length = min(w + WINDOW, end) - max(w, starts.start)
                for lane in lanes:
                    cap = kitchen.cap_at.get((lane, w), kitchen.lane_cap)
                    occupied = sum(1 for m in used[lane] if w <= m < w + WINDOW)
                    possible += min(length, max(0, cap - occupied))
            if possible < qty * work:
                return True
        if not any(fits(kitchen, used, lane, s, work) for s in starts for lane in lanes):
            return True
    return False


def candidates(mode: str, first: int, last: int, now_min: int, wanted: int | None, allow_earlier: bool) -> Iterator[int]:
    """Интервалы по порядку проверки (минуты от полуночи)."""
    if mode == "asap":                                   # от ближайшего на час вперёд
        yield from range(first, min(last, now_min + ASAP_AHEAD) + 1, SLOT)
        return
    if wanted is None or wanted > last:
        return
    if not allow_earlier:                                # от желаемого вперёд до последнего интервала дня
        yield from range(max(wanted, first), last + 1, SLOT)
        return
    # «Можно раньше»: ближайший к желаемому, при равной близости — более ранний
    for step in range(0, max(wanted - first, last - wanted) + 1, SLOT):
        for T in (wanted - step, wanted + step) if step else (wanted,):
            if first <= T <= last:
                yield T


def find_slot(db: Session, cart: list[CartLine], cafe: SlotCafe, mode: str, wanted: datetime | None,
              now: datetime, allow_earlier: bool = False, dine_in: bool = False,
              available: set[datetime] | None = None) -> SlotOption | None:
    """Первый подходящий интервал сегодня: минуты повара, место у стойки и ячейка на всё хранение.

    mode — «asap» (ближайший час) или «scheduled» (от wanted вперёд до последней выдачи, а с allow_earlier —
    ближайший к wanted). У заказа «В зале» (dine_in) ячейки нет. None — подходящего интервала нет.
    Если передан available, туда же добавляются все допустимые интервалы дня для этой корзины.
    """
    if cafe.closes_at is None:
        return None
    start = ceil_minute(now)                         # планировщик считает целыми минутами
    day = start.astimezone(MSK).date()
    now_min = to_min(start)
    first = to_min(next_slot_start(start))
    last = to_min(last_pickup(cafe.closes_at, cafe.hold_min))
    wanted_min = None if wanted is None else to_min(next_slot_start(wanted))
    order = list(candidates(mode, first, last, now_min, wanted_min, allow_earlier))
    # Сначала ищем рекомендацию в обычном порядке. Остаток дня проверяем по тем же
    # данным кухни и стоек, без дополнительных запросов и без изменения рекомендации.
    preferred = len(order)
    if available is not None:
        included = set(order)
        order.extend(t for t in range(first, last + 1, SLOT) if t not in included)
    if not order:
        return None

    since = window_start(start)
    until = to_dt(day, max(order))
    slots = load_slots(db, cafe.id, since, to_dt(day, max(order) + SLOT + cafe.hold_min))
    bags = bags_for(cart, cafe.items_per_bag)
    if not any(t in slots and slots[t].counter_used + bags <= slots[t].counter_cap for t in order):
        return None
    kitchen_day = load_kitchen_day(db, cafe.id, since, until)
    stuck = 0 if dine_in else count_to_remove(db, cafe.id)
    dishes = expand(cart)
    hold_extra = SLOT + cafe.hold_min                # хранение после начала интервала: интервал и срок хранения

    best = None
    failed_plans = set()
    for index, T in enumerate(order):
        recommend = best is None and index < preferred
        if not recommend and available is not None and to_dt(day, T) in available:
            continue                                 # этот интервал уже доступен у другой стойки
        slot = slots.get(T)
        if slot is None or slot.counter_used + bags > slot.counter_cap:
            continue
        if not dine_in and not shelf_free(slots, T, T + hold_extra, cafe.shelf_cells, stuck):
            continue                                 # сначала дешёвые проверки, потом планировщик
        low = earliest_minute(dishes, T, now_min)
        kitchen = kitchen_day.kitchen(low - low % WINDOW, T)
        # При поиске на весь день не повторяем перебор для одинаково загруженных окон.
        # Смещения от времени выдачи учитывают и доступное до него время на оплату.
        pattern = (T - low, tuple((lane, T - w, cap) for (lane, w), cap in kitchen.cap_at.items()),
                   frozenset((lane, T - m) for lane, minutes in kitchen.busy.items() for m in minutes))
        if pattern in failed_plans:
            continue
        if surely_no_plan(dishes, T, now_min, kitchen):
            failed_plans.add(pattern)
            continue
        plan = plan_order(dishes, T, now_min, kitchen, assembly_by_cook=cafe.assembly_by_cook, pay_min=PAY_MIN)
        if plan is None:
            failed_plans.add(pattern)
            continue
        assembly = next(seg.start for seg in plan if seg.kind == "assembly")
        if not dine_in and not shelf_free(slots, assembly - assembly % SLOT, T, cafe.shelf_cells, stuck):
            continue                                 # сборка в окне раньше: ячейка нужна и там
        if available is not None:
            available.add(to_dt(day, T))
        if not recommend:
            continue
        first_minute = to_dt(day, min(seg.start for seg in plan))
        best = SlotOption(
            cafe_id=cafe.id, slot_id=slot.id, pickup_from=to_dt(day, T), pickup_to=to_dt(day, T + SLOT),
            plan=plan, load=load_of(plan, kitchen_day, slot, bags), bags=bags, start_cook_at=first_minute,
            pay_until=min(now + timedelta(minutes=RESERVE_MIN), first_minute),
        )
        if available is None:
            return best
    return best
