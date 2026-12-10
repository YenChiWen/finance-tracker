"""股票手續費折讓：券商退回的手續費，算進股票總報酬。

Revision ID: 0021
Revises: 0020
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = '0021'
down_revision: str | None = '0020'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'stock_rebates',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('account_id', sa.Integer(), sa.ForeignKey('accounts.id'), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('amount', sa.Integer(), nullable=False),
        sa.Column('note', sa.Text(), nullable=False, server_default=''),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.CheckConstraint('amount > 0', name='ck_stock_rebate_amount'),
    )
    op.create_index('ix_stock_rebates_user_id', 'stock_rebates', ['user_id'])
    op.create_index('ix_stock_rebates_account_id', 'stock_rebates', ['account_id'])
    op.create_index('ix_stock_rebates_date', 'stock_rebates', ['date'])


def downgrade() -> None:
    op.drop_table('stock_rebates')
