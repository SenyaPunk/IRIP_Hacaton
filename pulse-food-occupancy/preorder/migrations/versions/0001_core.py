"""Шаг 2: кафе, пользователи, часы демо и ключи повторов.

Эти таблицы нужны уже каркасу сервера: вход (users, cafes), clock.now() (demo_clock) и Idempotency-Key
(idempotency_keys). Остальные таблицы раздела 12 создаёт миграция шага 3 (docs/decisions.md, решение 12).

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE cafes (
          id text PRIMARY KEY,                       -- floor-1, floor-minus-1
          name text NOT NULL,
          floor int NOT NULL,
          counter_label text NOT NULL,               -- стойка выдачи: А, Б
          accepting boolean NOT NULL DEFAULT true,
          paused_until timestamptz,
          merchant_id text,                          -- магазин у платёжного провайдера
          hall_code text,                            -- зал в модуле занятости (раздел 13)
          assembly_by_cook boolean NOT NULL DEFAULT true,
          preorder_share numeric(3, 2) NOT NULL CHECK (preorder_share > 0 AND preorder_share <= 1),
          queue_busy boolean NOT NULL DEFAULT false, -- длинная очередь у кассы
          queue_seen_at timestamptz,                 -- время последнего замера очереди
          counter_cap int NOT NULL CHECK (counter_cap > 0),        -- пакетов на интервал выдачи
          shelf_cells int NOT NULL CHECK (shelf_cells >= 0),
          hold_min int NOT NULL CHECK (hold_min >= 0),             -- срок хранения после конца интервала или «Готово»
          max_cook_items int NOT NULL CHECK (max_cook_items > 0),  -- порций блюд по заказу в одном заказе
          max_bags int NOT NULL CHECK (max_bags > 0)               -- пакетов в одном заказе
        )
    """)
    op.execute("""
        CREATE TABLE users (
          id bigserial PRIMARY KEY,
          pulse_id text NOT NULL UNIQUE,             -- ID из «Пульса»; в демо — имя тестового аккаунта
          email text,
          role text NOT NULL CHECK (role IN ('student', 'cook', 'cashier', 'cafe_admin', 'service_admin')),
          cafe_id text REFERENCES cafes,             -- кафе сотрудника
          floor1_only boolean NOT NULL DEFAULT false,
          floor1_consent_at timestamptz,
          floor1_revoked_at timestamptz,
          CHECK ((role IN ('cook', 'cashier', 'cafe_admin')) = (cafe_id IS NOT NULL)),
          CHECK (NOT floor1_only OR floor1_consent_at IS NOT NULL)    -- «Только 1-й этаж» — с согласия студента
        )
    """)
    op.execute("""
        CREATE TABLE demo_clock (                    -- часы демо: одна строка; нет строки — обычное время
          id boolean PRIMARY KEY DEFAULT true CHECK (id),
          anchor_real timestamptz NOT NULL,          -- настоящее время в момент установки
          anchor_demo timestamptz NOT NULL,          -- время демо в тот же момент
          speed double precision NOT NULL CHECK (speed > 0)
        )
    """)
    # любое изменение часов будит все процессы: оба процесса API и воркер перечитывают часы сразу
    op.execute("""
        CREATE FUNCTION notify_demo_clock() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          PERFORM pg_notify('demo_clock', '');
          RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER demo_clock_changed AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON demo_clock
          FOR EACH STATEMENT EXECUTE FUNCTION notify_demo_clock()
    """)
    op.execute("""
        CREATE TABLE idempotency_keys (
          key text NOT NULL,
          user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
          request_hash text NOT NULL,                -- метод, путь и тело: тот же ключ с другим запросом — 422
          response jsonb,                            -- код ответа и тело; токен и код в нём — только шифром
          created_at timestamptz NOT NULL,
          PRIMARY KEY (user_id, key)                 -- ключи разных пользователей не пересекаются
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE idempotency_keys")
    op.execute("DROP TRIGGER demo_clock_changed ON demo_clock")
    op.execute("DROP FUNCTION notify_demo_clock()")
    op.execute("DROP TABLE demo_clock")
    op.execute("DROP TABLE users")
    op.execute("DROP TABLE cafes")
