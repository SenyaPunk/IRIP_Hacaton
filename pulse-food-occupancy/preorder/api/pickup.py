"""Маршруты стойки выдачи (шаг 9): скан, «Выдать», «Убрал с Б-3» и список стойки.

Выдать заказ можно только по коду: QR или номер заказа вместе с 6-значным кодом. Номер на пакете помогает
найти заказ, но права на выдачу не даёт (раздел 7).
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from preorder import clock, idempotency
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, require_role
from preorder.db import get_db
from preorder.domain import pickup, shelves

router = APIRouter(prefix="/api/v1/pickup", tags=["pickup"])


class CodeIn(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=64)     # QR: «PF1» и 26 символов
    number: int | None = Field(default=None, ge=1)                          # или номер заказа…
    short_code: str | None = Field(default=None, pattern=r"^\d{6}$")        # …и 6-значный код с экрана студента

    @model_validator(mode="after")
    def qr_or_manual(self):
        qr = self.code is not None and self.number is None and self.short_code is None
        manual = self.code is None and self.number is not None and self.short_code is not None
        if not (qr or manual):
            raise ValueError("Нужен QR-код или номер заказа вместе с 6-значным кодом")
        return self

    def to_code(self) -> pickup.Code:
        if self.code is not None:
            return pickup.Code(qr=self.code)
        return pickup.Code(number=self.number, short_code=self.short_code)


def secret(request: Request) -> str:
    return request.app.state.settings.code_secret


@router.post("/scan")
def post_scan(body: CodeIn, request: Request, user: TokenUser = Depends(require_role("cashier")),
              db: Session = Depends(get_db)) -> dict:
    """Скан ничего не гасит: ячейка, пакеты, состав — или причина отказа со своим текстом."""
    result = pickup.scan(db, request.app.state.engine, secret(request), user.cafe_id, user.id, body.to_code(),
                         clock.now())
    db.rollback()
    return result


@router.post("/{order_id}/issue")
def post_issue(order_id: int, body: CodeIn, request: Request, user: TokenUser = Depends(require_role("cashier")),
               db: Session = Depends(get_db)) -> JSONResponse:
    """«Выдать № 184» с тем же кодом, что сканировали: одна успешная выдача."""
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json") | {"order_id": order_id})
    if idem.replay is not None:
        return idem.replay
    result = pickup.issue(db, request.app.state.engine, secret(request), order_id, user.cafe_id, user.id,
                          body.to_code(), clock.now())
    return idem.save(200, result)


@router.post("/shelves/{code}/clear")
def post_clear(code: str, request: Request, user: TokenUser = Depends(require_role("cashier")),
               db: Session = Depends(get_db)) -> JSONResponse:
    """«Убрал с Б-3»: ячейка после «Не забран», отмены или смены ячейки снова свободна."""
    idem = idempotency.begin(db, request, user.id, {"code": code})
    if idem.replay is not None:
        return idem.replay
    result = shelves.clear_shelf(db, user.cafe_id, code, f"{user.role}:{user.id}", clock.now())
    return idem.save(200, result)


@router.get("/queue")
def get_queue(user: TokenUser = Depends(require_role("cashier")), db: Session = Depends(get_db)) -> dict:
    """Готовые и оплаченные заказы своего кафе и задачи «Снимите пакет»."""
    return pickup.pickup_queue(db, user.cafe_id, clock.now()) | timer_fields()
