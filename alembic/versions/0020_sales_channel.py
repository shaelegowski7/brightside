"""sales_items.sales_channel: keep other marketplaces' orders out of UK sales

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-04

"""
from alembic import op
import sqlalchemy as sa

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Left NULL on existing rows: app/sales.py re-reads the whole history
    # once when it finds NULLs, which fills it (and re-spells old statuses).
    op.add_column("sales_items", sa.Column("sales_channel", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sales_items") as batch:
        batch.drop_column("sales_channel")
