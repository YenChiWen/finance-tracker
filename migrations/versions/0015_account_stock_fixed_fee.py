"""account stock fixed fee

Revision ID: 0015
Revises: 0014
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0015'
down_revision: str | None = '0014'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('accounts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('stock_fixed_fee', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('accounts', schema=None) as batch_op:
        batch_op.drop_column('stock_fixed_fee')
