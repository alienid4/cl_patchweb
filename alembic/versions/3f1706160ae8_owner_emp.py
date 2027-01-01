"""W18：每筆弱點存負責人員編。

Revision ID: 3f1706160ae8
Revises: 9a32a0cfd7be
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "3f1706160ae8"
down_revision: Union[str, Sequence[str], None] = "9a32a0cfd7be"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLS = (("finding", "owner_emp", 50), ("case_overlay", "owner_emp", 50), ("case_overlay", "owner_emp_for", 100))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table, col, n in _COLS:
        if col not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column(col, sa.String(n)))
    if "ix_finding_owner_emp" not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("finding")}:
        op.create_index("ix_finding_owner_emp", "finding", ["owner_emp"])


def downgrade() -> None:
    # SQLite 3.35 以前沒有 DROP COLUMN（測試機 是 3.34.1）：一律用 batch 重建表，資料與其他索引照搬
    op.drop_index("ix_finding_owner_emp", table_name="finding")
    for table in dict.fromkeys(t for t, _c, _n in _COLS):
        with op.batch_alter_table(table, recreate="always") as b:
            for t, col, _n in _COLS:
                if t == table:
                    b.drop_column(col)
