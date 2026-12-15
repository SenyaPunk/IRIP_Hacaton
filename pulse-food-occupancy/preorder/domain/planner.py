"""Планировщик минут повара (раздел 4, шаг 5): без базы и сети.

Время внутри — целые минуты от полуночи: 12:30 = 750; перевод в datetime — только на входе и выходе
(app/domain/slots.py). Код перенесён из плана без изменений: он проверен и даёт все ответы из таблицы тестов.
"""

from dataclasses import dataclass, field

WINDOW = 5                      # длина окна кухни, минут
SLOT = 5                        # длина интервала выдачи, минут

@dataclass(frozen=True)
class Dish:
    index: int                  # номер порции в заказе
    work: int                   # минуты повара; 0 — готовое с витрины
    lead: int                   # минуты до готового блюда, lead >= work
    hold: int                   # допустимое ожидание: сколько готовое блюдо может ждать до конца интервала выдачи

@dataclass(frozen=True)
class Segment:
    lane: int
    start: int
    end: int
    kind: str                   # 'dish' | 'assembly'
    dish: int | None

@dataclass
class Kitchen:
    lanes: int                  # поваров на смене
    lane_cap: int               # минут предзаказа на дорожку в окне
    busy: dict                  # дорожка -> множество занятых минут
    cap_at: dict = field(default_factory=dict)  # (дорожка, начало окна) -> свой лимит; 0 = повара нет

def fits(kitchen, used, lane, start, length):
    """Минуты свободны, и в каждом окне дорожки после добавления не больше лимита."""
    if any(m in used[lane] for m in range(start, start + length)):
        return False
    add = {}                                       # сколько минут добавим в каждое окно
    for m in range(start, start + length):
        add[m - m % WINDOW] = add.get(m - m % WINDOW, 0) + 1
    for w, extra in add.items():
        load = sum(1 for m in used[lane] if w <= m < w + WINDOW)
        if load + extra > kitchen.cap_at.get((lane, w), kitchen.lane_cap):
            return False
    return True

def starts(d, a_start, T, now, pay_min):
    """Старты блюда от самого позднего к самому раннему: к сборке готово, ждёт не дольше hold."""
    return range(a_start - d.lead, max(now + pay_min, T + SLOT - d.lead - d.hold) - 1, -1)

def plan_order(dishes, T, now, kitchen, assembly_by_cook=True, horizon=20, pay_min=2, budget=20000):
    """План заказа к выдаче в интервал [T, T + SLOT) или None, если плана нет."""
    if not assembly_by_cook:
        raise NotImplementedError("сборка кассиром - этап «Пилот», раздел 4")
    plan = greedy_plan(dishes, T, now, kitchen, horizon, pay_min)
    if plan is None:                               # жадный проход может ошибиться — перебираем с возвратом
        plan = search_plan(dishes, T, now, kitchen, horizon, pay_min, budget)
    return plan

def greedy_plan(dishes, T, now, kitchen, horizon, pay_min):
    earliest = max(now + pay_min, T - horizon)     # сборка: пакет ждёт выдачи не дольше horizon
    used = {lane: set(kitchen.busy.get(lane, ())) for lane in range(kitchen.lanes)}
    plan = []

    def place(start, length, kind, dish):
        for lane in range(kitchen.lanes):
            if fits(kitchen, used, lane, start, length):
                used[lane].update(range(start, start + length))
                plan.append(Segment(lane, start, start + length, kind, dish))
                return True
        return False

    # сборка — последняя свободная минута перед интервалом; в MVP собирает повар
    a_start = next((s for s in range(T - 1, earliest - 1, -1) if place(s, 1, "assembly", None)), None)
    if a_start is None:
        return None
    # блюда: витрина минут повара не тратит; остальные — сначала те, кому стартовать раньше всех,
    # и для каждого самый поздний старт, при котором оно ждёт не дольше hold
    for d in sorted((d for d in dishes if d.work > 0), key=lambda d: a_start - d.lead):
        if not any(place(s, d.work, "dish", d.index) for s in starts(d, a_start, T, now, pay_min)):
            return None
    return plan

def search_plan(dishes, T, now, kitchen, horizon, pay_min, budget):
    """Перебор с возвратом по тем же правилам; budget — предел шагов, чтобы ответ не задерживался."""
    earliest = max(now + pay_min, T - horizon)
    cooked = [d for d in dishes if d.work > 0]
    steps = 0
    for a_start in range(T - 1, earliest - 1, -1):          # сборка: от поздней минуты к ранней
        for a_lane in range(kitchen.lanes):
            used = {lane: set(kitchen.busy.get(lane, ())) for lane in range(kitchen.lanes)}
            if not fits(kitchen, used, a_lane, a_start, 1):
                continue
            used[a_lane].add(a_start)
            options = {d.index: [(lane, s) for s in starts(d, a_start, T, now, pay_min)
                                 for lane in range(kitchen.lanes)] for d in cooked}
            kind = lambda d: (d.work, d.lead, d.hold)
            order = sorted(cooked, key=lambda d: (len(options[d.index]), kind(d)))   # меньше выбора — раньше
            chosen = []

            def dfs(i, first=0):
                nonlocal steps
                if i == len(order):
                    return True
                d = order[i]
                for pos in range(first, len(options[d.index])):
                    lane, s = options[d.index][pos]
                    steps += 1
                    if steps > budget:
                        return False
                    if fits(kitchen, used, lane, s, d.work):
                        used[lane].update(range(s, s + d.work))
                        chosen.append(Segment(lane, s, s + d.work, "dish", d.index))
                        same = i + 1 < len(order) and kind(order[i + 1]) == kind(d)
                        if dfs(i + 1, pos + 1 if same else 0):    # одинаковые блюда не переставляем
                            return True
                        used[lane].difference_update(range(s, s + d.work))
                        chosen.pop()
                return False

            if dfs(0):
                return [Segment(a_lane, a_start, a_start + 1, "assembly", None)] + chosen
            if steps > budget:
                return None                              # бюджет исчерпан: честный отказ
    return None

def pay_deadline(created, plan):
    """Срок оплаты: 5 минут или первая закреплённая минута — что раньше."""
    return min(created + 5, min(seg.start for seg in plan))
