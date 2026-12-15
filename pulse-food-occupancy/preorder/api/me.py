"""Профиль, вход и уведомления (шаг 10): «Только 1-й этаж», перемены для «Ко времени», продление токена смены,
ключ VAPID и подписки Web Push студента.

Токен экранов кухни и выдачи хранится на устройстве и продлевается, пока экран открыт: перезагрузка страницы
не требует нового входа. Подписка push привязана к студенту; одна и та же подписка (endpoint) при повторе
обновляется, а не дублируется.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.api.student import timer_fields
from preorder.auth import TokenUser, issue_token, require_role, token_user
from preorder.clock import MSK
from preorder.db import get_db
from preorder.errors import AppError
from preorder.notify.push import push_endpoint_allowed

router = APIRouter(prefix="/api/v1", tags=["me"])


@router.post("/me/token")
def refresh_token(request: Request, user: TokenUser = Depends(token_user)) -> dict:
    """Новый токен для того же входа, пока старый ещё действует."""
    return {"access_token": issue_token(request.app.state.settings, user), "token_type": "bearer",
            "user_id": user.id, "role": user.role, "cafe_id": user.cafe_id}


@router.get("/push/key")
def push_key(request: Request) -> dict:
    """Открытый ключ VAPID для pushManager.subscribe; пустой — push на этом стенде выключен."""
    key = request.app.state.settings.vapid_public_key
    return {"public_key": key or None}


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=1, max_length=200)
    auth: str = Field(min_length=1, max_length=100)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000, pattern=r"^https://")
    keys: PushKeys


class EndpointIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)


@router.post("/me/push-subscriptions", status_code=201)
def save_subscription(body: PushSubscriptionIn, request: Request, user: TokenUser = Depends(require_role("student")),
                      db: Session = Depends(get_db)) -> dict:
    """«Включить уведомления»: подписка браузера сохранена — экран может написать «Можно заблокировать телефон».
    Адрес подписки — только сервер уведомлений браузера: на него потом пишет воркер (защита от SSRF)."""
    if not push_endpoint_allowed(body.endpoint, request.app.state.settings.push_service_hosts):
        raise AppError("validation_error", "Этот браузер присылает неизвестный адрес уведомлений")
    db.execute(
        text("""
            INSERT INTO push_subscriptions (user_id, endpoint, keys, created_at)
            VALUES (:user_id, :endpoint, CAST(:keys AS jsonb), :now)
            ON CONFLICT (endpoint) DO UPDATE SET user_id = EXCLUDED.user_id, keys = EXCLUDED.keys
        """),
        {"user_id": user.id, "endpoint": body.endpoint, "keys": body.keys.model_dump_json(), "now": clock.now()},
    )
    db.commit()
    return {"saved": True}


@router.post("/me/push-subscriptions/delete")
def delete_subscription(body: EndpointIn, user: TokenUser = Depends(require_role("student")),
                        db: Session = Depends(get_db)) -> dict:
    """Студент выключил уведомления на этом телефоне."""
    deleted = db.execute(text("DELETE FROM push_subscriptions WHERE endpoint = :endpoint AND user_id = :user_id"),
                         {"endpoint": body.endpoint, "user_id": user.id}).rowcount
    db.commit()
    return {"deleted": deleted > 0}


@router.get("/me")
def get_me(user: TokenUser = Depends(token_user), db: Session = Depends(get_db)) -> dict:
    """Профиль: роль, кафе сотрудника и «Только 1-й этаж» студента."""
    row = db.execute(text("SELECT pulse_id, role, cafe_id, floor1_only FROM users WHERE id = :id"), {"id": user.id}).first()
    if row is None:
        raise AppError("unauthorized", "Войдите заново")       # токен подписан, но аккаунта уже нет
    return {"user_id": user.id, "account": row.pulse_id, "role": row.role, "cafe_id": row.cafe_id,
            "floor1_only": row.floor1_only}


class SettingsIn(BaseModel):
    floor1_only: bool
    consent: bool = False         # согласие на обработку отметки (раздел 17): без него включить нельзя


@router.patch("/me")
def update_me(body: SettingsIn, user: TokenUser = Depends(require_role("student")), db: Session = Depends(get_db)) -> dict:
    """«Только 1-й этаж»: включается только с согласием; выключение отзывает его, время отзыва сохраняется."""
    if body.floor1_only and not body.consent:
        raise AppError("validation_error", "Чтобы включить «Только 1-й этаж», нужно согласие на обработку отметки")
    now = clock.now()
    if body.floor1_only:
        db.execute(text("UPDATE users SET floor1_only = true, floor1_consent_at = :now, floor1_revoked_at = NULL "
                        "WHERE id = :id"), {"now": now, "id": user.id})
    else:
        db.execute(text("UPDATE users SET floor1_only = false, floor1_revoked_at = CASE WHEN floor1_only THEN :now "
                        "ELSE floor1_revoked_at END WHERE id = :id"), {"now": now, "id": user.id})
    db.commit()
    return get_me(user, db)


@router.get("/breaks")
def get_breaks(user: TokenUser = Depends(token_user), db: Session = Depends(get_db)) -> dict:
    """Перемены на сегодня по расписанию звонков — для «Ко времени»: забрать к началу перемены."""
    today = clock.now().astimezone(MSK).date()
    bells = db.execute(text("SELECT pair, starts_at, ends_at FROM bell_schedule ORDER BY starts_at")).all()
    breaks = []
    for before, after in zip(bells, bells[1:], strict=False):
        starts = datetime.combine(today, before.ends_at, tzinfo=MSK)
        ends = datetime.combine(today, after.starts_at, tzinfo=MSK)
        breaks.append({"after_pair": before.pair, "starts_at": starts.isoformat(), "ends_at": ends.isoformat(),
                       "minutes": int((ends - starts).total_seconds() // 60),
                       "label": f"Перемена {starts:%H:%M}-{ends:%H:%M}"})
    return {"breaks": breaks} | timer_fields()


@router.get("/me/payment-methods")
def payment_methods(user: TokenUser = Depends(require_role("student")), db: Session = Depends(get_db)) -> dict:
    """Сохранённые карты студента для «Оплатить»: только название и номер записи, без данных карты."""
    rows = db.execute(text("SELECT id, title FROM saved_payment_methods WHERE user_id = :id AND revoked_at IS NULL "
                           "ORDER BY id"), {"id": user.id}).all()
    return {"methods": [{"id": r.id, "title": r.title} for r in rows]}
