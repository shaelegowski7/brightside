"""sales_items: every Amazon order line, for the Dashboard's sales explorer

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-03

"""
from alembic import op
import sqlalchemy as sa

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sales_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_item_id", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column("purchase_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_updated", sa.DateTime(timezone=True), nullable=True),
        sa.Column("order_status", sa.String(), nullable=True),
        sa.Column("item_status", sa.String(), nullable=True),
        sa.Column("channel", sa.String(), nullable=True),
        sa.Column("sku", sa.String(), nullable=True),
        sa.Column("asin", sa.String(), nullable=True),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("item_price", sa.Integer(), nullable=True),
        sa.Column("shipping_price", sa.Integer(), nullable=True),
        sa.Column("promo_discount", sa.Integer(), nullable=True),
        sa.Column("is_business", sa.Boolean(), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_sales_items_id", "sales_items", ["id"])
    op.create_index("ix_sales_items_order_item_id", "sales_items", ["order_item_id"], unique=True)
    op.create_index("ix_sales_items_order_id", "sales_items", ["order_id"])
    op.create_index("ix_sales_items_purchase_date", "sales_items", ["purchase_date"])
    op.create_index("ix_sales_items_asin", "sales_items", ["asin"])


def downgrade() -> None:
    op.drop_table("sales_items")
