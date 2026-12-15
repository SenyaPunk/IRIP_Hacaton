"""Шаг 9: журнал действий без смены статуса — «Отложил», «Нет в наличии», смена ячейки, «Новый код».

Раздел 17: «Журнал действий. Кто начал, выдал или отменил заказ — для разбора спорных случаев». Переходы
статуса уже пишутся в order_events; действия кухни и стойки, которые статус не меняют, пишутся туда же
с from_status = to_status и названием действия в action. У перехода статуса action пустой.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE order_events ADD COLUMN action text")


def downgrade() -> None:
    op.execute("ALTER TABLE order_events DROP COLUMN action")
