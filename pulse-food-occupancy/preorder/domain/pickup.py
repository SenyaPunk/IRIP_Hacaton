"""Выдача у стойки (шаг 9, раздел 7): скан по QR или по номеру с 6-значным кодом, однократная выдача,
повторный показ исходного кода студенту и список стойки.

Выдать заказ можно только по коду: QR (хеш токена) или номер заказа вместе с 6-значным кодом (HMAC).
Неверные коды считаются по заказу и по терминалу (pickup_attempts) в отдельной короткой транзакции:
счётчик ошибок фиксируется, даже когда сам запрос отвечает ошибкой. Выдача — одна транзакция со строки
заказа: второй одновременный «Выдать» ждёт её и получает 409 already_issued.
"""

import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta

from cryptography.fernet import InvalidToken
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.cafes import pickup_floor
from preorder.domain.events import write_event
from preorder.domain.locks import lock_order
from preorder.domain.orders import FINISHED, clear_halal_marks
from preorder.domain.tokens import code_hmac, normalize_code, sha256
from preorder.errors import AppError
from preorder.idempotency import unseal

ORDER_ATTEMPTS = 5                      # ошибок к одному заказу — и ручной ввод для него закрыт
ORDER_LOCK = timedelta(minutes=5)
TERMINAL_ATTEMPTS = 10                  # ошибок за 5 минут на одном терминале — и ручной ввод на нём ждёт минуту
TERMINAL_WINDOW = timedelta(minutes=5)
TERMINAL_WAIT = timedelta(minutes=1)
FRESH = {"tea-black": "налейте свежий"}     # пример плана (шаг 9, п. 7)
STALE_CHECK = "проверьте, можно ли отдать"   # переделать или отдать как есть — правило кафе (раздел 20)


@dataclass(frozen=True)
class Code:
    """Что отсканировал или ввёл кассир."""

    qr: str | None = None
    number: int | None = None
    short_code: str | None = None


def hhmm(moment: datetime) -> str:
    return f"{moment.astimezone(MSK):%H:%M}"


def bags_text(bags: int) -> str:
    return f"{bags} пакет" if bags == 1 else f"{bags} пакета"


# --- код ------------------------------------------------------------------------------------------------------------


def find_token(db: Session, engine: Engine, code_secret: str, cafe_id: str, cashier_id: int, code: Code,
               now: datetime):
    """Строка токена по QR или по номеру и коду. Ручной ввод сначала проходит счётчики ошибок."""
    if code.qr is not None:
        token = db.execute(text("SELECT * FROM pickup_tokens WHERE token_hash = :h"),
                           {"h": sha256(normalize_code(code.qr))}).first()
        if token is None:
            raise AppError("token_not_found", "Откройте QR заново в меню Мои заказы")
        return token
    token_id = check_manual_code(engine, code_secret, cafe_id, cashier_id, code.number, code.short_code, now)
    return db.execute(text("SELECT * FROM pickup_tokens WHERE id = :id"), {"id": token_id}).one()


def check_manual_code(engine: Engine, code_secret: str, cafe_id: str, cashier_id: int, number: int,
                      short_code: str, now: datetime) -> int:
    """Номер и 6-значный код — в своей транзакции: ошибка учитывается, даже если запрос ответит ошибкой."""
    with Session(engine) as side:
        terminal_wait(side, cashier_id, now)
        order = side.execute(text("SELECT id FROM orders WHERE order_date = :day AND number = :number"),
                             {"day": now.astimezone(MSK).date(), "number": number}).first()
        tokens = [] if order is None else side.execute(
            text("SELECT * FROM pickup_tokens WHERE order_id = :id ORDER BY id DESC FOR UPDATE"),
            {"id": order.id},
        ).all()
        active = next((t for t in tokens if t.used_at is None and t.revoked_at is None), None)
        if active is not None and active.manual_locked_until is not None and now < active.manual_locked_until:
            raise AppError("too_many_attempts",
                           f"Ручной ввод для этого заказа закрыт до {hhmm(active.manual_locked_until)}. Сканируйте QR")
        digest = None if order is None else code_hmac(code_secret, order.id, short_code)
        match = next((t for t in tokens if t.short_code_hash == digest), None)
        side.execute(
            text("INSERT INTO pickup_attempts (cafe_id, cashier_id, order_id, ok, created_at) "
                 "VALUES (:cafe_id, :cashier_id, :order_id, :ok, :now)"),
            {"cafe_id": cafe_id, "cashier_id": cashier_id, "order_id": None if order is None else order.id,
             "ok": match is not None, "now": now},
        )
        if match is not None:
            side.commit()
            return match.id
        left = None
        if active is not None:
            attempts = active.manual_attempts + 1
            side.execute(
                text("UPDATE pickup_tokens SET manual_attempts = :n, manual_locked_until = :until WHERE id = :id"),
                {"n": attempts, "until": now + ORDER_LOCK if attempts >= ORDER_ATTEMPTS else None, "id": active.id},
            )
            left = max(ORDER_ATTEMPTS - attempts, 0)
        side.commit()
    if left == 0:
        raise AppError("too_many_attempts", "После пяти ошибок ручной ввод закрыт на 5 минут. "
                                            "Отсканируйте QR-код с экрана студента.")
    message = "Код не подходит" if left is None else f"Код не подходит, осталось {attempts_word(left)}"
    raise AppError("code_mismatch", message, extra={"attempts_left": left})


