"""deal_items: the PWA's Buys tab (confirmed buys, scanner finds, bin)

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-03

"""
from alembic import op
import sqlalchemy as sa

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "deal_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False, server_default="new"),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("deals.id"), nullable=True),
        sa.Column("score_id", sa.Integer(), sa.ForeignKey("scores.id"), nullable=True),
        sa.Column("asin", sa.String(), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("retailer", sa.String(), nullable=True),
        sa.Column("retailer_url", sa.String(), nullable=True),
        sa.Column("image_url", sa.String(), nullable=True),
        sa.Column("buy_price", sa.Integer(), nullable=True),
        sa.Column("sell_price", sa.Integer(), nullable=True),
        sa.Column("net_profit", sa.Integer(), nullable=True),
        sa.Column("roi", sa.Float(), nullable=True),
        sa.Column("est_monthly_sales", sa.Float(), nullable=True),
        sa.Column("flags_json", sa.JSON(), nullable=True),
        sa.Column("qty", sa.Integer(), nullable=True),
        sa.Column("notes", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status_changed_by", sa.String(), nullable=True),
    )
    op.create_index("ix_deal_items_id", "deal_items", ["id"])
    op.create_index("ix_deal_items_status", "deal_items", ["status"])
    op.create_index("ix_deal_items_deal_id", "deal_items", ["deal_id"])
    op.create_index("ix_deal_items_asin", "deal_items", ["asin"])


def downgrade() -> None:
    op.drop_table("deal_items")
