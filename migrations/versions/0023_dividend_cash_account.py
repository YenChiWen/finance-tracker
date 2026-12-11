"""現金股利可以存到別的帳戶；自動產生的投入本金記住是哪一筆股利產生的。

Revision ID: 0023
Revises: 0022
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0023'
down_revision: str | None = '0022'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('stock_trades') as batch:
        batch.add_column(sa.Column('cash_account_id', sa.Integer(), nullable=True))
        batch.create_foreign_key('fk_stock_trades_cash_account', 'accounts', ['cash_account_id'], ['id'])
    with op.batch_alter_table('stock_deposits') as batch:
        batch.add_column(sa.Column('trade_id', sa.Integer(), nullable=True))
        batch.create_foreign_key('fk_stock_deposits_trade', 'stock_trades', ['trade_id'], ['id'],
                                 ondelete='CASCADE')
        batch.create_index('ix_stock_deposits_trade_id', ['trade_id'])


def downgrade() -> None:
    with op.batch_alter_table('stock_deposits') as batch:
        batch.drop_index('ix_stock_deposits_trade_id')
        batch.drop_constraint('fk_stock_deposits_trade', type_='foreignkey')
        batch.drop_column('trade_id')
    with op.batch_alter_table('stock_trades') as batch:
        batch.drop_constraint('fk_stock_trades_cash_account', type_='foreignkey')
        batch.drop_column('cash_account_id')
