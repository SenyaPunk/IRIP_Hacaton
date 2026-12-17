"""Замеры залов от модуля камер (шаг 11, раздел 13): только числа — сколько мест занято и сколько людей в очереди.

Камеры живут в настоящем времени: время замера, свежесть замера и свежесть очереди сравниваются с real_now(),
а не с часами демо, поэтому при ×2 замер не устаревает вдвое быстрее. Длинная очередь у обычной кассы
(больше 10 человек) снижает лимит предзаказа на дорожку на 1 минуту в окнах, которые ещё не начались; обратно —
когда в очереди меньше 6 человек или очередь не приходила 45 секунд. Закреплённые минуты оплаченных заказов
не сдвигаются: если в окне уже занято больше нового лимита, кухня видит «Сверх лимита».
"""

import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder.clock import MSK
from preorder.config import Settings
from preorder.domain.days import lane_cap, recalc_future_windows
from preorder.domain.locks import lock_cafe
from preorder.errors import AppError

QUEUE_FRESH = timedelta(seconds=45)
READING_FRESH = timedelta(seconds=45)       # замер старше — «Нет свежих данных»
FUTURE_TOLERANCE = timedelta(seconds=5)     # часы камер и сервера могут чуть расходиться
KEEP_READINGS = timedelta(days=7)           # раздел 12: замеры хранятся 7 дней
CROWDED_SHARE = 0.10                        # свободно меньше 10 % — «В зале» почти нет мест (раздел 4)


def queue_fresh(cafe, now_real) -> bool:
    """Очередь видна, только если queue_len приходил недавно, — отдельно от свежести замера мест."""
    return cafe.queue_seen_at is not None and now_real - cafe.queue_seen_at <= QUEUE_FRESH


def next_queue_busy(busy: bool, queue_len: int | None, fresh: bool, s: Settings) -> bool:
    """Отметка длинной очереди с гистерезисом: разные пороги не дают лимиту прыгать туда-обратно."""
    if not fresh:
        return False                                  # очередь давно не видна — обычный лимит
    if queue_len is None:
        return busy                                   # в этом замере очереди нет — без изменений
    if not busy and queue_len > s.queue_high:         # больше 10 человек
        return True
    if busy and queue_len < s.queue_low:              # меньше 6 человек
        return False
    return busy


@dataclass(frozen=True)
class Reading:
    hall_code: str
    measured_at: datetime
    capacity: int
    occupied: int
    queue_len: int | None


def api_modules(settings: Settings) -> dict[str, str]:
    """OCCUPANCY_API_KEYS=«модуль:ключ,модуль:ключ» → {ключ: модуль}: у каждого модуля камер свой ключ."""
    modules = {}
    for pair in settings.occupancy_api_keys.split(","):
        module, _, key = pair.strip().partition(":")
        if module and key:
            modules[key] = module
    return modules


def module_for_key(settings: Settings, key: str | None) -> str:
    """Ключ сравнивается со всеми ключами за постоянное время: по времени ответа ключ не подобрать."""
    sent = (key or "").encode()
    module = None
    for candidate, name in api_modules(settings).items():
        if hmac.compare_digest(candidate.encode(), sent):
            module = name
    if module is None:
        raise AppError("unauthorized", "Неверный ключ модуля занятости")
    return module


def set_queue_busy(db: Session, cafe_id: str, busy: bool, now: datetime) -> None:
    """Отметка изменилась: лимит дорожки в окнах, которые ещё не начались, — обычный или на минуту меньше."""
    share = db.execute(text("UPDATE cafes SET queue_busy = :busy WHERE id = :id RETURNING preorder_share"),
                       {"busy": busy, "id": cafe_id}).scalar_one()
    recalc_future_windows(db, cafe_id, lane_cap(share, busy), now)
    payload = {"kind": "cafe", "cafe_id": cafe_id, "queue_busy": busy}      # кухня и панель нагрузки перечитают
    db.execute(text("SELECT pg_notify('order_events', :payload)"), {"payload": json.dumps(payload)})


def save_reading(db: Session, reading: Reading, settings: Settings, now_real: datetime, now: datetime) -> dict:
    """Замер зала: проверка, запись и — если пришла очередь — отметка длинной очереди кафе этого зала."""
    if reading.occupied > reading.capacity:
        raise AppError("validation_error", "Занятых мест больше, чем мест в зале")
    if reading.measured_at > now_real + FUTURE_TOLERANCE:
        raise AppError("validation_error", "Время замера из будущего: проверьте часы модуля камер")
    cafe_id = db.execute(text("SELECT id FROM cafes WHERE hall_code = :hall"), {"hall": reading.hall_code}).scalar()
    if cafe_id is None:
        raise AppError("validation_error", "Такого зала нет")
    db.execute(
        text("""
            INSERT INTO occupancy_readings (hall_code, measured_at, received_at, capacity, occupied, queue_len)
            VALUES (:hall, :measured, :received, :capacity, :occupied, :queue)
        """),
        {"hall": reading.hall_code, "measured": reading.measured_at, "received": now_real,
         "capacity": reading.capacity, "occupied": reading.occupied, "queue": reading.queue_len},
    )
    if reading.queue_len is not None:
        apply_queue(db, cafe_id, reading.queue_len, settings, now_real, now)
    return {"hall_code": reading.hall_code, "cafe_id": cafe_id, "received_at": now_real.isoformat()}


