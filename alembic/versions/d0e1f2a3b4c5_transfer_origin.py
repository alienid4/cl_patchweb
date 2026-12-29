"""轉單：另存轉單當下資安 Excel 的原值（比對基準之一）

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd0e1f2a3b4c5'
down_revision: Union[str, Sequence[str], None] = 'c9d0e1f2a3b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 服務啟動時可能已經補好欄位，有了就略過
    have = {c['name'] for c in sa.inspect(op.get_bind()).get_columns('transfer_item')}
    if 'origin_owner' not in have:
        op.add_column('transfer_item', sa.Column('origin_owner', sa.String(length=100), nullable=True))
    if 'origin_department' not in have:
        op.add_column('transfer_item', sa.Column('origin_department', sa.String(length=200), nullable=True))
    if 'origin_owner' not in have:   # 舊轉單列回填：原值＝當時的比對基準
        op.execute('UPDATE transfer_item SET origin_owner=excel_owner, origin_department=excel_department')


def downgrade() -> None:
    with op.batch_alter_table('transfer_item') as t:
        t.drop_column('origin_department')
        t.drop_column('origin_owner')
