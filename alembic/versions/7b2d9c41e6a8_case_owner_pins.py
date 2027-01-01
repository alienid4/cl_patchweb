"""W32-E：承辦疊加層記住「來源是誰時，改成誰」。

Revision ID: 7b2d9c41e6a8
Revises: 3f1706160ae8
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "7b2d9c41e6a8"
down_revision: Union[str, Sequence[str], None] = "3f1706160ae8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if "owner_pins" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("case_overlay")}:
        op.add_column("case_overlay", sa.Column("owner_pins", sa.JSON()))


def downgrade() -> None:
    # SQLite 3.35 以前沒有 DROP COLUMN（測試機 是 3.34.1）：用 batch 重建表
    with op.batch_alter_table("case_overlay", recreate="always") as b:
        b.drop_column("owner_pins")
