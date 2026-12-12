"""scan_files: scan outputs and state shared with the Railway cron scan

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-12

"""
from alembic import op
import sqlalchemy as sa

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The cron scan can run before this revision reaches main (it deploys
    # from a local upload), so tools/scan_sync.py creates the table itself
    # when it's missing. Skip it here if that already happened.
    if sa.inspect(op.get_bind()).has_table("scan_files"):
        return
    op.create_table(
        "scan_files",
        sa.Column("path", sa.String(), primary_key=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("scan_files")
