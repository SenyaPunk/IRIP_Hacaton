"""Шаг 3: остальные таблицы раздела 12 с ограничениями и служебные таблицы демо.

Порядок — как в плане (cafes, users и idempotency_keys уже создала миграция 0001). Время — timestamptz,
деньги — целые рубли. Ограничения — последняя линия защиты: минута повара не занимается дважды, второй
платёж не засчитывается, у студента не бывает двух неоплаченных резервов.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = [
    "cafe_hours", "cafe_shifts", "bell_schedule", "dishes", "cafe_menu", "kitchen_windows", "pickup_slots",
    "orders", "shelves", "order_counters", "order_items", "kitchen_segments", "payments", "order_decisions",
    "refunds", "compensations", "saved_payment_methods", "receipts", "pickup_tokens", "pickup_attempts",
    "order_events", "outbox", "admin_tasks", "push_subscriptions", "occupancy_readings", "occupancy_hourly",
    "sim_operations", "demo_rush_attempts",
]


def upgrade() -> None:
    # В переносной сборке PostgreSQL нет btree_gist. Два замкнутых одноточечных
    # диапазона пересекаются ровно тогда, когда их значения равны. Так сохраняем
    # проверку пересечения минут у одного повара в одном кафе на уровне СУБД.
    op.execute("CREATE TYPE cafe_range AS RANGE (subtype = text)")

    # пакетов в заказе: один пакет на каждые items_per_bag порций, считая витрину (docs/decisions.md, решение 18)
    op.execute("ALTER TABLE cafes ADD COLUMN items_per_bag int NOT NULL DEFAULT 4 CHECK (items_per_bag > 0)")

    op.execute("""
        CREATE TABLE cafe_hours (                      -- график кафе по дням недели
          cafe_id text NOT NULL REFERENCES cafes,
          weekday int NOT NULL CHECK (weekday BETWEEN 1 AND 7),   -- 1 — понедельник
          opens_at time NOT NULL,
          closes_at time NOT NULL CHECK (closes_at > opens_at),
          PRIMARY KEY (cafe_id, weekday)
        )
    """)
    op.execute("""
        CREATE TABLE cafe_shifts (                     -- поваров на смене: из этого строятся дорожки
          id bigserial PRIMARY KEY,
          cafe_id text NOT NULL REFERENCES cafes,
          starts_at time NOT NULL,
          ends_at time NOT NULL CHECK (ends_at > starts_at),
          cooks int NOT NULL CHECK (cooks >= 0)
        )
    """)
    op.execute("""
        CREATE TABLE bell_schedule (                   -- звонки: из них перемены для «Ко времени»
          pair int PRIMARY KEY,
          starts_at time NOT NULL,
          ends_at time NOT NULL CHECK (ends_at > starts_at)
        )
    """)
    op.execute("""
        CREATE TABLE dishes (
          id text PRIMARY KEY,                         -- sandwich-chicken, tea-black, …
          name text NOT NULL,
          description text,
          photo_url text
        )
    """)
    op.execute("""
        CREATE TABLE cafe_menu (
          cafe_id text NOT NULL REFERENCES cafes,
          dish_id text NOT NULL REFERENCES dishes,
          price_rub int NOT NULL CHECK (price_rub > 0),          -- цена своя в каждом кафе
          allergens text[] NOT NULL DEFAULT '{}',                -- рецепты в двух кафе могут различаться
          item_kind text NOT NULL CHECK (item_kind IN ('cook', 'stock')),   -- stock: готовое с витрины
          work_min int NOT NULL CHECK (work_min >= 0),
          lead_min int NOT NULL,
          ready_hold_min int NOT NULL CHECK (ready_hold_min >= 0),   -- допустимое ожидание до конца интервала выдачи
          in_menu boolean NOT NULL DEFAULT true,    -- блюдо в меню насовсем; дневной сброс его не трогает
          available boolean NOT NULL DEFAULT true,  -- стоп-лист на день
          daily_quota int CHECK (daily_quota >= 0), -- порции под предзаказ; у витрины — выделенная часть выкладки
          sold int NOT NULL DEFAULT 0 CHECK (sold >= 0),
          reserved int NOT NULL DEFAULT 0 CHECK (reserved >= 0),
          quota_date date,                          -- день, за который считаются sold и reserved; другой день — ноль
          halal_confirmed_by bigint REFERENCES users, halal_confirmed_at timestamptz,
          PRIMARY KEY (cafe_id, dish_id),
          CHECK ((item_kind = 'stock') = (work_min = 0)),   -- у витрины нет минут повара, у блюда по заказу есть
          CHECK (lead_min >= work_min)
        )
    """)
    op.execute("""
        CREATE TABLE kitchen_windows (
          id bigserial PRIMARY KEY,
          cafe_id text NOT NULL REFERENCES cafes,
          starts_at timestamptz NOT NULL,
          ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
          lanes int NOT NULL CHECK (lanes >= 0),                 -- поваров на смене
          lane_cap_min int NOT NULL CHECK (lane_cap_min BETWEEN 0 AND 5),   -- floor(5 × доля): в тестовых данных 4
          UNIQUE (cafe_id, starts_at)
        )
    """)
    op.execute("""
        CREATE TABLE pickup_slots (
          id bigserial PRIMARY KEY,
          cafe_id text NOT NULL REFERENCES cafes,
          starts_at timestamptz NOT NULL,
          ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
          counter_cap int NOT NULL CHECK (counter_cap >= 0),
          counter_used int NOT NULL DEFAULT 0 CHECK (counter_used >= 0),   -- план: лимит проверяется при брони;
                                                 -- после его снижения занятое может быть больше
          shelf_used int NOT NULL DEFAULT 0 CHECK (shelf_used >= 0),       -- ячейки полки, занятые в этом интервале по плану
          UNIQUE (cafe_id, starts_at)
        )
    """)
    op.execute("""
        CREATE TABLE orders (
          id bigserial PRIMARY KEY,
          order_date date NOT NULL,
          number int NOT NULL CHECK (number > 0),
          user_id bigint NOT NULL REFERENCES users,
          cafe_id text NOT NULL REFERENCES cafes,
          pickup_slot_id bigint NOT NULL REFERENCES pickup_slots,
          requested_pickup_at timestamptz,    -- что просил студент: нужно для итогов демо
          status text NOT NULL CHECK (status IN ('awaiting_payment', 'paid', 'awaiting_decision', 'cooking',
                                                 'ready', 'issued', 'expired', 'cancelled', 'not_picked_up')),
          mode text NOT NULL CHECK (mode IN ('asap', 'scheduled')),
          dine_in boolean NOT NULL,
          total_rub int NOT NULL CHECK (total_rub > 0),
          reserve_until timestamptz NOT NULL, -- срок оплаты
          start_cook_at timestamptz NOT NULL, -- первая закреплённая минута
          paid_at timestamptz, cooking_at timestamptz, ready_at timestamptz,
          issued_at timestamptz, issued_by bigint REFERENCES users,
          shelf_code text, bags int NOT NULL DEFAULT 1 CHECK (bags > 0), cancel_reason text,
          early_slot_id bigint REFERENCES pickup_slots,   -- позвали раньше: приглашение в текущий интервал (раздел 7)
          hold_until timestamptz NOT NULL,    -- конец хранения: от позднего из «конец интервала» и «Готово»
          cancel_until timestamptz,           -- после переноса: до этого момента отмена с полным возвратом
          ticket_version int NOT NULL DEFAULT 1,   -- растёт при «Новый код»
          misissued_at timestamptz,           -- пакет этого заказа выдали другому
          UNIQUE (order_date, number)         -- общая нумерация двух кафе
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_unpaid_reserve ON orders (user_id) WHERE status = 'awaiting_payment'")
    op.execute("CREATE INDEX orders_cafe_status ON orders (cafe_id, status)")
    op.execute("CREATE INDEX orders_user ON orders (user_id, order_date)")
    op.execute("""
        CREATE TABLE shelves (                -- после orders: у ячейки внешний ключ на заказ
          cafe_id text NOT NULL REFERENCES cafes,
          code text NOT NULL,                 -- А-1…А-30, Б-1…Б-30
          order_id bigint REFERENCES orders,
          state text NOT NULL DEFAULT 'free' CHECK (state IN ('free', 'occupied', 'to_remove')),
          PRIMARY KEY (cafe_id, code),
          CHECK (state <> 'occupied' OR order_id IS NOT NULL),   -- занятая ячейка знает свой заказ
          CHECK (state <> 'free' OR order_id IS NULL)
        )
    """)
    op.execute("""
        CREATE TABLE order_counters (         -- общая нумерация двух кафе на день
          order_date date PRIMARY KEY,
          last_number int NOT NULL CHECK (last_number >= 0)
        )
    """)
    op.execute("""
        CREATE TABLE order_items (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders ON DELETE CASCADE,
          dish_id text NOT NULL REFERENCES dishes,
          name_snapshot text NOT NULL,                 -- название, цена, вид, минуты и ожидание — копией из cafe_menu
          price_snapshot int NOT NULL CHECK (price_snapshot > 0),
          qty int NOT NULL CHECK (qty > 0),
          item_kind text NOT NULL CHECK (item_kind IN ('cook', 'stock')),
          work_min int NOT NULL CHECK (work_min >= 0),
          lead_min int NOT NULL,
          ready_hold_min int NOT NULL CHECK (ready_hold_min >= 0),
          halal_required boolean NOT NULL DEFAULT false,   -- требование студента из строки корзины
          state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'unavailable', 'removed')),
          set_aside_at timestamptz,                    -- «Отложил»: витринные порции отложены для заказа
          CHECK ((item_kind = 'stock') = (work_min = 0))
        )
    """)
    op.execute("CREATE INDEX order_items_order ON order_items (order_id)")
    op.execute("""
        CREATE TABLE kitchen_segments (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders ON DELETE CASCADE,
          order_item_id bigint REFERENCES order_items ON DELETE CASCADE,   -- пусто у сборки
          cafe_id text NOT NULL REFERENCES cafes,
          lane int NOT NULL CHECK (lane >= 1),
          starts_at timestamptz NOT NULL,
          ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
          kind text NOT NULL CHECK (kind IN ('dish', 'assembly')),
          EXCLUDE USING gist (
            cafe_range(cafe_id, cafe_id, '[]') WITH &&,
            int8range(lane, lane, '[]') WITH &&,
            tstzrange(starts_at, ends_at) WITH &&
          )
        )
    """)
    op.execute("CREATE INDEX kitchen_segments_order ON kitchen_segments (order_id)")
    op.execute("""
        CREATE TABLE payments (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders,
          provider text NOT NULL CHECK (provider IN ('simulator', 'yookassa')),
          provider_payment_id text,                    -- пусто, пока банк не ответил: попытка сохраняется до запроса
          idempotency_key text NOT NULL UNIQUE,        -- Idempotence-Key запроса к банку
          amount_rub int NOT NULL CHECK (amount_rub > 0),
          method text NOT NULL CHECK (method IN ('sbp', 'bank_card', 'saved_card')),
          status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'canceled')),
          applied boolean NOT NULL DEFAULT false,      -- засчитан заказу
          created_at timestamptz NOT NULL,             -- попытка сохранена до вызова банка
          confirmed_at timestamptz,                    -- подтверждение у провайдера
          closed_at timestamptz,                       -- попытку закрыли: поздний успех по ней только возвращается
          UNIQUE (provider, provider_payment_id)
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_applied_payment ON payments (order_id) WHERE applied")
    op.execute("CREATE INDEX payments_pending ON payments (created_at) WHERE status = 'pending'")
    op.execute("""
        CREATE TABLE order_decisions (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders,
          kind text NOT NULL CHECK (kind IN ('late_payment', 'item_unavailable', 'keep_both_orders')),
          version int NOT NULL DEFAULT 1,                 -- растёт при новой нехватке; ответ — только с текущей версией
          items jsonb,                                    -- каких позиций и сколько порций не хватает
          payment_id bigint REFERENCES payments,          -- о каком платеже вопрос (поздняя оплата)
          proposed_pickup_slot_id bigint REFERENCES pickup_slots,
          default_choice text NOT NULL,
          opened_at timestamptz NOT NULL,                 -- первая нехватка: дальше 5 минут от неё вопрос не продлевается
          expires_at timestamptz NOT NULL,
          status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'defaulted', 'closed')),
          choice text, decided_at timestamptz, decided_by text
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_open_decision ON order_decisions (order_id) WHERE status = 'open'")
    op.execute("CREATE INDEX order_decisions_due ON order_decisions (expires_at) WHERE status = 'open'")
    op.execute("""
        CREATE TABLE refunds (
          id bigserial PRIMARY KEY,
          payment_id bigint NOT NULL REFERENCES payments,
          order_item_id bigint REFERENCES order_items,
          provider_refund_id text UNIQUE,
          amount_rub int NOT NULL CHECK (amount_rub > 0),
          reason text NOT NULL,
          status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'canceled')),
          attempt int NOT NULL DEFAULT 1 CHECK (attempt >= 1),
          created_at timestamptz NOT NULL              -- опрос: возврат без уведомления дольше 20 секунд
        )
    """)
    op.execute("""
        CREATE TABLE compensations (                   -- возврат по жалобе после выдачи: входит в «положено»
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders,
          order_item_id bigint REFERENCES order_items,
          amount_rub int NOT NULL CHECK (amount_rub > 0),
          reason text NOT NULL,
          approved_by bigint NOT NULL REFERENCES users,
          created_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE saved_payment_methods (
          id bigserial PRIMARY KEY,
          user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
          provider_method_id text NOT NULL,            -- только ID способа оплаты; номера карты нет
          title text NOT NULL,
          consent_at timestamptz NOT NULL,
          revoked_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE receipts (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders,
          payment_id bigint REFERENCES payments,
          refund_id bigint REFERENCES refunds,
          kind text NOT NULL CHECK (kind IN ('demo', 'prepayment', 'full_payment', 'refund')),
          amount_rub int NOT NULL CHECK (amount_rub > 0),
          provider_receipt_id text,
          status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'canceled')),
          url text
        )
    """)
    op.execute("""
        CREATE TABLE pickup_tokens (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders ON DELETE CASCADE,
          token_hash text NOT NULL,                    -- SHA-256 токена; самого токена в базе нет
          short_code_hash text NOT NULL,               -- HMAC 6-значного кода с секретом сервера
          created_at timestamptz NOT NULL,
          used_at timestamptz,
          revoked_at timestamptz,
          manual_attempts int NOT NULL DEFAULT 0 CHECK (manual_attempts >= 0),
          manual_locked_until timestamptz
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_token_hash ON pickup_tokens (token_hash)")
    # «Новый код»: старый гаснет, новый выпускается — действующий код у заказа один
    op.execute("CREATE UNIQUE INDEX one_active_token ON pickup_tokens (order_id) WHERE used_at IS NULL AND revoked_at IS NULL")
    # 6-значный код проверяется только вместе с номером заказа и хранится как HMAC,
    # поэтому коды разных заказов могут совпадать: уникальный индекс на них не нужен
    op.execute("""
        CREATE TABLE pickup_attempts (                 -- ручной ввод кода: ошибки по заказу и по терминалу
          id bigserial PRIMARY KEY,
          cafe_id text NOT NULL REFERENCES cafes,
          cashier_id bigint NOT NULL REFERENCES users,
          order_id bigint REFERENCES orders,
          ok boolean NOT NULL,
          created_at timestamptz NOT NULL
        )
    """)
    op.execute("CREATE INDEX pickup_attempts_cashier ON pickup_attempts (cashier_id, created_at)")
    op.execute("""
        CREATE TABLE order_events (
          id bigserial PRIMARY KEY,
          order_id bigint NOT NULL REFERENCES orders ON DELETE CASCADE,
          from_status text,
          to_status text NOT NULL,
          actor text NOT NULL,
          created_at timestamptz NOT NULL
        )
    """)
    op.execute("CREATE INDEX order_events_order ON order_events (order_id, id)")
    op.execute("""
        CREATE TABLE outbox (
          id bigserial PRIMARY KEY,
          kind text NOT NULL,                          -- push, create_refund, receipt, …
          payload jsonb NOT NULL,
          created_at timestamptz NOT NULL,
          attempts int NOT NULL DEFAULT 0,
          next_try_at timestamptz NOT NULL,
          done_at timestamptz,
          last_error text
        )
    """)
    op.execute("CREATE INDEX outbox_due ON outbox (next_try_at) WHERE done_at IS NULL")
    op.execute("""
        CREATE TABLE admin_tasks (                     -- два отказа банка, жалоба после выдачи, поздняя отмена «Готово»
          id bigserial PRIMARY KEY,
          kind text NOT NULL,
          order_id bigint REFERENCES orders,
          amount_rub int,
          reason text NOT NULL,
          created_at timestamptz NOT NULL,
          done_at timestamptz,
          done_by bigint REFERENCES users
        )
    """)
    op.execute("""
        CREATE TABLE push_subscriptions (
          id bigserial PRIMARY KEY,
          user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
          endpoint text NOT NULL UNIQUE,
          keys jsonb NOT NULL,                         -- p256dh и auth из PushSubscription
          created_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE occupancy_readings (              -- замеры зала: только числа
          id bigserial PRIMARY KEY,
          hall_code text NOT NULL,
          measured_at timestamptz NOT NULL,
          received_at timestamptz NOT NULL,
          capacity int NOT NULL CHECK (capacity > 0),
          occupied int NOT NULL CHECK (occupied >= 0 AND occupied <= capacity),
          queue_len int CHECK (queue_len >= 0)
        )
    """)
    op.execute("CREATE INDEX occupancy_readings_hall ON occupancy_readings (hall_code, measured_at DESC)")
    op.execute("""
        CREATE TABLE occupancy_hourly (                -- почасовые итоги для «Когда людно» (пилот)
          hall_code text NOT NULL,
          hour timestamptz NOT NULL,
          avg_occupied numeric NOT NULL,
          max_occupied int NOT NULL,
          avg_queue numeric,
          PRIMARY KEY (hall_code, hour)
        )
    """)
    op.execute("""
        CREATE TABLE sim_operations (                  -- операции симулятора банка (только демо)
          id text PRIMARY KEY,                         -- ID у «провайдера»: sim-pay-…, sim-ref-…
          kind text NOT NULL CHECK (kind IN ('payment', 'refund')),
          idempotency_key text NOT NULL UNIQUE,        -- повтор запроса с тем же ключом возвращает ту же операцию
          amount_rub int NOT NULL CHECK (amount_rub > 0),
          status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'canceled')),
          payment_id text REFERENCES sim_operations,   -- у возврата: какой платёж возвращаем
          metadata jsonb NOT NULL DEFAULT '{}',        -- номер заказа и т. п.
          created_at timestamptz NOT NULL,
          confirmed_at timestamptz
        )
    """)
    op.execute("""
        CREATE TABLE demo_rush_attempts (              -- попытки «Наплыва перед переменой»: итоги можно проверить
          run_id bigint NOT NULL,
          attempt int NOT NULL CHECK (attempt BETWEEN 1 AND 20),
          student_id bigint NOT NULL REFERENCES users,
          floor1_only boolean NOT NULL,
          requested_pickup_at timestamptz NOT NULL,
          offered_pickup_at timestamptz,
          outcome text NOT NULL CHECK (outcome IN ('on_time', 'later', 'none')),
          order_id bigint REFERENCES orders,
          PRIMARY KEY (run_id, attempt)
        )
    """)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
    op.execute("ALTER TABLE cafes DROP COLUMN items_per_bag")
    op.execute("DROP TYPE cafe_range")
