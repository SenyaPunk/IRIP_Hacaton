"""Длинная очередь у кассы (шаг 11): гистерезис отметки, свежесть очереди и лимит дорожки — без базы."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from preorder.config import Settings
from preorder.domain.days import lane_cap
from preorder.domain.occupancy import api_modules, crowded, next_queue_busy, queue_fresh

S = Settings(database_url="postgresql+psycopg://x/y", jwt_secret="x", code_secret="x", demo_mode=True)
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


def test_queue_flag_has_hysteresis():
    assert next_queue_busy(False, 11, True, S) is True          # больше 10 — длинная очередь
    assert next_queue_busy(False, 10, True, S) is False         # ровно 10 — ещё нет
    assert next_queue_busy(True, 8, True, S) is True            # между порогами — как было
    assert next_queue_busy(False, 8, True, S) is False
    assert next_queue_busy(True, 6, True, S) is True            # ровно 6 — ещё длинная
    assert next_queue_busy(True, 5, True, S) is False           # меньше 6 — обычная
    assert next_queue_busy(True, None, True, S) is True         # в замере нет очереди — без изменений
    assert next_queue_busy(True, 12, False, S) is False         # очередь давно не видна — обычный лимит


def test_queue_is_fresh_for_45_real_seconds():
    assert queue_fresh(SimpleNamespace(queue_seen_at=NOW - timedelta(seconds=45)), NOW) is True
    assert queue_fresh(SimpleNamespace(queue_seen_at=NOW - timedelta(seconds=46)), NOW) is False
    assert queue_fresh(SimpleNamespace(queue_seen_at=None), NOW) is False


def test_lane_cap_goes_down_by_one_minute_but_not_below_one():
    assert (lane_cap(0.8, False), lane_cap(0.8, True)) == (4, 3)
    assert (lane_cap(0.6, False), lane_cap(0.6, True)) == (3, 2)   # плов на 6 минут при лимите 2 — не помещается
    assert (lane_cap(0.2, False), lane_cap(0.2, True)) == (1, 1)


def test_module_keys_and_crowded_hall():
    keys = Settings(database_url="postgresql+psycopg://x/y", jwt_secret="x", code_secret="x", demo_mode=True,
                    occupancy_api_keys="cameras:k1, backup:k2,broken")
    assert api_modules(keys) == {"k1": "cameras", "k2": "backup"}
    assert crowded(0.05) is True and crowded(0.10) is False and crowded(None) is False
