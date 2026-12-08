"""Setting stock to a physical count: batches, the inventory row and the ledger move together."""
from datetime import date

import pytest

from app.models import Brand, Inventory, InventoryTransaction, SKU, SKUBatch, Warehouse
from app.models.enums import TransactionType
from app.services.stock_count import StockCountError, adjust_to_count
from app.services.stock_ledger import get_stock_ledger
from app.tests.test_inventory_invariants import assert_inventory_invariants


def _seed(db, batches):
    """batches: (remaining, reserved, expiry) per batch."""
    brand = Brand(name="Count Brand")
    warehouse = Warehouse(name="Count WH", location="Delhi", state="Delhi")
    db.add_all([brand, warehouse])
    db.flush()
    sku = SKU(name="Count Peanuts", code="CNT-1", brand_id=brand.id)
    db.add(sku)
    db.flush()
    for remaining, reserved, expiry in batches:
        db.add(SKUBatch(sku_id=sku.id, warehouse_id=warehouse.id, expiry_date=expiry,
                        quantity_received=remaining, remaining_quantity=remaining, reserved_quantity=reserved))
    db.add(Inventory(sku_id=sku.id, warehouse_id=warehouse.id,
                     total_quantity=sum(b[0] for b in batches), reserved_quantity=sum(b[1] for b in batches)))
    db.commit()
    return sku, warehouse


def _adjustments(db):
    return [(t.transaction_type, t.quantity, t.batch_id) for t in
            db.query(InventoryTransaction).order_by(InventoryTransaction.id)]


def test_surplus_becomes_a_new_undated_batch(db):
    sku, warehouse = _seed(db, [(50, 0, date(2027, 1, 1))])

    assert adjust_to_count(db, sku.id, warehouse.id, 80) == 30
    db.commit()

    new_batch = db.query(SKUBatch).filter(SKUBatch.expiry_date.is_(None)).one()
    assert (new_batch.quantity_received, new_batch.remaining_quantity) == (30, 30)
    assert _adjustments(db) == [(TransactionType.ADJUST_IN, 30, new_batch.id)]
    assert db.query(Inventory).one().total_quantity == 80
    assert_inventory_invariants(db)


def test_shortfall_takes_unreserved_stock_earliest_expiry_first(db):
    sku, warehouse = _seed(db, [(40, 0, date(2027, 3, 1)), (30, 25, date(2027, 1, 1)), (20, 0, None)])
    late, early, undated = db.query(SKUBatch).order_by(SKUBatch.id).all()

    # 90 on the books, 25 of them held for an order; the count finds 50.
    assert adjust_to_count(db, sku.id, warehouse.id, 50) == -40
    db.commit()

    # The earliest batch gives only its 5 free units; its 25 reserved stay put.
    assert (early.remaining_quantity, late.remaining_quantity, undated.remaining_quantity) == (25, 5, 20)
    assert _adjustments(db) == [(TransactionType.ADJUST_OUT, 5, early.id), (TransactionType.ADJUST_OUT, 35, late.id)]
    # I3 directly: the seeded reservation has no order behind it, so the full I5 check does not apply.
    assert db.query(Inventory).one().total_quantity == sum(b.remaining_quantity for b in (early, late, undated)) == 50


def test_count_below_reserved_stock_is_refused(db):
    sku, warehouse = _seed(db, [(40, 30, None)])

    with pytest.raises(StockCountError):
        adjust_to_count(db, sku.id, warehouse.id, 20)
    assert _adjustments(db) == []


def test_matching_count_writes_nothing(db):
    sku, warehouse = _seed(db, [(40, 0, None)])

    assert adjust_to_count(db, sku.id, warehouse.id, 40) == 0
    assert _adjustments(db) == []


def test_ledger_shows_adjustments_and_closes_on_the_count(db):
    sku, warehouse = _seed(db, [(40, 0, None)])
    db.add(InventoryTransaction(sku_id=sku.id, warehouse_id=warehouse.id, transaction_type=TransactionType.IN, quantity=40))
    db.commit()
    adjust_to_count(db, sku.id, warehouse.id, 25)
    db.commit()

    ledger = get_stock_ledger(db)
    summary = ledger["summary"][0]
    assert (summary["received"], summary["adjusted"], summary["closing"]) == (40, -15, 25)
    assert [(m["type_label"], m["quantity_out"], m["balance"]) for m in ledger["movements"]][0] == ("Adjustment", 15, 25)
    assert [m["type_label"] for m in get_stock_ledger(db, transaction_type="ADJUST")["movements"]] == ["Adjustment"]
