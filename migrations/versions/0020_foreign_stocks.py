"""外國股票：股票紀錄加上幣別、零碎股、匯率與原幣金額；交割戶加上外國股票的交割方式。

Revision ID: 0020
Revises: 0019
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = '0020'
down_revision: str | None = '0019'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 直接 ADD COLUMN（batch 模式會重建資料表，被其他表的外鍵擋住）；現有資料都是台股，用預設值
    op.add_column('stock_trades', sa.Column('currency', sa.String(3), nullable=False, server_default='TWD'))
    op.add_column('stock_trades', sa.Column('units', sa.String(32), nullable=True))
    op.add_column('stock_trades', sa.Column('fx_rate', sa.String(32), nullable=False, server_default=''))
    op.add_column('stock_trades', sa.Column('fx_amount', sa.Integer(), nullable=True))
    op.add_column('stock_trades', sa.Column('fx_fee', sa.Integer(), nullable=True))
    op.add_column('stock_trades', sa.Column('fx_tax', sa.Integer(), nullable=True))
    op.add_column('accounts', sa.Column('stock_settle', sa.String(8), nullable=False, server_default='TWD'))


def downgrade() -> None:
    for col in ('fx_tax', 'fx_fee', 'fx_amount', 'fx_rate', 'units', 'currency'):
        op.drop_column('stock_trades', col)
    op.drop_column('accounts', 'stock_settle')
