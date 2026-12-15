"""Вопросы студенту (шаги 7–8): у каждого вопроса ровно один исход, даже на границе таймера.

Ответ студента и решение по умолчанию меняют строку order_decisions одним условным запросом: оба требуют
status = 'open', поэтому из двух одновременных путей строку меняет только один, и только он выполняет
последствие (app/domain/decide.py). Запросы — дословно из шага 8 плана.
"""

import json
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.domain.planner import SLOT

CHOICES = {
    "late_payment": ("reschedule", "refund"),        # «Перенести» или «Вернуть»; по умолчанию — возврат
    "keep_both_orders": ("keep", "refund"),          # «Оставить и этот заказ» или «Вернуть»; по умолчанию — возврат
    "item_unavailable": ("without_item", "cancel"),  # «Забрать без неё» или «Отменить»; по умолчанию — без неё
}
SHORTAGE_ANSWER = timedelta(minutes=3)   # срок ответа на вопрос о составе (раздел 6); продление — в запросе ниже


def open_decision(db: Session, order, kind: str, payment_id: int, slot_id: int, expires_at: datetime,
                  now: datetime) -> str:
    """Вопрос о поздней оплате. Возвращает текст для push и экрана заказа."""
    decision = db.execute(
        text("""
            INSERT INTO order_decisions (order_id, kind, payment_id, proposed_pickup_slot_id, default_choice,
                                         opened_at, expires_at)
            VALUES (:order_id, :kind, :payment_id, :slot_id, 'refund', :now, :expires_at)
            RETURNING *
        """),
        {"order_id": order.id, "kind": kind, "payment_id": payment_id, "slot_id": slot_id, "now": now,
         "expires_at": expires_at},
    ).one()
    return decision_view(db, decision)["text"]


def ask_about_shortage(db: Session, order_id: int, entry: dict, now: datetime):
    """Один вопрос о составе на заказ: первая нехватка открывает его, следующая повышает версию и срок."""
    current = open_question(db, order_id)
    if current is None:
        return db.execute(
            text("""
                INSERT INTO order_decisions (order_id, kind, items, default_choice, opened_at, expires_at)
                VALUES (:order_id, 'item_unavailable', jsonb_build_array(CAST(:entry AS jsonb)), 'without_item',
                        :now, :expires_at)
                RETURNING *
            """),
            {"order_id": order_id, "entry": json.dumps(entry, ensure_ascii=False), "now": now,
             "expires_at": now + SHORTAGE_ANSWER},
        ).one()
    # новая нехватка при открытом вопросе: новая версия и срок, но не дальше 5 минут от первой нехватки
    return db.execute(
        text("""
            UPDATE order_decisions
               SET version = version + 1, items = items || jsonb_build_array(CAST(:entry AS jsonb)),
                   expires_at = least(CAST(:now AS timestamptz) + interval '3 minutes',
                                      opened_at + interval '5 minutes')
             WHERE id = :id AND status = 'open'
            RETURNING *
        """),
        {"id": current.id, "entry": json.dumps(entry, ensure_ascii=False), "now": now},
    ).one()


def answer(db: Session, decision_id: int, order_id: int, choice: str, version: int, now: datetime):
    """Ответ студента: только пока вопрос открыт, сейчас раньше срока и версия та, что видел студент."""
    return db.execute(
        text("""
            UPDATE order_decisions
               SET status = 'answered', choice = :choice, decided_at = :now, decided_by = 'student'
             WHERE id = :id AND order_id = :order_id AND status = 'open' AND :now < expires_at
               AND version = :version
            RETURNING *
        """),
        {"id": decision_id, "order_id": order_id, "choice": choice, "now": now, "version": version},
    ).first()


def apply_default(db: Session, decision_id: int, now: datetime):
    """Решение по умолчанию: только пока вопрос открыт и срок уже наступил."""
    return db.execute(
        text("""
            UPDATE order_decisions
               SET status = 'defaulted', choice = default_choice, decided_at = :now, decided_by = 'system'
             WHERE id = :id AND status = 'open' AND :now >= expires_at
            RETURNING *
        """),
        {"id": decision_id, "now": now},
    ).first()


