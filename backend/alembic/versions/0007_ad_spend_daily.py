"""ad_spend_daily: Meta ad insights per campaign and day

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10 09:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = '0007'
down_revision: str | None = '0006'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('ad_spend_daily',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('campaign_id', sa.String(length=40), nullable=False),
    sa.Column('campaign_name', sa.String(length=200), nullable=False),
    sa.Column('spend', sa.Integer(), nullable=False),
    sa.Column('impressions', sa.Integer(), nullable=False),
    sa.Column('reach', sa.Integer(), nullable=False),
    sa.Column('clicks', sa.Integer(), nullable=False),
    sa.Column('link_clicks', sa.Integer(), nullable=False),
    sa.Column('landing_views', sa.Integer(), nullable=False),
    sa.Column('checkouts', sa.Integer(), nullable=False),
    sa.Column('meta_purchases', sa.Integer(), nullable=False),
    sa.Column('meta_purchase_value', sa.Integer(), nullable=False),
    sa.Column('synced_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('day', 'campaign_id', name='uq_ad_spend_daily_day_campaign')
    )
    op.create_index('ix_ad_spend_daily_day', 'ad_spend_daily', ['day'])


def downgrade() -> None:
    op.drop_index('ix_ad_spend_daily_day', table_name='ad_spend_daily')
    op.drop_table('ad_spend_daily')
