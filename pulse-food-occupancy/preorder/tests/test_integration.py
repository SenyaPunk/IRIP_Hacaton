"""Переносимость и изоляция при встраивании в общий сервис без подключения к СУБД."""

import asyncio
from datetime import datetime

import httpx
import pytest
from fastapi import FastAPI

from preorder import clock
from preorder.demo.clock import ensure_business_hours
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
    assert "pizza" in by_campus["v78"] and "pizza" not in by_campus["s20"]
    assert "coffee" in by_campus["s20"] and "apple-puff" in by_campus["mp1"]
    assert "plov" not in by_campus["mp1"]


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


@pytest.mark.parametrize("hour,has_orders,day", [(2, False, 14), (22, True, 15), (22, False, 14)])
def test_after_hours_demo_does_not_rewind_existing_orders(monkeypatch, hour, has_orders, day):
    now = datetime(2026, 12, 14, hour, tzinfo=clock.MSK)
    anchors = []
    monkeypatch.setattr("preorder.demo.clock.set_demo_clock", lambda db, at, speed: anchors.append((at, speed)))

    class FakeSession:
        def scalar(self, query):
            return has_orders

    assert ensure_business_hours(FakeSession(), now).day == day
    assert anchors == [(datetime(2026, 12, day, 11, 30, tzinfo=clock.MSK), 1)]
    assert ensure_business_hours(FakeSession(), now.replace(hour=10)) == now.date()
    assert len(anchors) == 1
