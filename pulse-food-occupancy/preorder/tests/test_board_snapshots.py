"""Снимок табло один на кафе (аудит безопасности): табло открыто без входа, и сотня открытых вкладок
не должна давать сотню запросов к базе на каждое событие."""

import asyncio
import time

from preorder.api.streams import BoardSnapshots
from preorder.events.hub import Hub

ORDER_READY = {"kind": "order", "cafe_id": "floor-1", "number": 1, "status": "ready"}


def test_many_boards_share_one_snapshot_until_next_event():
    async def scenario():
        hub, calls = Hub(), []

        def load(cafe_id):
            calls.append(cafe_id)
            time.sleep(0.05)                    # пока идёт запрос к базе, остальные табло ждут его, а не шлют свои
            return {"cafe": cafe_id, "version": len(calls)}

        boards = BoardSnapshots(hub, load)
        first = await asyncio.gather(*(boards.get("floor-1") for _ in range(100)))
        assert calls == ["floor-1"] and all(s == {"cafe": "floor-1", "version": 1} for s in first)
        hub.publish(ORDER_READY)
        after = await asyncio.gather(*(boards.get("floor-1") for _ in range(100)))
        assert len(calls) == 2 and all(s["version"] == 2 for s in after)     # после события — новый снимок
        await boards.get("floor-minus-1")
        assert calls[-1] == "floor-minus-1"     # у другого кафе свой снимок

    asyncio.run(scenario())


def test_event_during_query_makes_snapshot_stale():
    """Событие пришло, пока снимок считался: следующее табло считает заново, а не берёт снимок без события."""
    async def scenario():
        hub, calls = Hub(), []

        def load(cafe_id):
            calls.append(cafe_id)
            if len(calls) == 1:
                hub.publish(ORDER_READY)        # заказ стал готов посреди запроса
            return {"version": len(calls)}

        boards = BoardSnapshots(hub, load)
        assert (await boards.get("floor-1"))["version"] == 1
        assert (await boards.get("floor-1"))["version"] == 2

    asyncio.run(scenario())


def test_snapshot_expires_after_a_second_without_events():
    async def scenario():
        hub, calls, now = Hub(), [], [100.0]
        boards = BoardSnapshots(hub, lambda cafe_id: calls.append(cafe_id) or {"n": len(calls)}, timer=lambda: now[0])
        await boards.get("floor-1")
        now[0] += 0.9
        await boards.get("floor-1")
        assert len(calls) == 1
        now[0] += 0.2                           # прошла секунда: приглашение могло истечь без всяких событий
        await boards.get("floor-1")
        assert len(calls) == 2

    asyncio.run(scenario())
