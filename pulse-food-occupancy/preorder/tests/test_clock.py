"""Единые часы: обычное время и ускоренное время демо (шаг 2)."""

from datetime import UTC, datetime, time, timedelta

from preorder.clock import MSK, Clock


class FakeRealTime:
    """Настоящее время под управлением теста: без sleep, «за секунду до срока» — точно."""

    def __init__(self, start: datetime):
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs) -> None:
        self.value += timedelta(**kwargs)


REAL_START = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)


def test_operator_clock_follows_today_in_moscow_and_expires_in_one_real_hour():
    real = FakeRealTime(datetime(2026, 12, 13, 21, 5, tzinfo=UTC))
    clock = Clock(lambda: None, real_now=real)
    other = Clock(lambda: None, real_now=real)
    clock.set_temporary(time(12, 15))
    assert clock.now() == datetime(2026, 12, 14, 12, 15, tzinfo=MSK)
    assert clock.speed() == 1
    assert other.now() == real()
    assert clock.temporary_until() == real() + timedelta(hours=1)
    real.advance(minutes=59)
    assert clock.now() == datetime(2026, 12, 14, 13, 14, tzinfo=MSK)
    real.advance(minutes=1)
    assert clock.now() == real() and clock.temporary_until() is None
    clock.set_temporary(time(8))
    clock.set_temporary(None)
    assert clock.now() == real() and clock.temporary_until() is None


def test_speed_x10_moves_one_minute_in_six_real_seconds():
    real = FakeRealTime(REAL_START)
    demo_start = datetime(2026, 12, 14, 11, 55, tzinfo=MSK)
    clock = Clock(lambda: (REAL_START, demo_start, 10), real_now=real)

    before = clock.now()
    real.advance(seconds=6)

    assert clock.now() - before == timedelta(minutes=1)


def test_demo_clock_starts_from_anchor_and_speaks_moscow_time():
    real = FakeRealTime(REAL_START)
    demo_start = datetime(2026, 12, 14, 11, 55, tzinfo=MSK)
    clock = Clock(lambda: (REAL_START, demo_start, 2), real_now=real)

    real.advance(seconds=30)

    assert clock.now() == datetime(2026, 12, 14, 11, 56, tzinfo=MSK)
    assert clock.now().utcoffset() == timedelta(hours=3)
    assert clock.speed() == 2


def test_without_demo_state_clock_is_real_time_in_moscow():
    real = FakeRealTime(REAL_START)
    clock = Clock(lambda: None, real_now=real)

    assert clock.now() == REAL_START
    assert clock.now().utcoffset() == timedelta(hours=3)
    assert clock.speed() == 1


def test_invalidate_rereads_state_at_once():
    """NOTIFY demo_clock: процесс не ждёт 2 секунды, а сразу перечитывает часы."""
    real = FakeRealTime(REAL_START)
    states = [None]
    clock = Clock(lambda: states[0], real_now=real)
    assert clock.now() == REAL_START

    demo_start = datetime(2026, 12, 14, 12, 21, tzinfo=MSK)
    states[0] = (REAL_START, demo_start, 1)
    clock.invalidate()

    assert clock.now() == demo_start
