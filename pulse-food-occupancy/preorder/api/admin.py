"""Маршруты администратора. Шаг 4: доля предзаказа кафе; шаг 8: отмена заказа и возврат по жалобе;
шаг 9: поздняя отмена «Готово», «Пакет выдан по ошибке» и экран задач кафе; шаг 10: панель нагрузки,
план заказа и поиск заказа по номеру."""

from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock, idempotency
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, ensure_own_cafe, require_role
from preorder.clock import MSK
from preorder.db import get_db
from preorder.domain.cafes import cafes_view
from preorder.domain.cancel import admin_cancel
from preorder.domain.compensation import compensate, money_view
from preorder.domain.days import lane_cap, recalc_future_windows
from preorder.domain.lateness import mark_misissued
from preorder.domain.load import load_view, order_plan
from preorder.domain.locks import lock_cafe, lock_order
from preorder.domain.menu import dishes_not_fitting
from preorder.domain.shelves import unready
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


class CafeSettingsIn(BaseModel):
    preorder_share: Decimal = Field(gt=0, le=1, max_digits=3, decimal_places=2)   # 0,8 → 4 минуты из 5


@router.patch("/cafes/{cafe_id}")
def update_cafe(cafe_id: str, body: CafeSettingsIn,
                user: TokenUser = Depends(require_role("cafe_admin", "service_admin")),
                db: Session = Depends(get_db)) -> dict:
    """Доля предзаказа: лимит дорожки floor(5 × доля) меняется только в окнах, которые ещё не начались."""
    if user.role == "cafe_admin":
        ensure_own_cafe(user, cafe_id)
    lock_cafe(db, cafe_id)                   # план кафе меняется строго по очереди с заказами
    busy = db.execute(text("SELECT queue_busy FROM cafes WHERE id = :id"), {"id": cafe_id}).scalar()
    if busy is None:
        raise AppError("not_found", "Такого кафе нет")
    cap = lane_cap(body.preorder_share, busy=False)   # блюдо должно помещаться в два окна при обычном лимите
    too_long = dishes_not_fitting(db, cafe_id, cap)
    if too_long:
        share = str(body.preorder_share).replace(".", ",")
        raise AppError("validation_error",
                       f"При доле {share} лимит повара - {cap} мин в окне: "
                       f"{', '.join(too_long)} не помещается в два окна кухни")
    now = clock.now()
    db.execute(text("UPDATE cafes SET preorder_share = :share WHERE id = :id"),
               {"share": body.preorder_share, "id": cafe_id})
    recalc_future_windows(db, cafe_id, lane_cap(body.preorder_share, busy), now)   # при длинной очереди - на 1 меньше
    db.commit()
    return next(cafe for cafe in cafes_view(db, now) if cafe["id"] == cafe_id)


class CancelIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)      # «кафе закрылось раньше» - студент увидит её в push


class CompensationIn(BaseModel):
    item_id: int | None = None                  # позиция, которой не было в пакете; пусто - весь заказ
    qty: int | None = Field(default=None, ge=1)  # сколько порций этой позиции; пусто - все
    reason: str = Field(min_length=3, max_length=200)


def own_order(db: Session, user: TokenUser, order_id: int):
    """Строка заказа своего кафе - под блокировкой: отмены и возвраты одного заказа идут по очереди."""
    order = lock_order(db, order_id)
    if order is None:
        raise AppError("not_found", "Заказ не найден")
    ensure_own_cafe(user, order.cafe_id)
    return order


@router.post("/orders/{order_id}/cancel")
def cancel_cafe_order(order_id: int, body: CancelIn, request: Request,
                      user: TokenUser = Depends(require_role("cafe_admin")),
                      db: Session = Depends(get_db)) -> JSONResponse:
    """Отмена заказа кафе с причиной: вернётся остаток с учётом возвратов, которые уже прошли или в обработке."""
    reason = " ".join(body.reason.split())
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id, "reason": reason})
    if idem.replay is not None:
        return idem.replay
    order = own_order(db, user, order_id)
    refunded = admin_cancel(db, order, user.id, reason, clock.now())
    return idem.save(200, money_view(db, order_id) | {"refund_rub": refunded})


@router.post("/orders/{order_id}/refund")
def refund_after_issue(order_id: int, body: CompensationIn, request: Request,
                       user: TokenUser = Depends(require_role("cafe_admin")),
                       db: Session = Depends(get_db)) -> JSONResponse:
    """Возврат по жалобе после выдачи: компенсация за позицию или за весь заказ, деньги - обычной сверкой."""
    reason = " ".join(body.reason.split())
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json") | {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    order = own_order(db, user, order_id)
    refunded = compensate(db, order, user.id, body.item_id, body.qty, reason, clock.now())
    return idem.save(200, money_view(db, order_id) | {"refund_rub": refunded})


@router.post("/orders/{order_id}/unready")
def unready_late(order_id: int, request: Request, user: TokenUser = Depends(require_role("cafe_admin")),
                 db: Session = Depends(get_db)) -> JSONResponse:
    """Отменить «Готово» позже 2 минут, пока заказ не выдан: снова «Готовится», ячейка и приглашение сняты."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    back = unready(db, own_order(db, user, order_id), f"cafe_admin:{user.id}", clock.now(), by_admin=True)
    return idem.save(200, {"order_id": back.id, "number": back.number, "status": back.status})


@router.post("/orders/{order_id}/misissued")
def misissued(order_id: int, request: Request, user: TokenUser = Depends(require_role("cafe_admin")),
              db: Session = Depends(get_db)) -> JSONResponse:
    """Пакет этого заказа выдали другому: пометка для кассира, заказ готовится заново и первым."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    result = mark_misissued(db, own_order(db, user, order_id), user.id, clock.now())
    return idem.save(200, result)


