"""stock_snapshots: the supplier's stock per Dropi product and variation over time

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09 20:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = '0006'
down_revision: str | None = '0005'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('stock_snapshots',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_key', sa.String(length=60), nullable=False),
    sa.Column('dropi_product_id', sa.BigInteger(), nullable=False),
    sa.Column('variation_id', sa.BigInteger(), nullable=True),
    sa.Column('label', sa.String(length=120), nullable=False),
    sa.Column('stock', sa.Integer(), nullable=False),
    sa.Column('taken_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_stock_snapshots_product_taken', 'stock_snapshots',
                    ['dropi_product_id', 'variation_id', 'taken_at'])


def downgrade() -> None:
    op.drop_index('ix_stock_snapshots_product_taken', table_name='stock_snapshots')
    op.drop_table('stock_snapshots')
