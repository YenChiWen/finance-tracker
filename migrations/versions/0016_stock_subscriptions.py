"""stock subscriptions

Revision ID: 0016
Revises: 0015
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0016'
down_revision: str | None = '0015'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'stock_subscriptions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('account_id', sa.Integer(), sa.ForeignKey('accounts.id'), nullable=False),
        sa.Column('symbol', sa.String(16), nullable=False, server_default=''),
        sa.Column('name', sa.String(64), nullable=False, server_default=''),
        sa.Column('count', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('shares', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('price', sa.String(32), nullable=False, server_default=''),
        sa.Column('deducted', sa.Integer(), nullable=False),
        sa.Column('result', sa.String(16), nullable=False, server_default='pending'),
        sa.Column('refund_date', sa.Date(), nullable=True),
        sa.Column('refund', sa.Integer(), nullable=True),
        sa.Column('trade_id', sa.Integer(), sa.ForeignKey('stock_trades.id', ondelete='SET NULL'), nullable=True),
        sa.Column('note', sa.Text(), nullable=False, server_default=''),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.CheckConstraint('deducted > 0 AND count > 0 AND (refund IS NULL OR refund >= 0)', name='ck_subscription_amounts'),
    )
    op.create_index('ix_stock_subscriptions_user_id', 'stock_subscriptions', ['user_id'])
    op.create_index('ix_stock_subscriptions_date', 'stock_subscriptions', ['date'])
    op.create_index('ix_stock_subscriptions_account_id', 'stock_subscriptions', ['account_id'])


def downgrade() -> None:
    op.drop_table('stock_subscriptions')
