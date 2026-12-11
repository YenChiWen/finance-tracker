"""現金股利記除息日、每股配息，和用除息日前一天持股算出的理論金額。

Revision ID: 0024
Revises: 0023
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0024'
down_revision: str | None = '0023'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('stock_trades') as batch:
        batch.add_column(sa.Column('ex_date', sa.Date(), nullable=True))
        batch.add_column(sa.Column('div_per_share', sa.String(32), nullable=False, server_default=''))
        batch.add_column(sa.Column('div_expected', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('stock_trades') as batch:
        batch.drop_column('div_expected')
        batch.drop_column('div_per_share')
        batch.drop_column('ex_date')
