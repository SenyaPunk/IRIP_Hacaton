"""«Наплыв перед переменой» (шаг 11, п. 6–7): 20 попыток заказа от тестовых студентов за минуту демо-времени.

Попытки идут через тот же код, что у настоящих студентов: расчёт вариантов (choose_option, как POST /quotes),
оформление (create_order, как POST /orders) и оплата СБП в симуляторе банка («Успех» и уведомление банка).
Все просят «Ко времени» к началу ближайшей перемены по расписанию звонков; если это время занято, тестовый
студент соглашается на предложенное, только если оно не позже чем на 10 минут, иначе остаётся без заказа.

Старт — начало текущей минуты демо-времени (часы 11:55 ×2, «Наплыв» нажат в 11:55:07 — старт 11:55:00), попытка k
уходит в старт + 3·(k − 1) секунд (при ×2 двадцать попыток проходят за полминуты) и считается ровно на этот
момент; попытки, чьё время уже прошло, идут сразу. Студенты, корзины и порядок зафиксированы (rush_fixture.py),
поэтому после сброса итог тот же, с какой бы секунды ни нажали кнопку. Если часы переставили посреди наплыва,
прогон прерывается: итоги перестали бы сходиться со сценарием. Попытка пишется в demo_rush_attempts в одной
транзакции с заказом — экран кухни, который заказы наплыва не показывает, не увидит такой заказ ни на миг.
Итоги считает запрос к базе.
"""

import logging
import threading
import time
from contextvars import copy_context
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.clock import MSK, real_now
from preorder.demo.rush_fixture import RUSH
from preorder.domain.cafes import floor_label
from preorder.domain.orders import OrderRequest, create_order
from preorder.domain.payments import bank_event, begin_attempt, create_at_provider, record_provider_id
from preorder.domain.routing import CartItem, Student, choose_option, load_offers, total_rub
from preorder.errors import AppError
from preorder.payments.provider import PaymentProvider
from preorder.payments.simulator import press

STEP = timedelta(seconds=3)              # попытка k — через 3·(k − 1) секунд демо-времени после первой
ACCEPT = timedelta(minutes=10)           # на более позднее время тестовый студент соглашается не дальше 10 минут
ATTEMPTS = len(RUSH)                     # 20
STALL = timedelta(seconds=30)            # прогон без новых попыток 30 настоящих секунд — прерван (API перезапущен)
POLL_SECONDS = 0.02
ANCHOR_CHECK_SECONDS = 0.25              # пока ждём попытку, раз в четверть секунды смотрим, не переставили ли часы

log = logging.getLogger("rush")


@dataclass(frozen=True)
class RushRun:
    id: int
    started_at: datetime                 # первая попытка по часам демо: начало минуты, в которую нажали «Наплыв»
    wanted: datetime                     # начало ближайшей перемены
    anchor: tuple | None = None          # точка отсчёта часов демо на старте: сменилась — часы переставили


def clock_anchor(db) -> tuple | None:
    """Точка отсчёта часов демо (demo_clock); None — обычные часы."""
    row = db.execute(text("SELECT anchor_real, anchor_demo, speed FROM demo_clock LIMIT 1")).first()
    return None if row is None else tuple(row)


def nearest_break(db: Session, now: datetime) -> datetime | None:
    """Начало ближайшей перемены по расписанию звонков: конец пары, после которой есть ещё пара (как GET /breaks)."""
    bells = db.execute(text("SELECT starts_at, ends_at FROM bell_schedule ORDER BY starts_at")).all()
    today = now.astimezone(MSK).date()
    for before, _after in zip(bells, bells[1:], strict=False):
        moment = datetime.combine(today, before.ends_at, tzinfo=MSK)
        if moment > now:
            return moment
    return None


