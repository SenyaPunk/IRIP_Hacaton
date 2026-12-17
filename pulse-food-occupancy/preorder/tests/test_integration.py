"""Переносимость и изоляция при встраивании в общий сервис без подключения к СУБД."""

import asyncio
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from preorder import clock
from preorder.domain.cafes import next_opening
from preorder.domain.pickup import check_issuable
from preorder.domain.shelves import ready_body
from preorder.errors import AppError
from preorder.integration import _settings
from preorder.main import create_app
from preorder.seed import CAMPUS_CANTEENS, campus_menu

DSN = "postgresql://localhost/preorder_test"


def test_restarts_keep_keys_and_campuses_cannot_share_tickets(tmp_path):
    one = _settings(DSN, tmp_path, "v78")
    two = _settings(DSN, tmp_path, "s20")
    again = _settings(DSN, tmp_path, "v78")
    assert (one.jwt_secret, one.code_secret) == (again.jwt_secret, again.code_secret)
    assert len({one.jwt_secret, one.code_secret, two.jwt_secret, two.code_secret}) == 4
    assert one.database_url.startswith("postgresql+psycopg://")
    with pytest.raises(ValueError):
        _settings(DSN, tmp_path, "../unknown")


def test_service_menu_only_routes_to_existing_counters():
    by_campus = {}
    for campus, counters in CAMPUS_CANTEENS.items():
        by_campus[campus] = set()
        for dish, _, targets, *_ in campus_menu(campus):
            assert targets and set(targets).issubset(counters)
            assert dish not in by_campus[campus]
            by_campus[campus].add(dish)
    assert "uf-pizza-pepperoni" in by_campus["v78"] and "uf-pizza-pepperoni" not in by_campus["s20"]
    assert "coffee" in by_campus["s20"] and "apple-puff" in by_campus["mp1"]
    assert "plov" not in by_campus["mp1"]


@pytest.mark.parametrize("point_id, floor, letter, location", [
    ("unik", 1, "А", "1"),
    ("unik", -1, "Б", "-1"),
    ("panda", 1, "В", "1, стойка В"),
    ("s20", -1, "Б", "-1, стойка Б"),
])
def test_pickup_location_in_notification_and_scan(point_id, floor, letter, location):
    start = datetime(2026, 12, 16, 12, 30, tzinfo=clock.MSK)
    order = SimpleNamespace(cafe_id="source", point_id=point_id, floor=floor, counter_label=letter,
                            pickup_from=start, pickup_to=start + timedelta(minutes=5))
    assert ready_body(order) == f"Время выдачи - 12:30-12:35, этаж {location}"
    with pytest.raises(AppError) as error:
        check_issuable(order, None, "different")
    assert error.value.code == "wrong_cafe"
    assert error.value.message == f"Заказ ждёт на этаже {location}"


def test_overlapping_requests_use_clocks_of_own_campus(tmp_path, monkeypatch):
    # Запросы к трём экземплярам проходят через настоящий ASGI middleware,
    # в том числе через пул потоков FastAPI. Соединения к PostgreSQL не открываем.
    app = FastAPI()
    campuses = list(CAMPUS_CANTEENS)

    async def current_time():
        first = clock.now().hour
        await asyncio.sleep(0)
        return first, await asyncio.to_thread(lambda: clock.now().hour)

    def sync_time():
        return clock.now().hour

    real = clock.real_now()
    for hour, campus in enumerate(campuses, 9):
        moment = datetime(2026, 12, 14, hour, tzinfo=clock.MSK)
        monkeypatch.setattr(clock, "demo_state_loader", lambda engine, m=moment: lambda: (real, m, 1))
        api = create_app(_settings(DSN, tmp_path, campus))
        api.get("/time")(current_time)
        api.get("/sync")(sync_time)
        app.mount("/" + campus, api)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            results = await asyncio.gather(*(client.get(f"/{k}/time") for k in campuses))
            assert [r.json() for r in results] == [[9, 9], [10, 10], [11, 11]]
            results = await asyncio.gather(*(client.get(f"/{k}/sync") for k in campuses))
            assert [r.json() for r in results] == [9, 10, 11]

    asyncio.run(check())


def test_pilot_clock_ignores_saved_demo_time(tmp_path, monkeypatch):
    def unexpected_demo_loader(engine):
        pytest.fail("Запуск пилота не должен читать часы демо")

    monkeypatch.setattr(clock, "demo_state_loader", unexpected_demo_loader)
    service = create_app(_settings(DSN, tmp_path, "v78"), allow_demo_clock=False)
    before = clock.real_now()
    moment = service.state.clock.now()
    assert before <= moment <= clock.real_now()
    assert moment.utcoffset() == timedelta(hours=3)
    assert service.state.clock.speed() == 1


@pytest.mark.parametrize("moment,weekday,day", [
    ("2026-12-13T21:05:00+00:00", 1, 14),  # в Москве уже понедельник
    ("2026-12-14T08:00:00+03:00", 1, 21),  # следующее открытие в тот же день недели
    ("2026-12-18T21:00:00+03:00", 1, 21),  # после закрытия в пятницу
])
def test_next_opening_uses_moscow_weekday(moment, weekday, day):
    start = next_opening(datetime.fromisoformat(moment), weekday, time(8))
    assert start == datetime(2026, 12, day, 8, tzinfo=clock.MSK)
