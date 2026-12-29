"""寄信輪次 mail_run 表、mail_log 加三欄與唯一索引（P18）

正式機走 init_db()；本版本只用於開發與演練。沒有 alembic_version 的庫要先 stamp e1f2a3b4c5d6。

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

INDEX = 'uq_mail_log_run_item'
NEW_COLUMNS = (('run_id', sa.Integer()), ('item_key', sa.String(length=400)), ('attempted_at', sa.DateTime()))


def _state():
    """(有哪些表, mail_log 的欄, mail_log 的索引)。"""
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())
    if 'mail_log' not in tables:
        return tables, set(), set()
    return (tables, {c['name'] for c in insp.get_columns('mail_log')},
            {i['name'] for i in insp.get_indexes('mail_log')})


def upgrade() -> None:
    tables, have, indexes = _state()
    if 'mail_run' not in tables:
        op.create_table(
            'mail_run',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('kind', sa.String(length=20), nullable=False),
            sa.Column('week', sa.String(length=10), nullable=True),
            sa.Column('lock_key', sa.String(length=20), nullable=True),
            sa.Column('request_id', sa.String(length=64), nullable=False),
            sa.Column('owner_token', sa.String(length=64), nullable=True),
            sa.Column('claim_raw', sa.String(length=100), nullable=True),
            sa.Column('heartbeat_at', sa.DateTime(), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False),
            sa.Column('error_kind', sa.String(length=10), nullable=True),
            sa.Column('parent_run_id', sa.Integer(), nullable=True),
            sa.Column('root_run_id', sa.Integer(), nullable=True),
            sa.Column('scope_dept', sa.String(length=200), nullable=True),
            sa.Column('scope_params', sa.JSON(), nullable=True),
            sa.Column('trigger', sa.String(length=20), nullable=True),
            sa.Column('by_user', sa.String(length=100), nullable=True),
            sa.Column('test_mode', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('finished_at', sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('lock_key'),
            sa.UniqueConstraint('request_id'),
        )
    # 現有版本檔沒有建立 mail_log；空庫由 init_db() 的 create_all 建出（已含新欄）
    if 'mail_log' not in tables:
        return
    missing = [(n, t) for n, t in NEW_COLUMNS if n not in have]
    if missing:
        with op.batch_alter_table('mail_log', schema=None) as b:
            for name, type_ in missing:
                b.add_column(sa.Column(name, type_, nullable=True))
    if INDEX not in indexes:
        op.create_index(INDEX, 'mail_log', ['run_id', 'item_key'], unique=True)


def downgrade() -> None:
    tables, have, indexes = _state()
    if INDEX in indexes:
        op.drop_index(INDEX, table_name='mail_log')
    present = [n for n, _t in NEW_COLUMNS if n in have]
    if present:
        with op.batch_alter_table('mail_log', schema=None) as b:
            for name in present:
                b.drop_column(name)
    if 'mail_run' in tables:
        op.drop_table('mail_run')
