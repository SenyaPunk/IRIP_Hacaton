"""Ассортимент: администратор кафе добавляет позиции в меню своей точки, меняет их и загружает фото.

Администратор кафе работает со своей точкой (у Юника меню общее для этажей 1 и −1), администратор сервиса
указывает кафе в параметре cafe. Фото блюда открывается без входа: его показывает меню студента.
"""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock, idempotency
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, require_role
from preorder.clock import real_now
from preorder.db import get_db
from preorder.domain import assortment
from preorder.domain.locks import lock_cafe
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1", tags=["assortment"])
ADMINS = ("cafe_admin", "service_admin")
Category = Literal["hot", "soup", "salad", "snack", "dessert", "drink"]


def admin_cafe(user: TokenUser, cafe: str | None) -> str:
    """Кафе, с меню которого работает администратор: своё у админа кафе, выбранное у админа сервиса."""
    if user.role == "cafe_admin":
        if cafe is not None and cafe != user.cafe_id:
            raise AppError("forbidden", "Нет доступа к другому кафе")
        return user.cafe_id
    if cafe is None:
        raise AppError("validation_error", "Укажите кафе")
    return cafe


class DishCreateIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=200)
    category: Category
    price_rub: int = Field(ge=1, le=5000)
    item_kind: Literal["cook", "stock"]          # cook — готовят по заказу, stock — готовое с витрины
    work_min: int | None = Field(default=None, ge=1, le=30)
    lead_min: int | None = Field(default=None, ge=1, le=60)
    ready_hold_min: int | None = Field(default=None, ge=0, le=240)
    daily_quota: int | None = Field(default=None, ge=0, le=10000)
    allergens: list[str] = Field(default_factory=list, max_length=10)
    halal: bool = False

    @model_validator(mode="after")
    def cook_minutes(self):
        if not self.name.strip():
            raise ValueError("Укажите название")
        if self.item_kind == "cook" and self.work_min is None:
            raise ValueError("Для блюда по заказу укажите минуты работы повара")
        return self


class DishPatchIn(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=200)
    category: Category | None = None
    price_rub: int | None = Field(default=None, ge=1, le=5000)
    item_kind: Literal["cook", "stock"] | None = None
    work_min: int | None = Field(default=None, ge=1, le=30)
    lead_min: int | None = Field(default=None, ge=1, le=60)
    ready_hold_min: int | None = Field(default=None, ge=0, le=240)
    daily_quota: int | None = Field(default=None, ge=0, le=10000)
    clear_quota: bool = False
    allergens: list[str] | None = Field(default=None, max_length=10)
    halal: bool | None = None
    in_menu: bool | None = None                  # false — снять с продажи, true — вернуть в меню

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set:
            raise ValueError("Нечего менять")
        for field in self.model_fields_set - {"description", "daily_quota"}:
            if getattr(self, field) is None:
                raise ValueError(f"Поле {field} нельзя очистить")
        if self.name is not None and len(self.name.strip()) < 2:
            raise ValueError("В названии блюда должно быть хотя бы два символа")
        if "daily_quota" in self.model_fields_set and self.daily_quota is None:
            self.clear_quota = True
        return self


@router.get("/admin/menu")
def get_assortment(cafe: str | None = None, user: TokenUser = Depends(require_role(*ADMINS)),
                   db: Session = Depends(get_db)) -> dict:
    """Меню точки: позиции в продаже и снятые, категории, аллергены и предел минут повара."""
    return assortment.assortment(db, admin_cafe(user, cafe)) | timer_fields()


@router.post("/admin/menu", status_code=201)
def post_dish(body: DishCreateIn, request: Request, cafe: str | None = None,
              user: TokenUser = Depends(require_role(*ADMINS)), db: Session = Depends(get_db)) -> JSONResponse:
    """Новая позиция сразу во всех кафе точки. Повтор с тем же Idempotency-Key не создаст вторую."""
    cafe_id = admin_cafe(user, cafe)
    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json") | {"cafe": cafe_id})
    if idem.replay is not None:
        return idem.replay
    lock_cafe(db, cafe_id)
    item = assortment.create_dish(db, cafe_id, user.id, body.model_dump(), clock.now())
    return idem.save(201, item)


@router.patch("/admin/menu/{dish_id}")
def patch_dish(dish_id: str, body: DishPatchIn, cafe: str | None = None,
               user: TokenUser = Depends(require_role(*ADMINS)), db: Session = Depends(get_db)) -> dict:
    """Изменить позицию, снять её с продажи или вернуть в меню."""
    cafe_id = admin_cafe(user, cafe)
    lock_cafe(db, cafe_id)
    item = assortment.update_dish(db, cafe_id, dish_id, user.id, body.model_dump(exclude_unset=True), clock.now())
    db.commit()
    return item


@router.put("/admin/menu/{dish_id}/photo")
async def put_photo(dish_id: str, request: Request, cafe: str | None = None,
                    user: TokenUser = Depends(require_role(*ADMINS)), db: Session = Depends(get_db)) -> dict:
    """Фото позиции: тело запроса — сама картинка (JPEG, PNG или WebP, до 2 МБ)."""
    cafe_id = admin_cafe(user, cafe)
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > assortment.PHOTO_MAX_BYTES:
        raise AppError("validation_error", "Фото - не больше 2 МБ")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > assortment.PHOTO_MAX_BYTES:
            raise AppError("validation_error", "Фото - не больше 2 МБ")

    def save() -> dict:
        item = assortment.save_photo(db, cafe_id, dish_id, bytes(data), real_now())
        db.commit()
        return item

    return await run_in_threadpool(save)


@router.delete("/admin/menu/{dish_id}/photo")
def delete_photo(dish_id: str, cafe: str | None = None, user: TokenUser = Depends(require_role(*ADMINS)),
                 db: Session = Depends(get_db)) -> dict:
    item = assortment.delete_photo(db, admin_cafe(user, cafe), dish_id)
    db.commit()
    return item


@router.get("/dishes/{dish_id}/photo")
def get_photo(dish_id: str, db: Session = Depends(get_db)) -> Response:
    """Фото блюда для меню. Адрес содержит версию, поэтому браузер может хранить картинку долго."""
    row = db.execute(text("SELECT mime, data FROM dish_photos WHERE dish_id = :dish"), {"dish": dish_id}).first()
    if row is None:
        raise AppError("not_found", "Фото нет")
    return Response(bytes(row.data), media_type=row.mime,
                    headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"})
