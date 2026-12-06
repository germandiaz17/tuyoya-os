"""orders.dropi_status: last Dropi status text

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-05 10:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = '0005'
down_revision: str | None = '0004'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('dropi_status', sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column('orders', 'dropi_status')
