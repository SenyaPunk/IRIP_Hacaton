"""Маршруты кухни (шаг 9): очередь, «Начать», «Начать партию», «Отложил», «Нет в наличии», «Готово»,
смена ячейки, отмена «Готово», опоздание, стоп-лист и «Закончилось совсем».

Если планшет кухни не на связи, кассир этого кафе выполняет тот же набор (раздел 15), а в журнал пишется,
кто нажал. Стоп-лист, квота и «Опаздываем» — только повар. Все действия принимают Idempotency-Key: повторное
нажатие после потерянного ответа ничего не меняет и не вычитает порции второй раз.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock, idempotency
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, ensure_own_cafe, require_role
from preorder.clock import MSK
from preorder.db import get_db
from preorder.domain import kitchen, lateness, shelves
from preorder.domain.locks import lock_order
from preorder.domain.shortage import report_shortage
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1/kitchen", tags=["kitchen"])

KITCHEN = ("cook", "cashier")


def actor(user: TokenUser) -> str:
    return f"{user.role}:{user.id}"


def own_order(db: Session, user: TokenUser, order_id: int):
    """Строка заказа своего кафе под блокировкой: переходы одного заказа идут по очереди."""
    order = lock_order(db, order_id)
    if order is None:
        raise AppError("not_found", "Заказ не найден")
    ensure_own_cafe(user, order.cafe_id)
    return order


def brief(db: Session, order_id: int) -> dict:
    """Заказ после действия: экран кухни перечитает очередь по SSE, а ответ сразу показывает итог."""
    row = db.execute(text("SELECT id, number, status, shelf_code, hold_until, cancel_until FROM orders WHERE id = :id"),
                     {"id": order_id}).one()
    return {"order_id": row.id, "number": row.number, "status": row.status, "shelf_code": row.shelf_code,
            "hold_until": row.hold_until.isoformat(),
            "cancel_until": None if row.cancel_until is None else row.cancel_until.isoformat()}


@router.get("/queue")
def get_queue(user: TokenUser = Depends(require_role(*KITCHEN)), db: Session = Depends(get_db)) -> dict:
    """Очередь своего кафе по колонкам, список «Отложите», сводка партии и окна «Сверх лимита»."""
    return kitchen.kitchen_queue(db, user.cafe_id, clock.now()) | timer_fields()


@router.post("/orders/{order_id}/start")
def post_start(order_id: int, request: Request, user: TokenUser = Depends(require_role(*KITCHEN)),
               db: Session = Depends(get_db)) -> JSONResponse:
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    kitchen.start(db, own_order(db, user, order_id), actor(user), clock.now())
    return idem.save(200, brief(db, order_id))


class BatchIn(BaseModel):
    pickup_from: AwareDatetime | None = None     # интервал партии; пусто — ближайший из сводки


@router.post("/batches/start")
def post_batch(request: Request, body: BatchIn | None = None, user: TokenUser = Depends(require_role(*KITCHEN)),
               db: Session = Depends(get_db)) -> JSONResponse:
    """«Начать партию»: только заказы, чья первая минута наступила; остальные остаются в «Позже»."""
    body = body or BatchIn()
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json"))
    if idem.replay is not None:
        return idem.replay
    started = kitchen.start_batch(db, user.cafe_id, body.pickup_from, actor(user), clock.now())
    return idem.save(200, {"started": [brief(db, order_id) for order_id in started]})


@router.post("/orders/{order_id}/set-aside")
def post_set_aside(order_id: int, request: Request, user: TokenUser = Depends(require_role(*KITCHEN)),
                   db: Session = Depends(get_db)) -> JSONResponse:
    """«Отложил»: витринные порции заказа отложены для него."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    kitchen.set_aside(db, own_order(db, user, order_id), actor(user), clock.now())
    return idem.save(200, brief(db, order_id))


class UnavailableIn(BaseModel):
    missing_qty: int = Field(ge=1, le=20)          # «чай: не хватает 1 из 2»


@router.post("/orders/{order_id}/items/{item_id}/unavailable")
def post_unavailable(order_id: int, item_id: int, body: UnavailableIn, request: Request,
                     user: TokenUser = Depends(require_role(*KITCHEN)), db: Session = Depends(get_db)) -> JSONResponse:
    """«Нет в наличии»: вопрос студенту о составе или, если не осталось ничего, отмена с полным возвратом."""
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json") | {"order_id": order_id,
                                                                                    "item_id": item_id})
    if idem.replay is not None:
        return idem.replay
    order = own_order(db, user, order_id)
    result = report_shortage(db, order.id, user.cafe_id, item_id, body.missing_qty, actor(user), clock.now())
    return idem.save(200, brief(db, order_id) | result)