def start_run(db: Session, now: datetime) -> RushRun:
    """Новый прогон. Повтор без сброса отклоняется: итоги второго наплыва не совпали бы со сценарием."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('demo-rush'))"))   # два нажатия — строго по очереди
    if db.execute(text("SELECT 1 FROM demo_rush_runs LIMIT 1")).first() is not None:
        raise AppError("invalid_transition", "Наплыв уже был. Чтобы повторить, сначала сделайте сброс")
    wanted = nearest_break(db, now)
    if wanted is None:
        raise AppError("invalid_transition", "Сегодня перемен больше нет: поставьте часы, например, на 11:55")
    started = now.replace(second=0, microsecond=0)    # начало минуты: итог не зависит от секунды нажатия
    run_id = db.execute(
        text("INSERT INTO demo_rush_runs (started_at, wanted_at, heartbeat_real) VALUES (:s, :w, :r) RETURNING id"),
        {"s": started, "w": wanted, "r": real_now()},
    ).scalar_one()
    return RushRun(run_id, started, wanted, clock_anchor(db))


def due(run: RushRun, k: int) -> datetime:
    return run.started_at + STEP * (k - 1)


def outcome_of(offered: datetime | None, wanted: datetime) -> str:
    if offered is None or offered > wanted + ACCEPT:
        return "none"
    return "on_time" if offered <= wanted else "later"


def run_attempt(db: Session, code_secret: str, run: RushRun, k: int, now: datetime) -> dict:
    """Попытка k: варианты, решение тестового студента, заказ и строка попытки — одной транзакцией."""
    _n, account, cart, _floor1, *_expected = RUSH[k - 1]
    user = db.execute(text("SELECT id, floor1_only FROM users WHERE pulse_id = :p"), {"p": account}).one()
    student = Student(user.id, user.floor1_only)
    items = [CartItem(dish_id, qty) for dish_id, qty in cart]
    try:
        options, _blocking = choose_option(db, items, student, "scheduled", run.wanted, now)
    except AppError:                                   # кафе закрыто или перемена после последней выдачи
        options = []
    offered = options[0][1].pickup_from if options else None
    outcome = outcome_of(offered, run.wanted)
    order = None
    if outcome != "none":
        cafe, option = options[0]
        request = OrderRequest(items=items, mode="scheduled", wanted=run.wanted, allow_earlier=False, dine_in=False,
                               exclude_allergens=frozenset(), cafe_id=cafe.id, pickup_from=option.pickup_from,
                               shown_total_rub=total_rub(cafe.id, items, load_offers(db, now)))
        try:
            with db.begin_nested():                    # место успели занять — честный исход «без заказа»
                order = create_order(db, code_secret, student, request, now)
        except AppError:
            outcome, order = "none", None
    db.execute(
        text("""
            INSERT INTO demo_rush_attempts (run_id, attempt, student_id, floor1_only, requested_pickup_at,
                                            offered_pickup_at, outcome, order_id)
            VALUES (:run, :k, :student, :floor1, :wanted, :offered, :outcome, :order_id)
        """),
        {"run": run.id, "k": k, "student": student.id, "floor1": student.floor1_only, "wanted": run.wanted,
         "offered": offered, "outcome": outcome, "order_id": order["order_id"] if order else None},
    )
    db.execute(text("UPDATE demo_rush_runs SET heartbeat_real = :r WHERE id = :id"), {"r": real_now(), "id": run.id})
    db.commit()
    return {"attempt": k, "outcome": outcome, "order": order, "user_id": student.id}


def pay(db: Session, engine: Engine, provider: PaymentProvider, user_id: int, order_id: int, now: datetime) -> None:
    """Оплата СБП и «Успех» в симуляторе — как студент на экране оплаты и банка."""
    attempt = begin_attempt(db, user_id, order_id, "sbp", None, now)
    db.commit()
    bank = create_at_provider(provider, attempt)
    record_provider_id(db, attempt.payment_id, bank.id)
    db.commit()
    press(engine, bank.id, "success", now)
    bank_event(db, provider, "payment", bank.id, now)
    db.commit()


def attempt_and_pay(engine: Engine, code_secret: str, provider: PaymentProvider, run: RushRun, k: int,
                    now: datetime) -> dict:
    with Session(engine) as db:
        result = run_attempt(db, code_secret, run, k, now)
        if result["order"] is not None:
            pay(db, engine, provider, result["user_id"], result["order"]["order_id"], now)
    return result


def finish(engine: Engine, run: RushRun, state: str, note: str | None = None) -> None:
    with engine.begin() as connection:
        connection.execute(text("UPDATE demo_rush_runs SET state = :state, note = :note WHERE id = :id"),
                           {"state": state, "note": note, "id": run.id})


def clock_moved(engine: Engine, run: RushRun) -> bool:
    with engine.connect() as connection:
        return clock_anchor(connection) != run.anchor


def wait_for(engine: Engine, run: RushRun, moment: datetime) -> bool:
    """Ждать, пока часы демо дойдут до moment. False — часы переставили (или сбросили демо), ждать нечего."""
    checked = time.monotonic()
    while clock.now() < moment:
        if time.monotonic() - checked > ANCHOR_CHECK_SECONDS:
            if clock_moved(engine, run):
                return False
            checked = time.monotonic()
        left = (moment - clock.now()).total_seconds() / max(clock.speed(), 1e-6)   # часы идут и между строками
        time.sleep(min(POLL_SECONDS, max(left, 0.0)))
    return not clock_moved(engine, run)


def run_rest(engine: Engine, code_secret: str, provider: PaymentProvider, run: RushRun, first: int = 2) -> None:
    """Попытки first…20 по расписанию часов демо. Часы переставили посреди наплыва — прогон прерван."""
    try:
        for k in range(first, ATTEMPTS + 1):
            moment = due(run, k)
            if not wait_for(engine, run, moment):
                finish(engine, run, "interrupted", f"Часы переставили во время наплыва: попыток {k - 1} из {ATTEMPTS}")
                return
            attempt_and_pay(engine, code_secret, provider, run, k, moment)
        finish(engine, run, "done")
    except Exception:
        log.exception("Наплыв прерван ошибкой")
        finish(engine, run, "interrupted", "Ошибка во время наплыва - подробности в журнале API")


def start_in_background(engine: Engine, code_secret: str, provider: PaymentProvider, run: RushRun) -> None:
    """Все 20 попыток — в фоновом потоке этого процесса API: запрос «Наплыв» отвечает сразу."""
    threading.Thread(target=copy_context().run, args=(run_rest, engine, code_secret, provider, run, 1), name=f"rush-{run.id}",
                     daemon=True).start()


# --- карточка итогов: всё считает запрос к базе -------------------------------------------------------------------


def latest_run(db: Session):
    return db.execute(text("SELECT * FROM demo_rush_runs ORDER BY id DESC LIMIT 1")).first()


def run_state(run, now_real: datetime) -> str:
    """running без новых попыток дольше 30 секунд — прерван: API перезапустили посреди наплыва."""
    if run.state == "running" and now_real - run.heartbeat_real > STALL:
        return "interrupted"
    return run.state


def summary(db: Session, run_id: int) -> dict:
    """Запросы плана (шаг 11, п. 7): исходы всех попыток и «Только 1-й этаж», заказы по этажам."""
    outcomes = {r.outcome: (r.all_students, r.floor1_only) for r in db.execute(text("""
        SELECT outcome,                                      -- on_time | later | none
               count(*)                          AS all_students,
               count(*) FILTER (WHERE floor1_only) AS floor1_only
          FROM demo_rush_attempts
         WHERE run_id = :run_id
         GROUP BY outcome
    """), {"run_id": run_id})}
    wrong_floor = db.execute(text("""
        SELECT count(*) FROM demo_rush_attempts a JOIN orders o ON o.id = a.order_id
         WHERE a.run_id = :run_id AND a.floor1_only AND o.cafe_id <> 'floor-1'
    """), {"run_id": run_id}).scalar_one()
    floors = dict(db.execute(text("""
        SELECT c.floor, count(*) FROM demo_rush_attempts a
          JOIN orders o ON o.id = a.order_id JOIN cafes c ON c.id = o.cafe_id
         WHERE a.run_id = :run_id GROUP BY c.floor
    """), {"run_id": run_id}).all())
    counts = {name: outcomes.get(name, (0, 0)) for name in ("on_time", "later", "none")}
    return {
        "attempts": sum(all_ for all_, _ in counts.values()),
        "on_time": counts["on_time"][0], "later": counts["later"][0], "none": counts["none"][0],
        "floor1_only": {name: f1 for name, (_, f1) in counts.items()} | {"wrong_floor": wrong_floor},
        "floors": {str(floor): n for floor, n in sorted(floors.items(), reverse=True)},
    }


def card_text(s: dict, wanted: datetime) -> str:
    """«Из 20 попыток: 8 — к 12:10, 7 — позже, но не дальше 12:20, 5 — без заказа. …»"""
    wanted = wanted.astimezone(MSK)
    f1 = s["floor1_only"]
    floor1_tail = "все на этаже 1" if f1["wrong_floor"] == 0 else f"на этаже -1: {f1['wrong_floor']}"
    floors = ", ".join(f"этаж {floor_label(int(floor))} - {n} {orders_word(n)}" for floor, n in s["floors"].items())
    return (f"Из {s['attempts']} попыток: {s['on_time']} - к {wanted:%H:%M}, {s['later']} - позже, "
            f"но не дальше {wanted + ACCEPT:%H:%M}, {s['none']} - без заказа. "
            f"«Только 1-й этаж»: {f1['on_time']} - вовремя, {f1['later']} - позже, {f1['none']} - без заказа, "
            f"{floor1_tail}. {floors[:1].upper() + floors[1:] if floors else 'Заказов нет'}")


def orders_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "заказ"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "заказа"
    return "заказов"


def attempts_view(db: Session, run_id: int) -> list[dict]:
    rows = db.execute(text("""
        SELECT a.attempt, u.pulse_id, a.floor1_only, a.requested_pickup_at, a.offered_pickup_at, a.outcome,
               o.number, c.floor
          FROM demo_rush_attempts a
          JOIN users u ON u.id = a.student_id
          LEFT JOIN orders o ON o.id = a.order_id
          LEFT JOIN cafes c ON c.id = o.cafe_id
         WHERE a.run_id = :run_id ORDER BY a.attempt
    """), {"run_id": run_id}).all()
    return [{"attempt": r.attempt, "student": r.pulse_id, "floor1_only": r.floor1_only,
             "requested": r.requested_pickup_at.isoformat(),
             "offered": None if r.offered_pickup_at is None else r.offered_pickup_at.isoformat(),
             "outcome": r.outcome, "number": r.number, "floor": r.floor} for r in rows]


def rush_view(db: Session, now_real: datetime) -> dict:
    """Последний прогон для панели демо: состояние, итоги и все попытки."""
    run = latest_run(db)
    if run is None:
        return {"run": None}
    s = summary(db, run.id)
    state, note = run_state(run, now_real), run.note
    if state != run.state:
        note = "Наплыв оборвался: API перезапустили. Сделайте сброс и повторите"
    return {
        "run": {"id": run.id, "state": state, "note": note, "started_at": run.started_at.isoformat(),
                "wanted_at": run.wanted_at.isoformat(), "done": s["attempts"], "total": ATTEMPTS},
        "summary": s,
        "text": card_text(s, run.wanted_at),
        "attempts": attempts_view(db, run.id),
    }
