"""case_overlay 已送複掃時間（W15：結案申請中「已送 N」）

Revision ID: 3ce860a8fb70
Revises: e1f2a3b4c5d6
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '3ce860a8fb70'
down_revision: Union[str, Sequence[str], None] = 'e1f2a3b4c5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    have = {c['name'] for c in sa.inspect(op.get_bind()).get_columns('case_overlay')}
    if 'rescan_sent_at' not in have:   # 正式庫開機時 init_db 可能已補過
        op.add_column('case_overlay', sa.Column('rescan_sent_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('case_overlay') as t:
        t.drop_column('rescan_sent_at')
