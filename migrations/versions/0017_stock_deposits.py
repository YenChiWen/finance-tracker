"""stock deposits (principal)

Revision ID: 0017
Revises: 0016
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0017'
down_revision: str | None = '0016'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'stock_deposits',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('account_id', sa.Integer(), sa.ForeignKey('accounts.id'), nullable=False),
        sa.Column('date', sa.Date(), nullable=True),
        sa.Column('amount', sa.Integer(), nullable=False),
        sa.Column('note', sa.Text(), nullable=False, server_default=''),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.CheckConstraint('amount <> 0', name='ck_stock_deposit_amount'),
    )
    op.create_index('ix_stock_deposits_user_id', 'stock_deposits', ['user_id'])
    op.create_index('ix_stock_deposits_account_id', 'stock_deposits', ['account_id'])


def downgrade() -> None:
    op.drop_table('stock_deposits')
