"""car wash prices per car type

Revision ID: a3d9e1c7b520
Revises: f2c8d5a1b947
"""
from alembic import op
import sqlalchemy as sa
from models.base import Money

revision = "a3d9e1c7b520"
down_revision = "f2c8d5a1b947"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("car_wash_services", sa.Column("type_prices", sa.JSON(), nullable=True))
    op.add_column("car_wash_records", sa.Column("vehicle_type", sa.String(20), nullable=True))
    op.add_column("car_wash_records", sa.Column("list_price", Money, nullable=True))


def downgrade() -> None:
    op.drop_column("car_wash_records", "list_price")
    op.drop_column("car_wash_records", "vehicle_type")
    op.drop_column("car_wash_services", "type_prices")
