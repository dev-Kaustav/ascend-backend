"""Partial fulfilment: what the shop asked for on each line, and a ledger of shop credit.

Accepting an order can now supply less than was ordered (only what is in stock, in whole packs).
order_items.quantity stays the quantity supplied and billed, so every total and the invoice follow
it unchanged; ordered_quantity keeps what the shop asked for. Existing lines are backfilled with
their quantity, since until now everything accepted was supplied in full.

shop_credit_entries holds cash a short supply left over on a bill, until the shop's next bill
uses it (app/models/shop_credit_entry.py).
"""

import sqlalchemy as sa
from alembic import op

revision = "0078_partial_fulfilment"
down_revision = "0077_stock_adjustments"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("order_items", sa.Column("ordered_quantity", sa.Integer(), nullable=True))
    op.execute("UPDATE order_items SET ordered_quantity = quantity")
    op.create_table(
        "shop_credit_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("retailer_id", sa.Integer(), sa.ForeignKey("retailers.id"), nullable=False),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_shop_credit_entries_id", "shop_credit_entries", ["id"])
    op.create_index("ix_shop_credit_entries_retailer_id", "shop_credit_entries", ["retailer_id"])
    op.create_index("ix_shop_credit_entries_order_id", "shop_credit_entries", ["order_id"])


def downgrade():
    op.drop_table("shop_credit_entries")
    op.drop_column("order_items", "ordered_quantity")
