"""現金股利的匯費（理論金額要扣掉；合併匯款只扣一次）。

Revision ID: 0025
Revises: 0024
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0025'
down_revision: str | None = '0024'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('stock_trades') as batch:
        batch.add_column(sa.Column('div_fee', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('stock_trades') as batch:
        batch.drop_column('div_fee')
