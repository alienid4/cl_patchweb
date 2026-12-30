"""轉單：記下哪一批讓它「Excel 已追上」與當時清掉的指定值（刪那批要補回）

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-29
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9d0e1f2a3b4'
down_revision: Union[str, Sequence[str], None] = 'b8c9d0e1f2a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _have() -> set:
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns('transfer_item')}


def upgrade() -> None:
    # 服務啟動時可能已經補好欄位，有了就略過
    have = _have()
    if 'synced_batch_id' not in have:
        op.add_column('transfer_item', sa.Column('synced_batch_id', sa.Integer(), nullable=True))
    if 'synced_override' not in have:
        op.add_column('transfer_item', sa.Column('synced_override', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('transfer_item') as t:
        t.drop_column('synced_override')
        t.drop_column('synced_batch_id')