def apply_queue(db: Session, cafe_id: str, queue_len: int, settings: Settings, now_real: datetime,
                now: datetime) -> None:
    """Люди в очереди у обычной кассы: когда очередь видели и отметка длинной очереди с гистерезисом."""
    lock_cafe(db, cafe_id)                            # лимит окон меняется строго по очереди с заказами
    cafe = db.execute(text("SELECT queue_busy FROM cafes WHERE id = :id"), {"id": cafe_id}).one()
    busy = next_queue_busy(cafe.queue_busy, queue_len, True, settings)
    db.execute(text("UPDATE cafes SET queue_seen_at = :seen WHERE id = :id"), {"seen": now_real, "id": cafe_id})
    if busy != cafe.queue_busy:
        set_queue_busy(db, cafe_id, busy, now)


def save_queue(db: Session, hall_code: str, queue_len: int, settings: Settings, now_real: datetime,
               now: datetime) -> None:
    """Очередь со своей камеры у кассы, без нового замера мест: та же отметка, что и в замере зала."""
    cafe_id = db.execute(text("SELECT id FROM cafes WHERE hall_code = :hall"), {"hall": hall_code}).scalar()
    if cafe_id is None:
        raise AppError("validation_error", "Такого зала нет")
    apply_queue(db, cafe_id, queue_len, settings, now_real, now)


def expire_stale_queues(db: Session, now_real: datetime, now: datetime) -> list[str]:
    """Очередь не приходила 45 секунд — отметка снимается, даже если замеры мест идут. Воркер и quotes."""
    stale = db.execute(
        text("SELECT id FROM cafes WHERE queue_busy AND (queue_seen_at IS NULL OR queue_seen_at < :limit) ORDER BY id"),
        {"limit": now_real - QUEUE_FRESH},
    ).scalars().all()
    cleared = []
    for cafe_id in stale:
        lock_cafe(db, cafe_id)
        cafe = db.execute(text("SELECT queue_busy, queue_seen_at FROM cafes WHERE id = :id"), {"id": cafe_id}).one()
        if cafe.queue_busy and not queue_fresh(cafe, now_real):      # замер очереди мог прийти, пока ждали замок
            set_queue_busy(db, cafe_id, False, now)
            cleared.append(cafe_id)
    return cleared


def latest_readings(db: Session) -> dict[str, object]:
    rows = db.execute(text("""
        SELECT DISTINCT ON (hall_code) hall_code, measured_at, received_at, capacity, occupied, queue_len
          FROM occupancy_readings
         ORDER BY hall_code, received_at DESC, id DESC
    """)).all()
    return {r.hall_code: r for r in rows}


def hall_view(row, now_real: datetime, now: datetime) -> dict:
    """Замер для экрана. shown_at — время замера по часам приложения: в демо часы сдвинуты, а «12:31» на карточке
    должно совпадать с тем, что видит студент, поэтому к «сейчас» приложения применяется возраст замера."""
    age = max(now_real - row.measured_at, timedelta(0))
    return {
        "hall_code": row.hall_code,
        "capacity": row.capacity,
        "occupied": row.occupied,
        "free": row.capacity - row.occupied,
        "queue_len": row.queue_len,
        "measured_at": row.measured_at.isoformat(),
        "received_at": row.received_at.isoformat(),
        "shown_at": (now - age).astimezone(MSK).isoformat(),
        "stale": now_real - row.received_at > READING_FRESH,
    }


def halls_view(db: Session, now_real: datetime, now: datetime) -> list[dict]:
    """Последний замер каждого зала кафе; зал без замеров — с hall: null."""
    readings = latest_readings(db)
    cafes = db.execute(text("SELECT id, floor, hall_code, queue_busy FROM cafes WHERE hall_code IS NOT NULL "
                            "ORDER BY floor DESC")).all()
    halls = []
    for cafe in cafes:
        row = readings.get(cafe.hall_code)
        halls.append({"hall_code": cafe.hall_code, "cafe_id": cafe.id, "floor": cafe.floor,
                      "queue_busy": cafe.queue_busy,
                      "reading": None if row is None else hall_view(row, now_real, now)})
    return halls


def free_share(reading: dict | None) -> float | None:
    """Доля свободных мест по свежему замеру; None — замера нет или он устарел."""
    if reading is None or reading["stale"]:
        return None
    return reading["free"] / reading["capacity"]


def delete_old_readings(db: Session, now_real: datetime) -> int:
    return db.execute(text("DELETE FROM occupancy_readings WHERE received_at < :limit"),
                      {"limit": now_real - KEEP_READINGS}).rowcount


def free_shares(db: Session, now_real: datetime, now: datetime) -> dict[str, float | None]:
    """Кафе → доля свободных мест в его зале по свежему замеру (None — нет свежего замера). Для «В зале»."""
    readings = latest_readings(db)
    cafes = db.execute(text("SELECT id, hall_code FROM cafes")).all()
    return {c.id: free_share(hall_view(readings[c.hall_code], now_real, now)) if c.hall_code in readings else None
            for c in cafes}


def crowded(share: float | None) -> bool:
    """Свободно меньше 10 % — заказу «В зале» система предлагает второе кафе или «С собой» (раздел 4)."""
    return share is not None and share < CROWDED_SHARE