def attempts_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} попытка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} попытки"
    return f"{n} попыток"


def terminal_wait(db: Session, cashier_id: int, now: datetime) -> None:
    """10 неверных кодов за 5 минут на одном терминале — ручной ввод на нём ждёт минуту; QR работает."""
    row = db.execute(
        text("SELECT count(*) AS errors, max(created_at) AS last FROM pickup_attempts "
             "WHERE cashier_id = :id AND NOT ok AND created_at > :since"),
        {"id": cashier_id, "since": now - TERMINAL_WINDOW},
    ).one()
    if row.errors >= TERMINAL_ATTEMPTS and now < row.last + TERMINAL_WAIT:
        raise AppError("too_many_attempts", "Слишком много неверных кодов: ручной ввод - через минуту. QR работает")


# --- проверки скана ---------------------------------------------------------------------------------------------------


def order_at_counter(db: Session, order_id: int):
    return db.execute(
        text("""
            SELECT o.*, s.starts_at AS pickup_from, s.ends_at AS pickup_to, c.point_id, c.floor, c.counter_label
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id JOIN cafes c ON c.id = o.cafe_id
             WHERE o.id = :id
        """),
        {"id": order_id},
    ).one()


def check_issuable(order, token, cafe_id: str) -> None:
    """При сканировании в другом кафе подсказываем, где забрать заказ, и сохраняем код."""
    if order.cafe_id != cafe_id:
        floor = pickup_floor(order.point_id, order.floor, order.counter_label)
        raise AppError("wrong_cafe", f"Заказ ждёт на этаже {floor}",
                       extra={"floor": order.floor, "counter": order.counter_label})
    if order.status == "issued" or token.used_at is not None:
        issued_at = order.issued_at or token.used_at
        raise AppError("already_issued", f"Выдан в {hhmm(issued_at)}", extra={"issued_at": issued_at.isoformat()})
    if order.status == "cancelled":
        raise AppError("order_cancelled", f"Заказ № {order.number} отменён, деньги возвращаются")
    if order.status in ("awaiting_payment", "expired"):
        raise AppError("not_paid", f"Заказ № {order.number} не оплачен")
    if order.status == "not_picked_up":
        raise AppError("storage_expired", "Срок хранения истёк")
    if order.status == "awaiting_decision":
        raise AppError("decision_open", "Ждём ответа студента")
    if token.revoked_at is not None:
        raise AppError("token_revoked", "Код недействителен. Проверьте заказ в разделе «Мои заказы».")
    if order.status in ("paid", "cooking"):
        extra = {"misissued": order.misissued_at is not None}
        message = f"Готовится, будет к {hhmm(order.pickup_from)}"
        if order.misissued_at is not None:
            message = f"Пакет выдан по ошибке. {message}"
        raise AppError("not_ready", message, extra=extra)


def scan(db: Session, engine: Engine, code_secret: str, cafe_id: str, cashier_id: int, code: Code,
         now: datetime) -> dict:
    """Скан: ничего не гасит, только показывает ячейку, пакеты и состав — или причину отказа."""
    token = find_token(db, engine, code_secret, cafe_id, cashier_id, code, now)
    order = order_at_counter(db, token.order_id)
    check_issuable(order, token, cafe_id)
    return counter_card(db, order, now)