def close_open(db: Session, order_id: int, now: datetime) -> None:
    """Любая отмена заказа закрывает открытый вопрос в той же транзакции."""
    db.execute(
        text("""
            UPDATE order_decisions SET status = 'closed', decided_at = :now, decided_by = 'system'
             WHERE order_id = :order_id AND status = 'open'
        """),
        {"order_id": order_id, "now": now},
    )


def due(db: Session, now: datetime, limit: int = 50) -> list:
    """Открытые вопросы с наступившим сроком: воркер применит к ним решение по умолчанию."""
    return db.execute(
        text("SELECT id, order_id FROM order_decisions WHERE status = 'open' AND expires_at <= :now "
             "ORDER BY expires_at LIMIT :limit"),
        {"now": now, "limit": limit},
    ).all()


def open_question(db: Session, order_id: int):
    return db.execute(text("SELECT * FROM order_decisions WHERE order_id = :id AND status = 'open'"),
                      {"id": order_id}).first()


def decision_view(db: Session, decision) -> dict:
    """Вопрос для экрана заказа и ответа 409: варианты, предложенное время, сумма, срок и текст."""
    slot = db.execute(text("SELECT starts_at FROM pickup_slots WHERE id = :id"),
                      {"id": decision.proposed_pickup_slot_id}).scalar()
    T = None if slot is None else slot.astimezone(MSK)
    missing = decision.items or []
    if decision.kind == "item_unavailable":
        amount = sum(entry["price_rub"] * entry["missing_qty"] for entry in missing)
        question = shortage_text(missing, amount)
    else:
        amount = db.execute(text("SELECT amount_rub FROM payments WHERE id = :id"), {"id": decision.payment_id}).scalar()
        question = question_text(decision.kind, T, amount, decision.expires_at.astimezone(MSK))
    return {
        "id": decision.id,
        "kind": decision.kind,
        "version": decision.version,
        "status": decision.status,
        "choices": list(CHOICES.get(decision.kind, ())),
        "default_choice": decision.default_choice,
        "choice": decision.choice,
        "decided_by": decision.decided_by,
        "expires_at": decision.expires_at.isoformat(),
        "proposed_pickup_from": None if T is None else T.isoformat(),
        "proposed_pickup_to": None if T is None else (T + timedelta(minutes=SLOT)).isoformat(),
        "amount_rub": amount,
        "items": [{"name": e["name"], "missing_qty": e["missing_qty"], "price_rub": e["price_rub"]} for e in missing],
        "text": question,
    }


def question_text(kind: str, T: datetime | None, amount: int | None, expires_at: datetime) -> str:
    """Тексты раздела 11: «Оплата пришла после срока. Перенести заказ на 12:35 или вернуть 320 ₽? Ответьте до 12:26»."""
    if kind == "late_payment":
        return (f"Оплата пришла после срока. Перенести заказ на {T:%H:%M} или вернуть {amount} ₽? "
                f"Ответьте до {expires_at:%H:%M}")
    if kind == "keep_both_orders":
        return (f"Оплата пришла после срока, а у вас уже есть новый заказ. Оставить и этот заказ или вернуть "
                f"деньги? Выдача - {T:%H:%M}-{T + timedelta(minutes=SLOT):%H:%M}, ответьте до {expires_at:%H:%M}")
    return ""


def shortage_text(missing: list[dict], amount: int) -> str:
    """«Закончился чай. Забрать заказ без него и вернуть 60 ₽ или отменить заказ?» (раздел 11)."""
    names = list(dict.fromkeys(lower_first(entry["name"]) for entry in missing))   # чай дважды — одно слово
    if len(names) == 1:
        feminine = names[0].split()[0][-1] in "ая"
        verb, pronoun, what = ("Закончилась", "неё", names[0]) if feminine else ("Закончился", "него", names[0])
    else:
        verb, pronoun, what = "Закончились", "них", ", ".join(names[:-1]) + " и " + names[-1]
    return f"{verb} {what}. Забрать заказ без {pronoun} и вернуть {amount} ₽ или отменить заказ?"


def lower_first(name: str) -> str:
    return name[:1].lower() + name[1:]
