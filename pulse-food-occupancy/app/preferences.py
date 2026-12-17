"""Выбор корпуса и черновики заказов. Стоимость и доступность проверяет сервис предзаказа."""
import json
import time
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

from app import auth, config
from app.database import get_conn

router = APIRouter(prefix="/api/preferences", tags=["preferences"])


def init_preferences() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_campus (
                username TEXT PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
                campus TEXT NOT NULL REFERENCES campuses(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS student_carts (
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                campus TEXT NOT NULL REFERENCES campuses(id) ON DELETE CASCADE,
                point TEXT NOT NULL,
                revision INTEGER NOT NULL,
                cart TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (username, campus, point)
            );
            """
        )


def _owner(
    request: Request,
    response: Response,
    user: dict = Depends(auth.require_user),
    x_expected_account: str | None = Header(default=None),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Недоступно")
    # В другой вкладке могли сменить аккаунт. Заголовок только проверяет сессию, не задаёт владельца.
    if x_expected_account is not None and x_expected_account != auth.account_id(user):
        raise HTTPException(403, "Аккаунт изменился. Обновите страницу.")
    return user


class CampusChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campus: str = Field(min_length=1, max_length=32)


@router.get("/campus")
def get_campus(user: dict = Depends(_owner)) -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT campus FROM user_campus WHERE username = ?", (user["username"],)).fetchone()
    return {"campus": row["campus"] if row else None}


@router.put("/campus")
def save_campus(body: CampusChoice, user: dict = Depends(_owner)) -> dict:
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM campuses WHERE id = ?", (body.campus,)).fetchone():
            raise HTTPException(404, "Корпус не найден")
        conn.execute(
            "INSERT INTO user_campus (username, campus) VALUES (?, ?) "
            "ON CONFLICT(username) DO UPDATE SET campus = excluded.campus",
            (user["username"], body.campus),
        )
    return {"campus": body.campus}


class CartItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dish_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=80)
    qty: int = Field(strict=True, ge=1, le=20)
    halal: StrictBool = False


class Cart(BaseModel):
    # Фильтр исключённых аллергенов остаётся только во вкладке.
    model_config = ConfigDict(extra="forbid")
    items: list[CartItem] = Field(max_length=256)
    mode: Literal["asap", "scheduled"] = "asap"
    wanted: AwareDatetime | None = None
    earlier: StrictBool = False
    halal: StrictBool = False

    @model_validator(mode="after")
    def unique_dishes(self):
        if len({item.dish_id for item in self.items}) != len(self.items):
            raise ValueError("Укажите общее количество порций для каждого блюда")
        return self


class CartUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=0, le=2**53 - 1)
    cart: Cart


def _student(campus: str, user: dict = Depends(_owner)) -> str:
    if user["role"] != "student":
        raise HTTPException(403, "Корзина доступна только студентам")
    if campus not in config.ORDER_CAMPUS_IDS:
        raise HTTPException(404, "В этом корпусе предзаказ недоступен")
    return user["username"]


@router.get("/carts/{campus}")
def get_carts(campus: str, username: str = Depends(_student)) -> dict:
    """Все корзины корпуса одним запросом, чтобы переключение точек не зависело от скорости сети."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT point, revision, cart FROM student_carts WHERE username = ? AND campus = ? "
            "ORDER BY updated_at DESC",
            (username, campus),
        ).fetchall()
    carts = {row["point"]: {"revision": row["revision"], "cart": json.loads(row["cart"])} for row in rows}
    point = next((key for key, entry in carts.items() if entry["cart"]["items"]), None)
    return {"carts": carts, "point": point}


@router.put("/carts/{campus}/{point}")
def save_cart(campus: str, point: str, body: CartUpdate, username: str = Depends(_student)) -> dict:
    """Первая запись с revision=0. Очистка передаёт пустой список и тоже повышает версию."""
    from preorder.seed import POINTS

    if point not in {p[0] for p in POINTS.get(campus, ())}:
        raise HTTPException(404, "Точка питания не найдена")
    key = (username, campus, point)
    cart = body.cart.model_dump_json()
    with get_conn() as conn:
        if body.revision == 0:
            result = conn.execute(
                "INSERT INTO student_carts (username, campus, point, revision, cart, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT(username, campus, point) DO NOTHING",
                (*key, cart, time.time_ns()),
            )
        else:
            result = conn.execute(
                "UPDATE student_carts SET revision = revision + 1, cart = ?, updated_at = ? "
                "WHERE username = ? AND campus = ? AND point = ? AND revision = ?",
                (cart, time.time_ns(), *key, body.revision),
            )
        if result.rowcount == 0:
            # Повтор того же запроса после потери ответа безопасен. Другие изменения не затираем.
            row = conn.execute(
                "SELECT cart, revision FROM student_carts WHERE username = ? AND campus = ? AND point = ?", key
            ).fetchone()
            if not row or row["revision"] != body.revision + 1 or row["cart"] != cart:
                raise HTTPException(409, "Корзина изменилась на другом устройстве. Обновите страницу.")
    return {"revision": body.revision + 1}