@router.get("/tasks")
def get_tasks(user: TokenUser = Depends(require_role("cafe_admin")), db: Session = Depends(get_db)) -> dict:
    """Экран задач кафе: два отказа банка, второй платёж, «Пакет выдан по ошибке» - открытые задачи."""
    rows = db.execute(
        text("""
            SELECT t.id, t.kind, t.order_id, o.number, t.amount_rub, t.reason, t.created_at
              FROM admin_tasks t JOIN orders o ON o.id = t.order_id
             WHERE o.cafe_id = :cafe_id AND t.done_at IS NULL
             ORDER BY t.created_at, t.id
        """),
        {"cafe_id": user.cafe_id},
    ).all()
    return {"tasks": [{"id": r.id, "kind": r.kind, "order_id": r.order_id, "number": r.number,
                       "amount_rub": r.amount_rub, "reason": r.reason, "created_at": r.created_at.isoformat()}
                      for r in rows]}


@router.post("/tasks/{task_id}/done")
def task_done(task_id: int, user: TokenUser = Depends(require_role("cafe_admin")), db: Session = Depends(get_db)) -> dict:
    """Задача выполнена: кто и когда - в самой задаче."""
    done = db.execute(
        text("""
            UPDATE admin_tasks t SET done_at = :now, done_by = :admin
              FROM orders o
             WHERE t.id = :id AND o.id = t.order_id AND o.cafe_id = :cafe_id AND t.done_at IS NULL
            RETURNING t.id
        """),
        {"id": task_id, "now": clock.now(), "admin": user.id, "cafe_id": user.cafe_id},
    ).first()
    if done is None:
        raise AppError("not_found", "Открытой задачи с таким номером в вашем кафе нет")
    db.commit()
    return {"id": task_id, "done": True}


def visible_cafes(db: Session, user: TokenUser) -> list[str]:
    """Администратор сервиса видит оба кафе, администратор кафе - своё."""
    if user.role == "service_admin":
        return list(db.execute(text("SELECT id FROM cafes ORDER BY floor DESC")).scalars())
    return [user.cafe_id]


@router.get("/load")
def get_load(user: TokenUser = Depends(require_role("service_admin", "cafe_admin")),
             db: Session = Depends(get_db)) -> dict:
    """Панель нагрузки: окна по дорожкам поваров, интервалы выдачи, «Закрыт для новых», «Сверх лимита»."""
    return load_view(db, visible_cafes(db, user), clock.now()) | timer_fields()


@router.get("/orders/{order_id}/plan")
def get_order_plan(order_id: int, user: TokenUser = Depends(require_role("service_admin", "cafe_admin")),
                   db: Session = Depends(get_db)) -> dict:
    """Минуты повара и интервал выдачи заказа - панель их подсвечивает."""
    return order_plan(db, order_id, visible_cafes(db, user))


@router.get("/orders")
def find_order(number: int = Query(ge=1), user: TokenUser = Depends(require_role("cafe_admin")),
               db: Session = Depends(get_db)) -> dict:
    """Заказ своего кафе по номеру за сегодня: состав, деньги и что с ним можно сделать на экране задач."""
    today = clock.now().astimezone(MSK).date()        # день заказа - по Москве, как номер заказа
    order = db.execute(
        text("""
            SELECT o.id, o.number, o.status, o.cafe_id, o.total_rub, o.shelf_code, o.ready_at, o.misissued_at,
                   s.starts_at, s.ends_at
              FROM orders o JOIN pickup_slots s ON s.id = o.pickup_slot_id
             WHERE o.order_date = :today AND o.number = :number AND o.cafe_id = :cafe_id
        """),
        {"today": today, "number": number, "cafe_id": user.cafe_id},
    ).first()
    if order is None:
        raise AppError("not_found", f"Заказа № {number} сегодня в вашем кафе нет")
    items = db.execute(
        text("SELECT id, name_snapshot, qty, price_snapshot, state FROM order_items WHERE order_id = :id ORDER BY id"),
        {"id": order.id},
    ).all()
    money = money_view(db, order.id)
    # «Вернуть деньги» не предлагаем, когда по жалобам уже вернули всё выданное: повтор всё равно отклонится.
    issued_rub = sum(i.price_snapshot * i.qty for i in items if i.state == "active")
    compensated_rub = sum(c["amount_rub"] for c in money["compensations"])
    return {
        "order_id": order.id, "number": order.number, "status": order.status, "total_rub": order.total_rub,
        "shelf_code": order.shelf_code, "pickup_from": order.starts_at.isoformat(),
        "pickup_to": order.ends_at.isoformat(), "misissued": order.misissued_at is not None,
        "items": [{"item_id": i.id, "name": i.name_snapshot, "qty": i.qty, "price_rub": i.price_snapshot,
                   "state": i.state} for i in items],
        "money": money,
        "can_cancel": order.status not in ("issued", "cancelled", "expired", "not_picked_up"),
        "can_refund": order.status == "issued" and compensated_rub < issued_rub,
        "can_unready": order.status == "ready",
        "can_mark_misissued": order.status == "ready",
    } | timer_fields()