def counter_card(db: Session, order, now: datetime) -> dict:
    """«Б-3 · № 184 · 1 пакет», состав, «С собой» или «В зале — выложить на поднос», пометки ожидания."""
    items = db.execute(
        text("""
            SELECT i.id, i.dish_id, i.name_snapshot, i.qty, i.item_kind, i.ready_hold_min,
                   (SELECT min(s.starts_at) FROM kitchen_segments s WHERE s.order_item_id = i.id)
                     + i.lead_min * interval '1 minute' AS ready_at
              FROM order_items i WHERE i.order_id = :id AND i.state = 'active' ORDER BY i.id
        """),
        {"id": order.id},
    ).all()
    head = [order.shelf_code] if order.shelf_code else []
    head += [f"№ {order.number}", "В зале" if order.dine_in else bags_text(order.bags)]
    return {
        "order_id": order.id,
        "number": order.number,
        "shelf_code": order.shelf_code,
        "bags": order.bags,
        "headline": " / ".join(head),
        "dine": "dine_in" if order.dine_in else "takeaway",
        "where": "В зале - выложить на поднос" if order.dine_in else "С собой",
        "pickup_from": order.pickup_from.isoformat(),
        "pickup_to": order.pickup_to.isoformat(),
        "early": now < order.pickup_from,
        "misissued": order.misissued_at is not None,
        "items": [{"item_id": i.id, "name": i.name_snapshot, "qty": i.qty, "note": waiting_note(i, now)}
                  for i in items],
    }


