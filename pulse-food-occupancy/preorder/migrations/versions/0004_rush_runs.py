"""Шаг 11: прогоны «Наплыва перед переменой» — состояние прогона для карточки итогов и панели демо.

Попытки пишутся в demo_rush_attempts (миграция 0002), а здесь — сам прогон: когда начат по часам демо, к какой
перемене студенты просят заказ, идёт он, закончен или прерван (часы переставили посреди наплыва или API
перезапустили). Без этой строки карточка не отличила бы «ещё идёт» от «оборвался на 12-й попытке».

Revision ID: 0004
Revises: 0003
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE demo_rush_runs (
          id bigserial PRIMARY KEY,
          started_at timestamptz NOT NULL,             -- первая попытка по часам демо: 11:55:00
          wanted_at timestamptz NOT NULL,              -- начало ближайшей перемены: 12:10
          state text NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'done', 'interrupted')),
          note text,                                   -- почему прерван
          heartbeat_real timestamptz NOT NULL          -- настоящее время последней попытки: прогон жив?
        )
    """)
    op.execute("""
        ALTER TABLE demo_rush_attempts
          ADD CONSTRAINT demo_rush_attempts_run FOREIGN KEY (run_id) REFERENCES demo_rush_runs ON DELETE CASCADE
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE demo_rush_attempts DROP CONSTRAINT demo_rush_attempts_run")
    op.execute("DROP TABLE demo_rush_runs")
