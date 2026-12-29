"""Bug 回報與許願池（feedback_item／vote／comment／image／event）

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f2a3b4c5d6e7'
down_revision: Union[str, Sequence[str], None] = 'e1f2a3b4c5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _fk():
    return sa.ForeignKeyConstraint(['item_id'], ['feedback_item.id'], ondelete='CASCADE')


def upgrade() -> None:
    # 服務啟動時 create_all 可能已經建好這幾張表（本系統一向如此），有了就略過
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if 'feedback_item' not in have:
        op.create_table(
            'feedback_item',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('kind', sa.String(length=10), nullable=False),
            sa.Column('title', sa.String(length=200), nullable=False),
            sa.Column('body', sa.Text(), nullable=False),
            sa.Column('page', sa.String(length=100), nullable=False),
            sa.Column('app_version', sa.String(length=40), nullable=False),
            sa.Column('browser', sa.String(length=300), nullable=False),
            sa.Column('reporter', sa.String(length=100), nullable=False),
            sa.Column('reporter_name', sa.String(length=100), nullable=False),
            sa.Column('status', sa.String(length=10), nullable=False),
            sa.Column('resolution', sa.Text(), nullable=True),
            sa.Column('confidential', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_feedback_item_reporter', 'feedback_item', ['reporter'])
    if 'feedback_vote' not in have:
        op.create_table(
            'feedback_vote',
            sa.Column('item_id', sa.Integer(), nullable=False),
            sa.Column('username', sa.String(length=100), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            _fk(),
            sa.PrimaryKeyConstraint('item_id', 'username'),
        )
    if 'feedback_comment' not in have:
        op.create_table(
            'feedback_comment',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('item_id', sa.Integer(), nullable=False),
            sa.Column('author', sa.String(length=100), nullable=False),
            sa.Column('author_name', sa.String(length=100), nullable=False),
            sa.Column('body', sa.Text(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            _fk(),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_feedback_comment_item_id', 'feedback_comment', ['item_id'])
    if 'feedback_image' not in have:
        op.create_table(
            'feedback_image',
            sa.Column('item_id', sa.Integer(), nullable=False),
            sa.Column('position', sa.Integer(), nullable=False),
            sa.Column('orig_name', sa.String(length=300), nullable=False),
            sa.Column('stored_name', sa.String(length=100), nullable=False),
            sa.Column('content_type', sa.String(length=50), nullable=False),
            sa.Column('size', sa.Integer(), nullable=False),
            sa.Column('uploaded_by', sa.String(length=100), nullable=False),
            sa.Column('uploaded_at', sa.DateTime(), nullable=False),
            _fk(),
            sa.PrimaryKeyConstraint('item_id', 'position'),
        )
    if 'feedback_event' not in have:
        op.create_table(
            'feedback_event',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('item_id', sa.Integer(), nullable=False),
            sa.Column('actor', sa.String(length=100), nullable=False),
            sa.Column('action', sa.String(length=20), nullable=False),
            sa.Column('before_status', sa.String(length=10), nullable=True),
            sa.Column('after_status', sa.String(length=10), nullable=True),
            sa.Column('reason', sa.Text(), nullable=True),
            sa.Column('at', sa.DateTime(), nullable=False),
            _fk(),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_feedback_event_item_id', 'feedback_event', ['item_id'])


def downgrade() -> None:
    for t in ('feedback_event', 'feedback_image', 'feedback_comment', 'feedback_vote', 'feedback_item'):
        op.drop_table(t)
