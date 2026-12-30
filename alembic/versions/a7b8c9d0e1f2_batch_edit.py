"""批次修改紀錄（batch_edit／batch_edit_item，可整批復原）

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-29
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7b8c9d0e1f2'
down_revision: Union[str, Sequence[str], None] = 'f6a7b8c9d0e1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 服務啟動時 create_all 可能已經建好這兩張表（本系統一向如此），有了就略過
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if 'batch_edit' not in have:
        op.create_table(
            'batch_edit',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('at', sa.DateTime(), nullable=False),
            sa.Column('username', sa.String(length=100), nullable=True),
            sa.Column('kind', sa.String(length=10), nullable=False),
            sa.Column('summary', sa.Text(), nullable=True),
            sa.Column('reverted_at', sa.DateTime(), nullable=True),
            sa.Column('reverted_by', sa.String(length=100), nullable=True),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_batch_edit_at', 'batch_edit', ['at'])
        op.create_index('ix_batch_edit_username', 'batch_edit', ['username'])
    if 'batch_edit_item' not in have:
        op.create_table(
            'batch_edit_item',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('batch_edit_id', sa.Integer(), nullable=False),
            sa.Column('vuln_key', sa.String(length=500), nullable=False),
            sa.Column('host', sa.String(length=200), nullable=True),
            sa.Column('name', sa.Text(), nullable=True),
            sa.Column('import_batch_id', sa.Integer(), nullable=True),
            sa.Column('before', sa.JSON(), nullable=True),
            sa.Column('after', sa.JSON(), nullable=True),
            sa.Column('status', sa.String(length=10), nullable=False),
            sa.Column('reason', sa.String(length=200), nullable=True),
            sa.ForeignKeyConstraint(['batch_edit_id'], ['batch_edit.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_batch_edit_item_batch_edit_id', 'batch_edit_item', ['batch_edit_id'])
        op.create_index('ix_batch_edit_item_vuln_key', 'batch_edit_item', ['vuln_key'])


def downgrade() -> None:
    op.drop_table('batch_edit_item')
    op.drop_table('batch_edit')
