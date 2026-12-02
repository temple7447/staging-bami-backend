"""charge tickets: remember whether the pickup code was texted

Revision ID: c6f8b2d4e913
Revises: b5e7a9c3d812
"""
from alembic import op
import sqlalchemy as sa

revision = "c6f8b2d4e913"
down_revision = "b5e7a9c3d812"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("charge_tickets", sa.Column("code_texted", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("charge_tickets", "code_texted")
