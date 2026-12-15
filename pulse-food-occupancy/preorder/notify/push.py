"""Push на экран блокировки (шаг 10, раздел 11): интерфейс PushChannel, его реализация Web Push и отправка
записей outbox воркером.

Воркер отправляет уведомления не напрямую, а через PushChannel — как оплату через PaymentProvider. В MVP это
WebPushChannel (pywebpush, ключи VAPID), в пилоте добавится канал «Пульса»: во встроенном окне Web Push не
работает. Открытое приложение получает тот же текст по SSE сразу, поэтому push — для закрытого экрана.

Срок доставки (TTL) считается заново при каждой попытке: если сообщение пролежало минуту, из пяти минут
остаётся четыре. В демо срок делится на скорость часов: push-сервис живёт в настоящем времени. Просроченное
(приглашение «до 12:25» в 12:27) не отправляется вовсе. Ошибка — повтор через 10 секунд, 30 секунд и 2 минуты,
затем запись помечается для администратора (last_error начинается с «failed:»).
"""

import json
import logging
from datetime import datetime, timedelta
from typing import Protocol
from urllib.parse import urlsplit

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from preorder.clock import real_now
from preorder.config import Settings
from preorder.domain.events import deliverable

log = logging.getLogger("push")

DEFAULT_TTL = 600                               # push без срока: 10 минут на доставку
RETRIES = (timedelta(seconds=10), timedelta(seconds=30), timedelta(minutes=2))
BATCH = 20
SEND_TIMEOUT = 10                               # секунд на один запрос к push-сервису



def push_endpoint_allowed(endpoint: str, hosts: str) -> bool:
    """Подписка указывает на сервер уведомлений браузера: https, порт 443, без логина в адресе, хост из списка."""
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    host = (url.hostname or "").lower()
    if url.scheme != "https" or url.username or url.password or port not in (None, 443) or not host:
        return False
    for allowed in (h.strip().lower() for h in hosts.split(",") if h.strip()):
        if host == allowed or (allowed.startswith("*.") and host.endswith(allowed[1:])):
            return True
    return False

class PushFailed(Exception):
    """Временная ошибка push-сервиса: outbox повторит позже."""


class PushChannel(Protocol):
    def send(self, user_id: int, payload: dict, now: datetime, clock_speed: float) -> int:
        """Отправить уведомление на все подписки студента; вернуть число отправленных."""


def push_ttl(payload: dict, now: datetime, clock_speed: float = 1) -> int:
    """TTL по RFC 8030: сколько секунд push-сервис может хранить сообщение. Считается при каждой отправке."""
    if not payload.get("expires_at"):
        return DEFAULT_TTL
    demo_seconds = (datetime.fromisoformat(payload["expires_at"]) - now).total_seconds()
    return int(demo_seconds / clock_speed)      # push-сервис живёт в настоящем времени, срок — в демо


def push_body(payload: dict, ttl: int) -> dict:
    """Формат один у сервера и Service Worker: {title, body, url, tag, expires_at, expires_real, close_tags}."""
    body = {
        "title": payload.get("title") or "Питание",
        "body": payload.get("body") or payload["text"],
        "url": payload.get("url") or f"/food/orders/{payload['order_id']}",
        "tag": payload.get("tag") or f"order-{payload['order_id']}",
        "close_tags": payload.get("close_tags", []),
    }
    if payload.get("expires_at"):               # Service Worker сверяет срок с настоящими часами телефона
        body["expires_at"] = payload["expires_at"]
        body["expires_real"] = (real_now() + timedelta(seconds=ttl)).isoformat()
    return body


class WebPushChannel:
    """Web Push через pywebpush. Подписка с ответом 404 или 410 больше не действует — удаляем её."""

    def __init__(self, engine: Engine, settings: Settings):
        self.engine = engine
        self.private_key = settings.vapid_private_key
        self.subject = settings.vapid_subject or "mailto:team@example.com"
        self.hosts = settings.push_service_hosts

    @property
    def enabled(self) -> bool:
        return bool(self.private_key)

    def send(self, user_id: int, payload: dict, now: datetime, clock_speed: float) -> int:
        if not self.enabled:
            return 0
        from pywebpush import WebPushException, webpush
        ttl = push_ttl(payload, now, clock_speed)
        if ttl <= 0:
            return 0                            # срок прошёл — не отправляем
        data = json.dumps(push_body(payload, ttl), ensure_ascii=False)
        with self.engine.connect() as connection:
            subscriptions = connection.execute(
                text("SELECT id, endpoint, keys FROM push_subscriptions WHERE user_id = :id ORDER BY id"),
                {"id": user_id},
            ).all()
        sent, failure = 0, None
        for sub in subscriptions:
            if not push_endpoint_allowed(sub.endpoint, self.hosts):
                self.forget(sub.id)             # адрес не сервера уведомлений: запрос туда не отправляем
                continue
            try:
                webpush(subscription_info={"endpoint": sub.endpoint, "keys": sub.keys}, data=data,
                        vapid_private_key=self.private_key, vapid_claims={"sub": self.subject},
                        ttl=ttl, headers={"Urgency": "high"}, timeout=SEND_TIMEOUT)
                sent += 1
            except WebPushException as error:
                status = error.response.status_code if error.response is not None else None
                if status in (404, 410):
                    self.forget(sub.id)         # подписка больше не действует
                else:
                    failure = f"{status}: {error.message}"
            except Exception as error:  # noqa: BLE001 — сеть, таймаут: outbox повторит
                failure = str(error)
        if failure is not None and sent == 0:
            raise PushFailed(failure)
        return sent

    def forget(self, subscription_id: int) -> None:
        with self.engine.begin() as connection:
            connection.execute(text("DELETE FROM push_subscriptions WHERE id = :id"), {"id": subscription_id})


def send_pushes(engine: Engine, channel: PushChannel, now: datetime, clock_speed: float = 1) -> int:
    """Записи push из outbox, чей срок попытки наступил. Возвращает число обработанных."""
    with Session(engine) as db:
        due = db.execute(
            text("""
                SELECT id, payload, attempts FROM outbox
                 WHERE kind = 'push' AND done_at IS NULL AND next_try_at <= :now
                 ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED
            """),
            {"now": now, "batch": BATCH},
        ).all()
        for row in due:
            send_one(db, channel, row, now, clock_speed)
        db.commit()
    return len(due)


def send_one(db: Session, channel: PushChannel, row, now: datetime, clock_speed: float) -> None:
    if not deliverable(row.payload, now):
        finish(db, row.id, now, "expired")      # приглашение «до 12:25» после 12:25 не отправляется
        return
    try:
        channel.send(row.payload["user_id"], row.payload, now, clock_speed)
    except PushFailed as error:
        attempts = row.attempts + 1
        if attempts > len(RETRIES):
            finish(db, row.id, now, f"failed: {error}", attempts)
            log.warning("Push %s не доставлен после %s попыток: %s", row.id, attempts, error)
        else:
            db.execute(
                text("UPDATE outbox SET attempts = :n, next_try_at = :next, last_error = :error WHERE id = :id"),
                {"n": attempts, "next": now + RETRIES[attempts - 1], "error": str(error)[:500], "id": row.id},
            )
        return
    finish(db, row.id, now, None, row.attempts + 1)


def finish(db: Session, outbox_id: int, now: datetime, error: str | None, attempts: int | None = None) -> None:
    db.execute(
        text("UPDATE outbox SET done_at = :now, last_error = :error, attempts = coalesce(:n, attempts) WHERE id = :id"),
        {"now": now, "error": None if error is None else error[:500], "n": attempts, "id": outbox_id},
    )
