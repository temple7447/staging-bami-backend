"""add car_wash_records

Revision ID: e9b4c2a7f135
Revises: d7a1f3b9c024
"""
from alembic import op
import sqlalchemy as sa
from models.base import Money

revision = "e9b4c2a7f135"
down_revision = "d7a1f3b9c024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "car_wash_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("station_id", sa.String(36), nullable=False),
        sa.Column("worker_id", sa.String(36), nullable=False),
        sa.Column("client_ref", sa.String(64), nullable=False),
        sa.Column("plate", sa.String(20), nullable=False),
        sa.Column("plate_key", sa.String(20), nullable=False),
        sa.Column("photo_url", sa.Text(), nullable=False),
        sa.Column("photo_public_id", sa.String(255), nullable=True),
        sa.Column("service_id", sa.String(36), nullable=True),
        sa.Column("service_name", sa.String(255), nullable=True),
        sa.Column("amount", Money, nullable=False),
        sa.Column("payment_method", sa.String(20), nullable=False),
        sa.Column("washed_at", sa.DateTime(), nullable=False),
        sa.Column("voided_at", sa.DateTime(), nullable=True),
        sa.Column("voided_by", sa.String(36), nullable=True),
        sa.Column("void_reason", sa.Text(), nullable=True),
        sa.UniqueConstraint("worker_id", "client_ref", name="uq_car_wash_records_client_ref"),
    )
    for col in ("station_id", "worker_id", "plate_key", "washed_at"):
        op.create_index(f"ix_car_wash_records_{col}", "car_wash_records", [col])


def downgrade() -> None:
    op.drop_table("car_wash_records")
