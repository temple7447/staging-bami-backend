"""car and device details, marketing consent, station activity log

Revision ID: d7e9f1a2b345
Revises: c6f8b2d4e913
"""
from alembic import op
import sqlalchemy as sa

revision = "d7e9f1a2b345"
down_revision = "c6f8b2d4e913"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name, size in (("make", 60), ("model", 80), ("color", 30), ("customer_name", 120), ("customer_phone", 20)):
        op.add_column("car_wash_records", sa.Column(name, sa.String(size), nullable=True))
    op.add_column("car_wash_records", sa.Column("marketing_ok", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("charge_tickets", sa.Column("color", sa.String(30), nullable=True))
    op.add_column("charge_tickets", sa.Column("marketing_ok", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "station_activity",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("station_id", sa.String(36), nullable=False),
        sa.Column("actor_id", sa.String(36), nullable=True),
        sa.Column("actor_name", sa.String(255), nullable=True),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("ref_id", sa.String(36), nullable=True),
        sa.Column("at", sa.DateTime(), nullable=False),
    )
    for col in ("station_id", "action", "at"):
        op.create_index(f"ix_station_activity_{col}", "station_activity", [col])


def downgrade() -> None:
    op.drop_table("station_activity")
    op.drop_column("charge_tickets", "marketing_ok")
    op.drop_column("charge_tickets", "color")
    for name in ("marketing_ok", "customer_phone", "customer_name", "color", "model", "make"):
        op.drop_column("car_wash_records", name)
