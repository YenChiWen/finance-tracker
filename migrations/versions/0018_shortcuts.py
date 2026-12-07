"""shortcuts

Revision ID: 0018
Revises: 0017
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0018'
down_revision: str | None = '0017'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'shortcuts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('name', sa.String(64), nullable=False),
        sa.Column('icon', sa.String(16), nullable=False, server_default='⚡'),
        sa.Column('action', sa.String(16), nullable=False),
        sa.Column('auto', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('sort_order', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('data', sa.Text(), nullable=False, server_default='{}'),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('(CURRENT_TIMESTAMP)')),
    )
    op.create_index('ix_shortcuts_user_id', 'shortcuts', ['user_id'])


def downgrade() -> None:
    op.drop_table('shortcuts')
