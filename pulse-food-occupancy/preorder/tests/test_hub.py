"""Хаб событий (шаг 10): события расходятся по фильтрам, broadcast — всем, а экран, который не успевает,
получает одно resync вместо сотни старых событий."""

import asyncio

from preorder.events.hub import QUEUE_SIZE, Hub


def drain(queue: asyncio.Queue) -> list[dict]:
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


def test_events_go_by_filter_and_broadcast_reaches_everyone():
    async def scenario():
        hub = Hub()
        student = hub.subscribe(user_id=7)
        kitchen = hub.subscribe(kind="order", cafe_id="floor-1")
        other = hub.subscribe(kind="order", cafe_id="floor-minus-1")
        order = {"kind": "order", "order_id": 1, "user_id": 7, "cafe_id": "floor-1", "number": 1, "status": "ready"}
        banner = {"kind": "push", "user_id": 7, "order_id": 1, "text": "Заказ № 1 готов"}
        tick = {"kind": "clock", "broadcast": True, "server_now": "2026-12-14T12:00:00+03:00", "clock_speed": 10}
        for event in (order, banner, tick):
            hub.publish(event)
        assert drain(student) == [order, banner, tick]
        assert drain(kitchen) == [order, tick]          # текст push студенту кухне не уходит
        assert drain(other) == [tick]
        hub.unsubscribe(student)
        hub.publish(order)
        assert drain(student) == []

    asyncio.run(scenario())


def test_slow_screen_gets_one_resync_instead_of_old_events():
    async def scenario():
        hub = Hub()
        slow = hub.subscribe(cafe_id="floor-1")
        for number in range(1, QUEUE_SIZE + 50):
            hub.publish({"kind": "order", "cafe_id": "floor-1", "number": number, "status": "paid"})
        events = drain(slow)
        assert events[0] == {"kind": "resync"}
        assert len(events) < QUEUE_SIZE                  # после resync — только свежие события
        assert events[-1]["number"] == QUEUE_SIZE + 49

    asyncio.run(scenario())


def test_reconnect_sends_resync_to_everyone():
    async def scenario():
        hub = Hub()
        first, second = hub.subscribe(user_id=1), hub.subscribe(cafe_id="floor-1")
        hub.resync_all()
        assert drain(first) == drain(second) == [{"kind": "resync"}]

    asyncio.run(scenario())
