"""Сброс демо (шаг 11, п. 8): перед каждой репетицией и перед защитой — снова чистый день.

Удаляются заказы со всем, что к ним привязано, платежи, возвраты, вопросы, события, замеры, попытки наплыва,
операции симулятора, очередь уведомлений и ключи повторов. Ячейки свободны, окна кухни и интервалы выдачи
построены заново, порции и стоп-лист обнулены, «Только 1-й этаж» — как в тестовых данных, счётчик номеров — 200
(заказы наплыва получат 201–215, заказ студента в демо — № 216), часы — обычные. Подписки push сохраняются
намеренно: иначе перед каждой репетицией пришлось бы заново разрешать уведомления на телефоне.
"""

from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.demo.clock import ensure_business_hours, reset_demo_clock
from preorder.clock import MSK, real_now
from preorder.domain.days import prepare_days
from preorder.domain.locks import lock_cafe
from preorder.seed import ACCOUNTS, RUSH_FLOOR1_ONLY, RUSH_STUDENTS

FIRST_NUMBER = 200          # счётчик после сброса: первый заказ дня — № 201

# порядок важен: сначала то, что ссылается на заказы и платежи
DELETE_ORDER = [
    "demo_rush_attempts", "demo_rush_runs", "pickup_attempts", "pickup_tokens", "receipts", "compensations", "refunds",
    "order_decisions", "admin_tasks", "kitchen_segments", "order_events", "outbox", "order_items", "payments",
    "orders", "sim_operations", "occupancy_readings", "idempotency_keys", "order_counters",
    "pickup_slots", "kitchen_windows",
]


def floor1_students() -> list[str]:
    """Кому «Только 1-й этаж» положен по тестовым данным: student-2 и трое из наплыва."""
    seeded = [pulse_id for pulse_id, role, _cafe, floor1, _label in ACCOUNTS if role == "student" and floor1]
    return seeded + [f"rush-{n:02d}" for n in range(1, RUSH_STUDENTS + 1) if n in RUSH_FLOOR1_ONLY]


def reset_demo(db: Session, today: date) -> None:
    """Всё одной транзакцией под замками обоих кафе: ни заказ, ни воркер не вклинятся в середину сброса."""
    for cafe_id in db.execute(text("SELECT id FROM cafes ORDER BY id")).scalars():
        lock_cafe(db, cafe_id)
    db.execute(text("UPDATE shelves SET state = 'free', order_id = NULL"))
    for table in DELETE_ORDER:
        db.execute(text(f"DELETE FROM {table}"))   # noqa: S608 — имена таблиц из списка выше, не из запроса
    db.execute(text("UPDATE cafe_menu SET sold = 0, reserved = 0, available = true, quota_date = :day"),
               {"day": today})
    db.execute(text("UPDATE cafes SET accepting = true, paused_until = NULL, queue_busy = false, "
                    "queue_seen_at = NULL"))
    db.execute(text("UPDATE users SET floor1_only = (pulse_id = ANY(:ids)) WHERE role = 'student'"),
               {"ids": floor1_students()})
    db.execute(text("INSERT INTO order_counters (order_date, last_number) VALUES (:day, :n)"),
               {"day": today, "n": FIRST_NUMBER})
    prepare_days(db, today)                         # окна кухни и интервалы выдачи на сегодня и завтра
    reset_demo_clock(db)                            # NOTIFY demo_clock: API, воркер и экраны перечитают часы
    ensure_business_hours(db, real_now().astimezone(MSK))
