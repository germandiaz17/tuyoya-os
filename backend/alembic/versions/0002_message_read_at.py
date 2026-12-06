"""messages.read_at for the chat inbox unread counter

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-25 12:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = '0002'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('read_at', sa.DateTime(timezone=True), nullable=True))
    # Everything that arrived before the inbox existed counts as already read.
    op.execute("UPDATE messages SET read_at = created_at WHERE direction = 'inbound'")


def downgrade() -> None:
    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.drop_column('read_at')
