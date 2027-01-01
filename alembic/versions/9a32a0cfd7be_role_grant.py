"""W23：角色指派表 role_grant。

Revision ID: 9a32a0cfd7be
Revises: 8c2fe3a71401
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "9a32a0cfd7be"
down_revision: Union[str, Sequence[str], None] = "8c2fe3a71401"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("role_grant"):
        return
    op.create_table(
        "role_grant",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("departments", sa.JSON()),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("approval_no", sa.String(100)),
        sa.Column("reason", sa.String(300)),
        sa.Column("granted_by", sa.String(100)),
        sa.Column("granted_at", sa.DateTime()),
        sa.Column("suspended_at", sa.DateTime()),
        sa.Column("suspend_reason", sa.String(300)),
        sa.Column("revoked_by", sa.String(100)),
        sa.Column("revoked_at", sa.DateTime()),
        sa.Column("snapshot", sa.JSON()),
        sa.Column("review_note", sa.String(500)),
    )
    for col in ("user_id", "role", "status"):
        op.create_index("ix_role_grant_" + col, "role_grant", [col])


def downgrade() -> None:
    op.drop_table("role_grant")
