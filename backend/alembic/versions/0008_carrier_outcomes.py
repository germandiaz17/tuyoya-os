"""carrier_outcomes: per Dropi order outcome by carrier (carrier study)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11 09:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = '0008'
down_revision: str | None = '0007'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('carrier_outcomes',
    sa.Column('dropi_order_id', sa.String(length=32), nullable=False),
    sa.Column('carrier', sa.String(length=64), nullable=False),
    sa.Column('city', sa.String(length=120), nullable=False),
    sa.Column('department', sa.String(length=120), nullable=True),
    sa.Column('status_bucket', sa.String(length=16), nullable=False),
    sa.Column('dropi_status', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('had_novelty', sa.Boolean(), nullable=False),
    sa.Column('went_to_office', sa.Boolean(), nullable=False),
    sa.Column('freight', sa.Integer(), nullable=True),
    sa.Column('source', sa.String(length=8), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('dropi_order_id')
    )
    op.create_index('ix_carrier_outcomes_carrier', 'carrier_outcomes', ['carrier'])
    op.create_index('ix_carrier_outcomes_created', 'carrier_outcomes', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_carrier_outcomes_created', table_name='carrier_outcomes')
    op.drop_index('ix_carrier_outcomes_carrier', table_name='carrier_outcomes')
    op.drop_table('carrier_outcomes')
