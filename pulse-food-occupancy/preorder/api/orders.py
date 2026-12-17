"""Варианты и заказ (шаги 6, 8): POST /quotes, POST /orders, GET /orders/{id}, POST /orders/{id}/cancel.

quotes не пишет в базу ничего, кроме снятия устаревшей отметки длинной очереди (шаг 11); orders перепроверяет выбранный вариант в одной транзакции и принимает
Idempotency-Key: повтор «Оформить» возвращает тот же заказ и тот же код. Частоту quotes ограничивает Nginx.
"""

import json
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from preorder import clock, idempotency
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, require_role
from preorder.clock import real_now
from preorder.db import get_db
from preorder.domain.cancel import student_cancel
from preorder.domain.locks import lock_order
from preorder.domain.occupancy import crowded, expire_stale_queues, free_shares
from preorder.domain.orders import OrderRequest, create_order, order_view, orders_list
from preorder.domain.pickup import pickup_ticket
from preorder.domain.routing import CartItem, choose_option, load_offers, load_student, option_view
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1", tags=["orders"])

QUOTE_TTL = timedelta(seconds=60)


class CartItemIn(BaseModel):
    dish_id: str = Field(min_length=1, max_length=64)
    qty: int = Field(ge=1, le=20)
    halal: bool = False                       # требование «халяль» у строки: из вкладки «Халяль» или «Нужен халяль»


class QuoteIn(BaseModel):
    items: list[CartItemIn] = Field(min_length=1)
    mode: Literal["asap", "scheduled"] = "asap"
    wanted: AwareDatetime | None = None       # «Ко времени»: желаемый интервал
    allow_earlier: bool = False               # «Можно раньше»
    dine: Literal["takeaway"] = "takeaway"     # только на вынос: заказ «В зале» не принимается
    exclude_allergens: list[str] = Field(default_factory=list, max_length=20)   # нигде не сохраняется
    cart_version: int | None = None           # экран показывает только ответ с последней версией корзины
    point: str | None = Field(default=None, min_length=1, max_length=32)   # точка питания: Юник, Панадас-кафе…

    @model_validator(mode="after")
    def wanted_for_scheduled(self):
        if self.mode == "scheduled" and self.wanted is None:
            raise ValueError("Для «Ко времени» нужен желаемый интервал")
        return self

    def cart(self) -> list[CartItem]:
        return [CartItem(item.dish_id, item.qty, item.halal) for item in self.items]


class OrderIn(QuoteIn):
    cafe_id: str = Field(min_length=1, max_length=64)
    pickup_from: AwareDatetime                # выбранный вариант
    shown_total_rub: int = Field(gt=0)        # сумма, которую видел студент: цена могла измениться


@router.post("/quotes")
def post_quotes(body: QuoteIn, user: TokenUser = Depends(require_role("student")),
                db: Session = Depends(get_db), schedule: bool = False) -> dict:
    """Время и кафе для всей корзины без резерва: основной и запасной варианты или мешающие позиции.

    С schedule=true также возвращает время начала всех доступных интервалов сегодня.
    Перед расчётом снимается устаревшая отметка длинной очереди (шаг 11): очередь не приходила 45 секунд —
    лимит дорожки снова обычный. Других записей quotes не делает."""
    now = clock.now()
    if expire_stale_queues(db, real_now(), now):
        db.commit()
    items = body.cart()
    dine_in = body.dine == "dine_in"
    available = set() if schedule else None
    options, blocking = choose_option(db, items, load_student(db, user.id), body.mode, body.wanted, now,
                                      body.allow_earlier, dine_in, frozenset(body.exclude_allergens), available,
                                      point=body.point)
    offers = load_offers(db, now)
    shares = free_shares(db, real_now(), now) if dine_in else {}
    result = timer_fields() | {
        "valid_until": (now + QUOTE_TTL).isoformat(),
        "options": [option_view(cafe, option, items, offers) | {"hall_crowded": crowded(shares.get(cafe.id))}
                    for cafe, option in options],
        "blocking_items": blocking,
        "cart_version": body.cart_version,
    }
    if available is not None:
        result["available_slots"] = [t.isoformat() for t in sorted(available)]
    return result


@router.post("/orders", status_code=201)
def post_order(body: OrderIn, request: Request, user: TokenUser = Depends(require_role("student")),
               db: Session = Depends(get_db)) -> JSONResponse:
    """«Оформить»: заказ, резерв до срока оплаты и QR-код. Код хранится зашифрованным, чтобы показать его снова."""
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json"), keep_response=True)
    if idem.replay is not None:
        return with_fresh_timer(idem.replay)
    req = OrderRequest(
        items=body.cart(), mode=body.mode, wanted=body.wanted, allow_earlier=body.allow_earlier,
        dine_in=body.dine == "dine_in", exclude_allergens=frozenset(body.exclude_allergens),
        cafe_id=body.cafe_id, pickup_from=body.pickup_from, shown_total_rub=body.shown_total_rub, point=body.point,
    )
    order = create_order(db, request.app.state.settings.code_secret, load_student(db, user.id), req, clock.now())
    return idem.save(201, order | timer_fields())


def with_fresh_timer(replay: JSONResponse) -> JSONResponse:
    """Повтор отдаёт сохранённый ответ, но с текущими server_now и clock_speed: таймер оплаты не врёт."""
    body = json.loads(replay.body)
    return JSONResponse(body | timer_fields(), status_code=replay.status_code)


@router.get("/orders")
def get_orders(user: TokenUser = Depends(require_role("student")), db: Session = Depends(get_db)) -> dict:
    """«Мои заказы» и бейдж на плитке «Питание»: активные заказы сверху, затем прошлые."""
    orders = orders_list(db, user.id)
    return {"orders": orders, "active": sum(o["active"] for o in orders)} | timer_fields()


@router.get("/orders/{order_id}")
def get_order(order_id: int, user: TokenUser = Depends(require_role("student")),
              db: Session = Depends(get_db)) -> dict:
    """Мой заказ: статус, интервал, этаж, состав, срок оплаты и вопрос студенту — без QR-токена."""
    return order_view(db, order_id, user.id) | timer_fields()


@router.post("/orders/{order_id}/cancel")
def cancel_my_order(order_id: int, request: Request, user: TokenUser = Depends(require_role("student")),
                    db: Session = Depends(get_db)) -> JSONResponse:
    """Отмена до «Начать»: резерв снимается, оплаченное возвращается тем же способом. Повтор с ключом — тот же ответ."""
    idem = idempotency.begin(db, request, user.id, {"order_id": order_id})
    if idem.replay is not None:
        return with_fresh_timer(idem.replay)
    order = lock_order(db, order_id)                # две отмены одного заказа — строго по очереди
    if order is None or order.user_id != user.id:
        raise AppError("not_found", "Заказ не найден")
    student_cancel(db, order, clock.now())
    return idem.save(200, order_view(db, order_id, user.id) | timer_fields())


@router.get("/orders/{order_id}/pickup-token")
def get_pickup_ticket(order_id: int, request: Request, user: TokenUser = Depends(require_role("student")),
                      db: Session = Depends(get_db)) -> JSONResponse:
    """Тот же QR и тот же шестизначный код активного заказа. Сменить код нельзя."""
    ticket = pickup_ticket(db, request.app.state.settings.code_secret, user.id, order_id)
    return JSONResponse(ticket, headers={"Cache-Control": "private, no-store"})
