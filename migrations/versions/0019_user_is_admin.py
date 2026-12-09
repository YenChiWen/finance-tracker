"""使用者加上 is_admin：管理員只能進 /admin，不能記帳。

Revision ID: 0019
Revises: 0018
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = '0019'
down_revision: str | None = '0018'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 直接 ADD COLUMN；batch 模式會重建 users，被其他表的外鍵擋住
    op.add_column('users', sa.Column('is_admin', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column('users', 'is_admin')
