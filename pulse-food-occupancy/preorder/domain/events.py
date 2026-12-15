"""События заказа (шаг 6, полностью — шаг 10): order_events, outbox и NOTIFY в одной транзакции.

PostgreSQL доставляет NOTIFY только после коммита, поэтому экран не увидит событие, которого нет в базе.
В уведомление кладём только идентификаторы, номер заказа за день и статус: у NOTIFY лимит 8000 байт.
"""

import json
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session


def add_outbox(db: Session, kind: str, payload: dict, now: datetime) -> None:
    """Задача воркеру: push, чек, вызов банка. Транзакция не ждёт сети."""
    db.execute(
        text("""
            INSERT INTO outbox (kind, payload, created_at, next_try_at)
            VALUES (:kind, CAST(:payload AS jsonb), :now, :now)
        """),
        {"kind": kind, "payload": json.dumps(payload, ensure_ascii=False), "now": now},
    )


def write_event(db: Session, order, from_status: str | None, to_status: str, actor: str, now: datetime,
                push: str | None = None) -> None:
    """Переход статуса: запись в order_events, push в outbox (если нужен) и NOTIFY order_events.

    push — текст уведомления из раздела 11; заголовок и значок добавит Service Worker (шаг 10).
    """
    db.execute(
        text("""
            INSERT INTO order_events (order_id, from_status, to_status, actor, created_at)
            VALUES (:order_id, :from_status, :to_status, :actor, :now)
        """),
        {"order_id": order.id, "from_status": from_status, "to_status": to_status, "actor": actor, "now": now},
    )
    if push is not None:
        add_push(db, order, push, now)
    notify_screens(db, order, to_status)


def add_push(db: Session, order, push: str, now: datetime, **extra) -> None:
    """Уведомление студенту без смены статуса (возврат прошёл, банк отклонил возврат).

    extra — поля для Service Worker (шаг 10): title, body, tag, url, expires_at, close_tags. text — полный
    текст из раздела 11: его показывают приложение и SSE-баннер.
    """
    add_outbox(db, "push", {"user_id": order.user_id, "order_id": order.id, "text": push} | extra, now)
    # открытое приложение получает тот же текст по SSE сразу (баннер), push на экран блокировки — воркер
    banner = {"kind": "push", "user_id": order.user_id, "order_id": order.id, "text": push}
    db.execute(text("SELECT pg_notify('order_events', :payload)"), {"payload": json.dumps(banner, ensure_ascii=False)})


def log_action(db: Session, order, action: str, actor: str, now: datetime) -> None:
    """Действие без смены статуса — в тот же журнал: кто нажал «Отложил», «Нет в наличии», сменил ячейку."""
    db.execute(
        text("""
            INSERT INTO order_events (order_id, from_status, to_status, actor, action, created_at)
            VALUES (:order_id, :status, :status, :actor, :action, :now)
        """),
        {"order_id": order.id, "status": order.status, "actor": actor, "action": action, "now": now},
    )


def notify_screens(db: Session, order, status: str) -> None:
    """NOTIFY order_events: экраны студента и кафе перечитают заказ. Уходит вместе с коммитом."""
    payload = {"kind": "order", "order_id": order.id, "user_id": order.user_id, "cafe_id": order.cafe_id,
               "number": order.number, "status": status}
    db.execute(text("SELECT pg_notify('order_events', :payload)"), {"payload": json.dumps(payload)})


def deliverable(payload: dict, now: datetime) -> bool:
    """Push со сроком (приглашение «до 12:25») после срока не отправляется; без срока — всегда (шаг 10)."""
    expires_at = payload.get("expires_at")
    return expires_at is None or now < datetime.fromisoformat(expires_at)