@router.post("/orders/{order_id}/ready")
def post_ready(order_id: int, request: Request, user: TokenUser = Depends(require_role(*KITCHEN)),
               db: Session = Depends(get_db)) -> JSONResponse:
    """«Готово», когда пакет уже в ячейке: студенту — время выдачи, а если у стойки есть место — приглашение."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    shelves.ready(db, own_order(db, user, order_id), actor(user), clock.now())
    return idem.save(200, brief(db, order_id))


class ShelfIn(BaseModel):
    shelf_code: str = Field(min_length=3, max_length=8)   # «Б-4»


@router.post("/orders/{order_id}/shelf")
def post_shelf(order_id: int, body: ShelfIn, request: Request, user: TokenUser = Depends(require_role(*KITCHEN)),
               db: Session = Depends(get_db)) -> JSONResponse:
    """Сменить ячейку: назначенная физически занята, она получает задачу «Снимите пакет»."""
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json") | {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    code = body.shelf_code.strip().upper().replace("A", "А").replace("B", "Б")   # латиница со сканера — в кириллицу
    shelves.change_shelf(db, own_order(db, user, order_id), code, actor(user), clock.now())
    return idem.save(200, brief(db, order_id))


@router.post("/orders/{order_id}/unready")
def post_unready(order_id: int, request: Request, user: TokenUser = Depends(require_role(*KITCHEN)),
                 db: Session = Depends(get_db)) -> JSONResponse:
    """Отменить ошибочное «Готово» в течение 2 минут; позже — администратор кафе."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    shelves.unready(db, own_order(db, user, order_id), actor(user), clock.now())
    return idem.save(200, brief(db, order_id))


@router.post("/orders/{order_id}/delay")
def post_delay(order_id: int, request: Request, user: TokenUser = Depends(require_role("cook")),
               db: Session = Depends(get_db)) -> JSONResponse:
    """Кухня не успевает к плану: новые минуты от текущего момента, при смене интервала — push студенту."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    result = lateness.replan_late(db, own_order(db, user, order_id), actor(user), clock.now())
    return idem.save(200, brief(db, order_id) | result)


@router.get("/menu")
def get_stop_list(user: TokenUser = Depends(require_role(*KITCHEN)), db: Session = Depends(get_db)) -> dict:
    """Стоп-лист и квоты своего кафе на сегодня."""
    return {"items": kitchen.stop_list(db, user.cafe_id, clock.now().astimezone(MSK).date())} | timer_fields()


class DishIn(BaseModel):
    available: bool | None = None               # false — стоп-лист на сегодня
    daily_quota: int | None = Field(default=None, ge=0)
    clear_quota: bool = False                   # снять квоту совсем

    @model_validator(mode="after")
    def something(self):
        if self.available is None and self.daily_quota is None and not self.clear_quota:
            raise ValueError("Укажите available, daily_quota или clear_quota")
        return self


@router.patch("/menu/{dish_id}")
def patch_dish(dish_id: str, body: DishIn, user: TokenUser = Depends(require_role("cook")),
               db: Session = Depends(get_db)) -> dict:
    """Стоп-лист и квота блюда: в меню блюдо становится серым с причиной и уходит из расчёта вариантов."""
    result = kitchen.update_dish(db, user.cafe_id, dish_id, body.available, body.daily_quota, body.clear_quota,
                                 clock.now().astimezone(MSK).date())
    db.commit()
    return result


@router.post("/menu/{dish_id}/unavailable")
def post_dish_sold_out(dish_id: str, request: Request, user: TokenUser = Depends(require_role(*KITCHEN)),
                       db: Session = Depends(get_db)) -> JSONResponse:
    """«Закончилось совсем»: стоп-лист и вопрос во всех оплаченных и не начатых заказах кафе."""
    idem = idempotency.begin(db, request, user.id, {"dish_id": dish_id})
    if idem.replay is not None:
        return idem.replay
    result = kitchen.dish_sold_out(db, user.cafe_id, dish_id, actor(user), clock.now())
    return idem.save(200, result)
