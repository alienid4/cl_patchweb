"""申請事件表（W16）

Revision ID: 8c2fe3a71401
Revises: 3ce860a8fb70
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '8c2fe3a71401'
down_revision: Union[str, Sequence[str], None] = '3ce860a8fb70'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 舊操作紀錄由程式啟動時補成事件（db._backfill_apply_events）
    if sa.inspect(op.get_bind()).has_table('apply_event'):
        return
    op.create_table(
        'apply_event',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('audit_id', sa.Integer()),
        sa.Column('vuln_key', sa.String(500), nullable=False),
        sa.Column('at', sa.DateTime(), nullable=False),
        sa.Column('since', sa.DateTime()),
        sa.Column('action', sa.String(50), nullable=False),
        sa.Column('progress', sa.String(200), nullable=False),
        sa.Column('batch_no', sa.Integer()),
        sa.Column('undo_of', sa.Integer()),
        sa.Column('username', sa.String(100)),
        sa.Column('sheet_key', sa.String(100)),
        sa.Column('plugin_id', sa.String(50)),
        sa.Column('host', sa.String(200)),
        sa.Column('department', sa.String(200)),
        sa.Column('owner', sa.String(100)),
    )
    op.create_index('ix_apply_event_audit_id', 'apply_event', ['audit_id'], unique=True)
    op.create_index('ix_apply_event_vuln_key', 'apply_event', ['vuln_key'])


def downgrade() -> None:
    op.drop_table('apply_event')