def waiting_note(item, now: datetime) -> str | None:
    """«Чай ждёт 28 минут — налейте свежий»: блюдо готово (первая минута + время до готовности) и ждёт дольше
    допустимого. Переделать или отдать как есть, решает кафе (раздел 20), поэтому у остальных блюд — проверка."""
    if item.item_kind != "cook" or item.ready_at is None:
        return None
    waited = int((now - item.ready_at).total_seconds() // 60)
    if waited <= item.ready_hold_min:
        return None
    return f"{item.name_snapshot} ждёт {minutes_text(waited)} - {FRESH.get(item.dish_id, STALE_CHECK)}"


def minutes_text(n: int) -> str:
    """«1 минуту», «3 минуты», «28 минут» — после «ждёт»."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} минуту"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} минуты"
    return f"{n} минут"


# --- выдача -----------------------------------------------------------------------------------------------------------


def issue(db: Session, engine: Engine, code_secret: str, order_id: int, cafe_id: str, cashier_id: int, code: Code,
          now: datetime) -> dict:
    """«Выдать № 184»: код гаснет, «Выдан», ячейка свободна — одной транзакцией со строки заказа."""
    token = find_token(db, engine, code_secret, cafe_id, cashier_id, code, now)
    if token.order_id != order_id:
        raise AppError("token_not_found", "Этот код от другого заказа - отсканируйте заново")
    lock_order(db, order_id)                     # порядок замков везде один: заказ, кафе, токен
    order = order_at_counter(db, order_id)
    token = db.execute(text("SELECT * FROM pickup_tokens WHERE id = :id FOR UPDATE"), {"id": token.id}).one()
    check_issuable(order, token, cafe_id)
    used = db.execute(
        text("""
            UPDATE pickup_tokens SET used_at = :now
             WHERE id = :id AND order_id = :order_id AND used_at IS NULL AND revoked_at IS NULL
            RETURNING order_id
        """),
        {"id": token.id, "order_id": order_id, "now": now},
    ).first()
    if used is None:                             # проверка выше уже назвала бы причину; сюда не попадаем
        raise AppError("token_revoked", "Код недействителен. Проверьте заказ в разделе «Мои заказы».")
    issued = db.execute(
        text("""
            UPDATE orders SET status = 'issued', issued_at = :now, issued_by = :cashier_id
             WHERE id = :id AND cafe_id = :cafe_id AND status = 'ready'
            RETURNING *
        """),
        {"id": order_id, "cafe_id": cafe_id, "cashier_id": cashier_id, "now": now},
    ).first()
    if issued is None:
        raise AppError("not_ready", f"Готовится, будет к {hhmm(order.pickup_from)}")
    # только занятая ячейка: прежняя, переведённая в to_remove при смене ячейки, остаётся задачей кассира
    db.execute(text("UPDATE shelves SET state = 'free', order_id = NULL "
                    "WHERE cafe_id = :cafe_id AND order_id = :id AND state = 'occupied'"),
               {"cafe_id": cafe_id, "id": order_id})
    account_pickup(db, order, now)
    clear_halal_marks(db, order_id)              # отметка «халяль» стирается сразу после выдачи (раздел 17)
    write_event(db, issued, "ready", "issued", f"cashier:{cashier_id}", now)
    return {"order_id": order_id, "number": order.number, "status": "issued", "issued_at": now.isoformat(),
            "shelf_code": order.shelf_code, "text": "Приятного аппетита! Чек - в разделе Чеки"}


def account_pickup(db: Session, order, now: datetime) -> None:
    """Выдан раньше своего интервала: место в плане его интервала — другим заказам; приглашение использовано."""
    if now < order.pickup_from:
        db.execute(text("UPDATE pickup_slots SET counter_used = GREATEST(counter_used - :n, 0) WHERE id = :id"),
                   {"n": order.bags, "id": order.pickup_slot_id})
    db.execute(text("UPDATE orders SET early_slot_id = NULL WHERE id = :id"), {"id": order.id})


def pickup_ticket(db: Session, code_secret: str, user_id: int, order_id: int) -> dict:
    """Показ кода ничего не меняет, включая лимит попыток. Для старых заказов берём последнюю версию."""
    row = db.execute(text("""
        SELECT o.number, o.status, o.ticket_version, t.token_hash, t.short_code_hash,
               i.response->'body'->>'pickup_token' AS qr, i.response->'body'->>'short_code' AS digits
          FROM orders o
          LEFT JOIN pickup_tokens t ON t.order_id = o.id AND t.used_at IS NULL AND t.revoked_at IS NULL
          LEFT JOIN idempotency_keys i ON i.user_id = o.user_id
           AND i.response->'body'->>'order_id' = CAST(o.id AS text)
           AND i.response->'body'->>'ticket_version' = CAST(o.ticket_version AS text)
           AND i.response->'body'->>'pickup_token' IS NOT NULL
         WHERE o.id = :id AND o.user_id = :user_id
    """), {"id": order_id, "user_id": user_id}).first()
    if row is None:
        raise AppError("not_found", "Заказ не найден")
    if row.status in FINISHED or row.token_hash is None:
        raise AppError("invalid_transition", "Код этого заказа уже не действует.")
    if row.qr and row.digits:
        try:
            ticket = unseal({"pickup_token": row.qr, "short_code": row.digits}, code_secret)
        except (InvalidToken, UnicodeDecodeError):
            pass
        else:
            if (hmac.compare_digest(sha256(ticket["pickup_token"]), row.token_hash)
                    and hmac.compare_digest(code_hmac(code_secret, order_id, ticket["short_code"]), row.short_code_hash)):
                return {"order_id": order_id, "number": row.number, "ticket_version": row.ticket_version, **ticket}
    # У заказов старой версии без Idempotency-Key сохранились только необратимые хеши.
    raise AppError("invalid_transition", "Код недоступен. Откройте заказ на устройстве, где он был оформлен.")


def pickup_queue(db: Session, cafe_id: str, now: datetime) -> dict:
    """Стойка: готовые и оплаченные заказы своего кафе и задачи «Снимите пакет с Б-3»."""
    orders = db.execute(
        text("""
            SELECT o.id, o.number, o.status, o.shelf_code, o.bags, o.dine_in, o.misissued_at,
                   s.starts_at, s.ends_at
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.cafe_id = :cafe_id AND o.status IN ('paid', 'cooking', 'ready')
               AND NOT EXISTS (SELECT 1 FROM demo_rush_attempts r WHERE r.order_id = o.id)
             ORDER BY o.status = 'ready' DESC, s.starts_at, o.number
        """),
        {"cafe_id": cafe_id},
    ).all()
    tasks = db.execute(
        text("""
            SELECT sh.code, o.number FROM shelves sh LEFT JOIN orders o ON o.id = sh.order_id
             WHERE sh.cafe_id = :cafe_id AND sh.state = 'to_remove'
             ORDER BY length(sh.code), sh.code
        """),
        {"cafe_id": cafe_id},
    ).all()
    return {
        "orders": [{"order_id": o.id, "number": o.number, "status": o.status, "shelf_code": o.shelf_code,
                    "bags": o.bags, "dine": "dine_in" if o.dine_in else "takeaway",
                    "pickup_from": o.starts_at.isoformat(), "pickup_to": o.ends_at.isoformat(),
                    "misissued": o.misissued_at is not None} for o in orders],
        "tasks": [{"shelf_code": t.code, "number": t.number, "text": f"Снимите пакет с {t.code}"} for t in tasks],
    }
