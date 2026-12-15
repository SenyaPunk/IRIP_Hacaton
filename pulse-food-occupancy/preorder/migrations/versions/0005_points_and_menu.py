"""Точки питания и ассортимент.

Точка — то, что выбирает студент: «Юник», «Панда-кафе», «Столовая». У точки одна или несколько стоек с кухней
(таблица cafes): у Юника две стойки на этажах 1 и −1 с общим меню, у Панда-кафе и Столовой по одной. Заказ
по-прежнему собирается и выдаётся в одном кафе, а точка ограничивает, между какими кафе выбирает планировщик.

Блюдам добавлены категория и фото, чтобы администратор кафе мог сам добавлять позиции в меню. Фото хранится
в базе корпуса рядом с меню: так оно переносится вместе с данными стенда и не требует отдельного хранилища.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

CATEGORIES = "'hot', 'soup', 'salad', 'snack', 'dessert', 'drink'"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE points (
          id text PRIMARY KEY,                         -- unik, panda, canteen
          name text NOT NULL,
          about text,                                  -- подпись под названием: «Азиатская кухня · 1 этаж»
          position int NOT NULL DEFAULT 0              -- порядок на экране студента
        )
    """)
    op.execute("ALTER TABLE cafes ADD COLUMN point_id text REFERENCES points")
    op.execute(f"""
        ALTER TABLE dishes ADD COLUMN category text NOT NULL DEFAULT 'hot'
          CHECK (category IN ({CATEGORIES}))
    """)  # noqa: S608 — в SQL только константа модуля
    op.execute("UPDATE dishes SET category = 'drink' WHERE id IN ('tea-black', 'mors', 'coffee')")
    op.execute("UPDATE dishes SET category = 'snack' WHERE id IN ('sandwich-chicken', 'croissant', 'apple-puff')")
    op.execute("UPDATE dishes SET category = 'soup' WHERE id = 'soup-day'")
    op.execute("""
        CREATE TABLE dish_photos (
          dish_id text PRIMARY KEY REFERENCES dishes ON DELETE CASCADE,
          mime text NOT NULL CHECK (mime IN ('image/jpeg', 'image/png', 'image/webp')),
          data bytea NOT NULL CHECK (octet_length(data) <= 2097152),
          updated_at timestamptz NOT NULL
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE dish_photos")
    op.execute("ALTER TABLE dishes DROP COLUMN category")
    op.execute("ALTER TABLE cafes DROP COLUMN point_id")
    op.execute("DROP TABLE points")
