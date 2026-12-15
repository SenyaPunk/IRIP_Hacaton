"""Маршруты студента. Шаг 4: кафе и меню; варианты, заказ и оплата добавят шаги 6–8."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from preorder import clock
from preorder.auth import TokenUser, token_user
from preorder.db import get_db
from preorder.domain.cafes import cafes_view, points_view
from preorder.domain.menu import menu_view

router = APIRouter(prefix="/api/v1", tags=["student"])


def timer_fields() -> dict:
    """server_now и clock_speed: экран ведёт таймеры как server_now + прошедшее × clock_speed."""
    fields = {"server_now": clock.now().isoformat(), "clock_speed": clock.speed()}
    if until := clock.temporary_until():
        fields["temporary_until"] = until.isoformat()
    return fields


@router.get("/cafes")
def get_cafes(user: TokenUser = Depends(token_user), db: Session = Depends(get_db)) -> dict:
    """Кафе: этаж, стойка, открыто ли, принимает ли заказы, последняя и ближайшая выдача, замер зала.
    points — точки питания (Юник, Панда-кафе, Столовая) и их кафе: студент выбирает точку, а не стойку."""
    return timer_fields() | {"cafes": cafes_view(db, clock.now()), "points": points_view(db)}


@router.get("/menu")
def get_menu(cafe: str | None = None, halal: bool = False,
             user: TokenUser = Depends(token_user), db: Session = Depends(get_db)) -> dict:
    """Меню с ценами и наличием по кафе; halal=true — вкладка «Халяль», cafe — меню одного кафе."""
    return timer_fields() | {"items": menu_view(db, clock.now(), cafe_id=cafe, halal_only=halal)}
