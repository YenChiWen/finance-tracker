"""asset accounts and value adjustments

允許「價值調整」交易（金額可正可負、沒有分類、沒有轉入帳戶）。
新的帳戶類型（投資、不動產、其他資產）只是 accounts.type 的新值，不需要改結構。

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-19
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AMOUNT = "amount > 0 OR (type = 'adjustment' AND amount != 0)"
NEW_SHAPE = (
    "(type = 'transfer' AND to_account_id IS NOT NULL AND category_id IS NULL)"
    " OR (type = 'adjustment' AND to_account_id IS NULL AND category_id IS NULL)"
    " OR (type IN ('expense', 'income') AND to_account_id IS NULL AND category_id IS NOT NULL)"
)
OLD_AMOUNT = "amount > 0"
OLD_SHAPE = (
    "(type = 'transfer' AND to_account_id IS NOT NULL AND category_id IS NULL)"
    " OR (type != 'transfer' AND to_account_id IS NULL AND category_id IS NOT NULL)"
)


def _replace(amount: str, shape: str) -> None:
    with op.batch_alter_table("transactions", recreate="always") as batch_op:
        batch_op.drop_constraint("ck_tx_amount_positive", type_="check")
        batch_op.drop_constraint("ck_tx_shape", type_="check")
        batch_op.create_check_constraint("ck_tx_amount_positive", amount)
        batch_op.create_check_constraint("ck_tx_shape", shape)


def upgrade() -> None:
    _replace(NEW_AMOUNT, NEW_SHAPE)


def downgrade() -> None:
    op.execute("DELETE FROM transactions WHERE type = 'adjustment'")
    _replace(OLD_AMOUNT, OLD_SHAPE)
