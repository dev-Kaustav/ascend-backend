"""ADJUST_IN / ADJUST_OUT inventory movements: a physical stock count recorded in the ledger.

Setting stock to a counted figure used to mean writing a fake receipt or dispatch. These two
values let the stock ledger show the change as an adjustment instead.
"""

from alembic import op

revision = "0077_stock_adjustments"
down_revision = "0076_drop_rider_pickup_step"
branch_labels = None
depends_on = None


def upgrade():
    # A new enum value must be committed before any statement can use it.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE transaction_type ADD VALUE IF NOT EXISTS 'ADJUST_IN'")
        op.execute("ALTER TYPE transaction_type ADD VALUE IF NOT EXISTS 'ADJUST_OUT'")


def downgrade():
    # Postgres cannot drop an enum value. Adjustment rows would be left behind, and deleting them
    # would change every balance after them, so the values simply stay.
    pass
