"""Табло у стойки (шаг 9; поток событий — шаг 10): номера «Готовится» и «Можно забирать».

Табло входа не требует: в ответе только номера заказов и пометка «к 12:40», без данных студентов.
"""

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.api.student import timer_fields
from preorder.db import get_db
from preorder.domain.shelves import board_view
from preorder.errors import AppError

router = APIRouter(prefix="/api/v1/board", tags=["board"])


@router.get("/{cafe_id}")
def get_board(cafe_id: str, db: Session = Depends(get_db)) -> dict:
    """Текущий список табло; поток /board/{cafe_id}/stream (шаг 10) начинает с него же."""
    if db.execute(text("SELECT 1 FROM cafes WHERE id = :id"), {"id": cafe_id}).first() is None:
        raise AppError("not_found", "Кафе не найдено")
    return board_view(db, cafe_id, clock.now()) | timer_fields()
