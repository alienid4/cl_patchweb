"""整批轉單紀錄（transfer／transfer_item）

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-29
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8c9d0e1f2a3'
down_revision: Union[str, Sequence[str], None] = 'a7b8c9d0e1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 服務啟動時 create_all 可能已經建好這兩張表（本系統一向如此），有了就略過
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if 'transfer' not in have:
        op.create_table(
            'transfer',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('at', sa.DateTime(), nullable=False),
            sa.Column('username', sa.String(length=100), nullable=True),
            sa.Column('user_id', sa.Integer(), nullable=True),
            sa.Column('by_name', sa.String(length=100), nullable=True),
            sa.Column('reason', sa.Text(), nullable=False),
            sa.Column('to_owner', sa.String(length=100), nullable=False),
            sa.Column('to_department', sa.String(length=200), nullable=False),
            sa.Column('to_employee_id', sa.String(length=50), nullable=True),
            sa.Column('clear_target', sa.Boolean(), nullable=False),
            sa.Column('reverted_at', sa.DateTime(), nullable=True),
            sa.Column('reverted_by', sa.String(length=100), nullable=True),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_transfer_at', 'transfer', ['at'])
    if 'transfer_item' not in have:
        op.create_table(
            'transfer_item',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('transfer_id', sa.Integer(), nullable=False),
            sa.Column('vuln_key', sa.String(length=500), nullable=False),
            sa.Column('host', sa.String(length=200), nullable=True),
            sa.Column('name', sa.Text(), nullable=True),
            sa.Column('import_batch_id', sa.Integer(), nullable=True),
            sa.Column('before', sa.JSON(), nullable=True),
            sa.Column('after', sa.JSON(), nullable=True),
            sa.Column('attach_sig', sa.JSON(), nullable=True),
            sa.Column('audit_id', sa.Integer(), nullable=True),
            sa.Column('from_owner', sa.String(length=100), nullable=True),
            sa.Column('from_department', sa.String(length=200), nullable=True),
            sa.Column('excel_owner', sa.String(length=100), nullable=True),
            sa.Column('excel_department', sa.String(length=200), nullable=True),
            sa.Column('conflict_batch_id', sa.Integer(), nullable=True),
            sa.Column('conflict_owner', sa.String(length=100), nullable=True),
            sa.Column('conflict_department', sa.String(length=200), nullable=True),
            sa.Column('status', sa.String(length=10), nullable=False),
            sa.Column('reason', sa.String(length=200), nullable=True),
            sa.ForeignKeyConstraint(['transfer_id'], ['transfer.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_transfer_item_transfer_id', 'transfer_item', ['transfer_id'])
        op.create_index('ix_transfer_item_vuln_key', 'transfer_item', ['vuln_key'])


def downgrade() -> None:
    op.drop_table('transfer_item')
    op.drop_table('transfer')
