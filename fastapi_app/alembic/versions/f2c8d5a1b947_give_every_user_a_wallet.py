"""give every existing user a wallet

New users get one automatically (models/user.py); this covers those who never did.
Only adds empty wallets — existing wallets and balances are not touched.

Revision ID: f2c8d5a1b947
Revises: e9b4c2a7f135
"""
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = "f2c8d5a1b947"
down_revision = "e9b4c2a7f135"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    missing = db.execute(sa.text(
        "SELECT u.id FROM users u WHERE u.deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM wallets w WHERE w.user_id = u.id)")).fetchall()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    add = sa.text(
        "INSERT INTO wallets (id, user_id, balance, total_earnings, total_spent, currency, is_active, created_at, updated_at) "
        "VALUES (:id, :user_id, 0, 0, 0, 'NGN', :active, :now, :now)")
    for (user_id,) in missing:
        db.execute(add, {"id": str(uuid.uuid4()), "user_id": user_id, "active": True, "now": now})
    print(f"wallets created for {len(missing)} users")


def downgrade() -> None:
    pass  # the added wallets may since hold money; never remove them
