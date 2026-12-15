"""Часы демо: поставить время и скорость или вернуть обычные часы (маршрут demo/clock и сброс — шаг 11).

Изменение строки demo_clock само рассылает NOTIFY demo_clock (триггер в миграции 0001), поэтому оба
процесса API и воркер перечитывают часы сразу после фиксации транзакции.
"""

from datetime import date, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.clock import real_now


def ensure_business_hours(db: Session, moment: datetime | None = None) -> date:
    """Вне времени приёма заказы можно показать на демочасах без сброса БД.

    При повторном запуске не отматываем часы поверх уже сделанных заказов.
    """
    now = moment or clock.now()
    if time(8) <= now.time() < time(17):
        return now.date()
    demo = now.replace(hour=11, minute=30, second=0, microsecond=0)
    if demo < now and db.scalar(text("SELECT EXISTS (SELECT 1 FROM orders)")):
        demo += timedelta(days=1)
    set_demo_clock(db, demo, 1)
    return demo.date()


def set_demo_clock(db: Session, demo_now: datetime, speed: float) -> None:
    """С этого момента часы показывают demo_now и идут со скоростью speed."""
    db.execute(
        text("""
            INSERT INTO demo_clock (id, anchor_real, anchor_demo, speed) VALUES (true, :real, :demo, :speed)
            ON CONFLICT (id) DO UPDATE
              SET anchor_real = EXCLUDED.anchor_real, anchor_demo = EXCLUDED.anchor_demo, speed = EXCLUDED.speed
        """),
        {"real": real_now(), "demo": demo_now, "speed": speed},
    )


def reset_demo_clock(db: Session) -> None:
    """Обычные часы: настоящее время, скорость 1."""
    db.execute(text("DELETE FROM demo_clock"))
