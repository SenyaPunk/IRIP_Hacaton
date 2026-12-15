"""Подключение к PostgreSQL: движок SQLAlchemy, фабрика сессий и зависимость get_db.

Транзакцию фиксирует сам маршрут (db.commit()): так видно, где заканчивается каждое изменение.
Если маршрут бросил ошибку, всё, что он успел изменить, откатывается.
"""

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from preorder.clock import MSK


def make_engine(database_url: str) -> Engine:
    # сессия базы — в часовом поясе Москвы: ::date в запросах даёт московскую дату,
    # а timestamptz приходят с +03:00, как их отдаёт API (раздел 10)
    return create_engine(database_url, pool_pre_ping=True, connect_args={"options": f"-c TimeZone={MSK.key}"})


def make_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def psycopg_dsn(database_url: str) -> str:
    """Адрес для прямого соединения psycopg (LISTEN/NOTIFY): без «+psycopg» в схеме."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def get_db(request: Request) -> Iterator[Session]:
    session = request.app.state.sessionmaker()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
