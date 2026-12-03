"""product_costs + fee estimates on sales_items: profit in the sales explorer

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-03

"""
from alembic import op
import sqlalchemy as sa

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sales_items", sa.Column("est_referral_fee", sa.Integer(), nullable=True))
    op.add_column("sales_items", sa.Column("est_fba_fee", sa.Integer(), nullable=True))
    op.add_column("sales_items", sa.Column("fees_checked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "product_costs",
        sa.Column("asin", sa.String(), primary_key=True),
        sa.Column("cost", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=True),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("product_costs")
    with op.batch_alter_table("sales_items") as batch:
        batch.drop_column("fees_checked_at")
        batch.drop_column("est_fba_fee")
        batch.drop_column("est_referral_fee")
