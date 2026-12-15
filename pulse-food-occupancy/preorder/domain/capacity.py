"""Ёмкость большой перемены (раздел 4, «Сколько заказов выдержит кухня»): python -m preorder.domain.capacity.

Отдельный режим, без базы и без find_slot: одинаковые корзины по одной приходят в одну и ту же минуту,
каждая получает самый ранний из шести интервалов перемены 12:10–12:35, где есть минуты повара, место
у стойки и ячейка, а кафе выбирается по правилу «Как можно скорее»: меньшая нагрузка L, при равенстве —
кафе по очереди. Кухня в начале пуста; счёт останавливается на первом заказе, который не помещается.
"""

from collections import Counter
from dataclasses import dataclass, field

from preorder.domain.planner import SLOT, WINDOW, Dish, Kitchen, plan_order

BREAK_SLOTS = range(12 * 60 + 10, 12 * 60 + 35 + 1, SLOT)    # интервалы выдачи 12:10 … 12:35

SANDWICH = Dish(0, 3, 3, 30)
TEA = Dish(1, 1, 1, 15)
CROISSANT = Dish(0, 0, 0, 60)
MORS = Dish(1, 0, 0, 60)


@dataclass
class CafeModel:
    name: str
    lanes: int                           # поваров на смене
    lane_cap: int                        # минут предзаказа на повара в окне
    quota: int | None                    # порций витрины под предзаказ; None — без квоты
    counter_cap: int = 6                 # пакетов на интервал выдачи
    shelf_cells: int = 30
    hold_min: int = 15
    busy: dict = field(default_factory=dict)          # дорожка -> закреплённые минуты
    counter: Counter = field(default_factory=Counter)  # интервал -> пакетов
    shelf: Counter = field(default_factory=Counter)    # интервал -> занятых ячеек
    orders: int = 0
    six_slots: int = 0                   # заказов, чья ячейка нужна в шести интервалах

    def try_order(self, dishes: list[Dish], T: int, now: int):
        """План к интервалу T и его нагрузка L или None: минуты повара, стойка, ячейка, квота."""
        if self.quota is not None and any(d.work == 0 for d in dishes) and self.orders + 1 > self.quota:
            return None                  # квота витрины: каждый заказ берёт по одному круассану и морсу
        if self.counter[T] + 1 > self.counter_cap:
            return None
        plan = plan_order(dishes, T, now, Kitchen(self.lanes, self.lane_cap, self.busy))
        if plan is None:
            return None
        cells = self.cell_slots(plan, T)
        if any(self.shelf[s] + 1 > self.shelf_cells for s in cells):
            return None
        return plan, cells, self.load(plan, T)

    def cell_slots(self, plan, T: int) -> range:
        """Интервалы с окна сборки до конца хранения T + 5 + hold_min."""
        assembly = next(seg.start for seg in plan if seg.kind == "assembly")
        return range(assembly - assembly % SLOT, T + SLOT + self.hold_min, SLOT)

    def load(self, plan, T: int) -> float:
        """L = max( max_w (U_w + a_w) / C_w , (S + b) / S_max )."""
        added = Counter(m - m % WINDOW for seg in plan for m in range(seg.start, seg.end))
        used = Counter(m - m % WINDOW for minutes in self.busy.values() for m in minutes)
        kitchen = max((used[w] + a) / (self.lanes * self.lane_cap) for w, a in added.items())
        return max(kitchen, (self.counter[T] + 1) / self.counter_cap)

    def take(self, plan, cells: range, T: int) -> None:
        for seg in plan:
            self.busy.setdefault(seg.lane, set()).update(range(seg.start, seg.end))
        self.counter[T] += 1
        for s in cells:
            self.shelf[s] += 1
        self.orders += 1
        self.six_slots += len(cells) > 5


def break_cafes(lane_cap: int = 4, shelf_cells: int = 30, quota: int | None = None) -> list[CafeModel]:
    """Два кафе тестовых данных: этаж 1 — два повара, этаж −1 — три."""
    return [CafeModel("этаж 1", 2, lane_cap, quota, shelf_cells=shelf_cells),
            CafeModel("этаж -1", 3, lane_cap, quota, shelf_cells=shelf_cells)]


def simulate(dishes: list[Dish], now: int, cafes: list[CafeModel]) -> list[CafeModel]:
    """Заказы по одному, пока очередной не поместится ни в одно кафе ни в один интервал перемены."""
    turn = 0                                         # чья очередь при равной нагрузке
    while True:
        for T in BREAK_SLOTS:                        # самый ранний интервал перемены
            options = [(cafe, option) for cafe in cafes if (option := cafe.try_order(dishes, T, now)) is not None]
            if options:
                break
        else:
            return cafes
        best = min(load for _, (_, _, load) in options)
        tied = [(cafe, option) for cafe, option in options if option[2] == best]
        cafe, (plan, cells, _) = tied[turn % len(tied)] if len(tied) > 1 else tied[0]
        if len(tied) > 1:
            turn += 1
        cafe.take(plan, cells, T)


def scenarios() -> list[tuple[str, list[CafeModel]]]:
    t = lambda h, m: h * 60 + m                     # noqa: E731
    return [
        ("«Сэндвич и чай», все оформили во время пары, в 11:30",
         simulate([SANDWICH, TEA], t(11, 30), break_cafes())),
        ("То же при 3 минутах предзаказа на повара (доля 0,6)",
         simulate([SANDWICH, TEA], t(11, 30), break_cafes(lane_cap=3))),
        ("«Сэндвич и чай», все оформили в начале перемены, в 12:10",
         simulate([SANDWICH, TEA], t(12, 10), break_cafes())),
        ("«Круассан и морс» с витрины, квота 15 на кафе",
         simulate([CROISSANT, MORS], t(11, 30), break_cafes(quota=15))),
        ("«Круассан и морс» с витрины без квоты",
         simulate([CROISSANT, MORS], t(11, 30), break_cafes())),
        ("«Круассан и морс» без квоты, 24 ячейки на кафе",
         simulate([CROISSANT, MORS], t(11, 30), break_cafes(shelf_cells=24))),
    ]


def main() -> None:
    print("Ёмкость большой перемены 12:10-12:40: шесть интервалов выдачи 12:10-12:35, кухня в начале пуста")
    print(f"{'Сценарий':<58} {'Заказов':>7} {'этаж 1':>7} {'этаж -1':>8} {'ячейка в 6 интервалах':>22}")
    for name, cafes in scenarios():
        total = sum(cafe.orders for cafe in cafes)
        six = sum(cafe.six_slots for cafe in cafes)
        print(f"{name:<58} {total:>7} {cafes[0].orders:>7} {cafes[1].orders:>8} {six:>22}")


if __name__ == "__main__":
    main()
