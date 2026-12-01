"""add attempts counter to phone_otps

Revision ID: d7a1f3b9c024
Revises: c4a8f2d6e139
"""
from alembic import op
import sqlalchemy as sa

revision = "d7a1f3b9c024"
down_revision = "c4a8f2d6e139"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("phone_otps", sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("phone_otps", "attempts")
