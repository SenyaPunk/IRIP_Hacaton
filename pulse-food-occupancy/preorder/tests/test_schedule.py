"""Расписание корзины использует те же ограничения и данные, что и выбор времени."""

from datetime import datetime, timedelta
from unittest.mock import Mock

from preorder.clock import MSK
from preorder.domain import slots


def test_impossible_batch_skips_search_even_when_earlier_minutes_are_free(monkeypatch):
    now = datetime(2026, 12, 14, 11, 0, tzinfo=MSK)
    start = slots.to_min(now)
    cafe = slots.SlotCafe("a", True, 30, 0, 4, now + timedelta(hours=5))
    lines = [slots.CartLine("tea", 20, 1, 1, 15)]
    # Всего времени достаточно, но две дорожки не успеют приготовить все порции перед самой выдачей.
    windows = {start + m: (2, 4) for m in range(0, 300, 5)}
    counters = {t: slots.PickupSlot(t, 6, 0, 0) for t in windows}
    monkeypatch.setattr(slots, "load_kitchen_day", Mock(return_value=slots.KitchenDay(windows, {})))
    monkeypatch.setattr(slots, "load_slots", Mock(return_value=counters))
    monkeypatch.setattr(slots, "count_to_remove", Mock(return_value=0))
    search = Mock(wraps=slots.plan_order)
    monkeypatch.setattr(slots, "plan_order", search)
    available = set()
    assert slots.find_slot(None, lines, cafe, "asap", None, now, available=available) is None
    assert not available
    search.assert_not_called()

    # На следующей смене выходит ещё один повар. Та же корзина помещается.
    windows.update({t: (3, 4) for t in windows if t >= start + 30})
    assert slots.find_slot(None, lines, cafe, "asap", None, now, available=available)
    assert available and min(available) > now + timedelta(minutes=30)


def test_schedule_reuses_kitchen_and_respects_counter_shelf_and_pickup_mode(monkeypatch):
    now = datetime(2026, 12, 14, 11, 0, tzinfo=MSK)
    start = slots.to_min(now)
    cafe = slots.SlotCafe("a", True, 1, 0, 3, now + timedelta(minutes=45))
    lines = [slots.CartLine("tea", 1, 0, 0, 30)]
    kitchen = slots.KitchenDay({start + m: (1, 5) for m in range(0, 45, 5)}, {})
    counters = {start + m: slots.PickupSlot(m, 1, int(m == 15), int(m == 25)) for m in range(0, 45, 5)}
    for name, result in (("load_kitchen_day", kitchen), ("load_slots", counters), ("count_to_remove", 0)):
        monkeypatch.setattr(slots, name, Mock(return_value=result))

    def at(m):
        return now + timedelta(minutes=m)

    available = set()
    best = slots.find_slot(None, lines, cafe, "scheduled", at(15), now, available=available)
    assert best.pickup_from == at(20)
    assert at(10) in available and at(15) not in available and at(25) not in available
    assert at(40) in available and at(45) not in available
    for reader in (slots.load_kitchen_day, slots.load_slots, slots.count_to_remove):
        reader.assert_called_once()

    # Без расписания та же рекомендация. В зале не нужна ячейка для хранения.
    assert slots.find_slot(None, lines, cafe, "scheduled", at(15), now) == best
    slots.find_slot(None, lines, cafe, "asap", None, now, dine_in=True, available=available)
    assert at(25) in available and at(15) not in available

    # При наличии свободного времени только раньше запрошенного не навязываем его студенту.
    counters[start + 40] = slots.PickupSlot(40, 1, 1, 0)
    earlier = set()
    assert slots.find_slot(None, lines, cafe, "scheduled", at(40), now, available=earlier) is None
    assert at(35) in earlier and at(40) not in earlier
