"""補上常用查詢的複合索引（明細、股票交易、手續費折讓）。

Revision ID: 0022
Revises: 0021
"""
from collections.abc import Sequence

from alembic import op

revision: str = '0022'
down_revision: str | None = '0021'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index('ix_transactions_user_deleted_date', 'transactions', ['user_id', 'deleted_at', 'date'])
    op.create_index('ix_stock_trades_user_date', 'stock_trades', ['user_id', 'date'])
    op.create_index('ix_stock_rebates_user_date', 'stock_rebates', ['user_id', 'date'])


def downgrade() -> None:
    op.drop_index('ix_stock_rebates_user_date', table_name='stock_rebates')
    op.drop_index('ix_stock_trades_user_date', table_name='stock_trades')
    op.drop_index('ix_transactions_user_deleted_date', table_name='transactions')
