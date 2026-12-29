"""finding 存當批 Excel 原值（owner／department 是顯示值＝原值＋系統指定值）

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e1f2a3b4c5d6'
down_revision: Union[str, Sequence[str], None] = 'd0e1f2a3b4c5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 舊列的值由程式啟動時補（db._backfill_excel_src，要解析整列原始資料）
    have = {c['name'] for c in sa.inspect(op.get_bind()).get_columns('finding')}
    if 'excel_src' not in have:
        op.add_column('finding', sa.Column('excel_src', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('finding') as t:
        t.drop_column('excel_src')
