"""phone charging: station kind and settings, charge_tickets

Revision ID: b5e7a9c3d812
Revises: a3d9e1c7b520
"""
from alembic import op
import sqlalchemy as sa
from models.base import Money

revision = "b5e7a9c3d812"
down_revision = "a3d9e1c7b520"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("car_wash_stations", sa.Column("kind", sa.String(20), nullable=False, server_default="car_wash"))
    op.add_column("car_wash_stations", sa.Column("settings", sa.JSON(), nullable=True))
    op.create_table(
        "charge_tickets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("station_id", sa.String(36), nullable=False),
        sa.Column("worker_id", sa.String(36), nullable=False),
        sa.Column("client_ref", sa.String(64), nullable=False),
        sa.Column("tag", sa.Integer(), nullable=False),
        sa.Column("slot", sa.String(20), nullable=True),
        sa.Column("device_type", sa.String(20), nullable=False),
        sa.Column("charge_type", sa.String(20), nullable=False),
        sa.Column("brand", sa.String(60), nullable=True),
        sa.Column("model", sa.String(80), nullable=True),
        sa.Column("condition", sa.Text(), nullable=True),
        sa.Column("photo_url", sa.Text(), nullable=False),
        sa.Column("photo_public_id", sa.String(255), nullable=True),
        sa.Column("customer_name", sa.String(120), nullable=True),
        sa.Column("customer_phone", sa.String(20), nullable=False),
        sa.Column("customer_key", sa.String(12), nullable=False),
        sa.Column("price", Money, nullable=False),
        sa.Column("amount_paid", Money, nullable=True),
        sa.Column("payment_method", sa.String(20), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("code_attempts", sa.Integer(), nullable=False),
        sa.Column("code_resends", sa.Integer(), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("ready_at", sa.DateTime(), nullable=True),
        sa.Column("collected_at", sa.DateTime(), nullable=True),
        sa.Column("collected_by", sa.String(36), nullable=True),
        sa.Column("collected_note", sa.Text(), nullable=True),
        sa.Column("voided_at", sa.DateTime(), nullable=True),
        sa.Column("voided_by", sa.String(36), nullable=True),
        sa.Column("void_reason", sa.Text(), nullable=True),
        sa.UniqueConstraint("worker_id", "client_ref", name="uq_charge_tickets_client_ref"),
    )
    for col in ("station_id", "worker_id", "customer_key", "status", "received_at"):
        op.create_index(f"ix_charge_tickets_{col}", "charge_tickets", [col])


def downgrade() -> None:
    op.drop_table("charge_tickets")
    op.drop_column("car_wash_stations", "settings")
    op.drop_column("car_wash_stations", "kind")
