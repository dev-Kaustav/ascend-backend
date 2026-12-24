"""Partial fulfilment: accepting a short order supplies what is in stock, in whole packs.

Business rules (decided 2026-12-24): the shortfall is cancelled, not backordered; a short line
supplies whole ladis only; booking beyond stock is allowed (the count is advisory); cash collected
beyond the reduced bill is kept as shop credit and spent on the shop's next bill.

Same house style as test_inventory_lifecycle.py: flat functions, real models, the `db` fixture.
"""
import itertools
from decimal import Decimal

import pytest

from app.models import Brand, Inventory, Retailer, SKU, SKUBatch, User, Warehouse
from app.models.enums import EmployeeRole, OrderStatus, PaymentStatus
from app.schemas.order import OrderCreate, OrderItemCreate, StatusUpdate
from app.services import inventory as inventory_service
from app.services.finance import calculate_order_outstanding, calculate_order_totals
from app.services.metrics import shop_credit
from app.services.order import (
    InsufficientStockError,
    create_outgoing_order,
    fulfilment_preview,
    shop_credit_available,
    update_order_status,
)

_n = itertools.count()


def _seed(db, stocks):
    """One warehouse and shop; a SKU per entry of `stocks`, each (pieces in stock, pieces per pack)."""
    n = next(_n)
    brand = Brand(name=f"Partial Brand {n}")
    warehouse = Warehouse(name=f"Partial WH {n}", location="Delhi", state="Delhi")
    retailer = Retailer(name=f"Partial Shop {n}", state="Delhi")
    db.add_all([brand, warehouse, retailer])
    db.commit()
    today = inventory_service.current_business_date()
    skus = []
    for i, (pieces, per_pack) in enumerate(stocks):
        sku = SKU(name=f"Partial SKU {n}-{i}", brand_id=brand.id, units_per_pack=per_pack, pack_type="ladi" if per_pack else None)
        db.add(sku)
        db.commit()
        if pieces:
            db.add(SKUBatch(sku_id=sku.id, warehouse_id=warehouse.id, expiry_date=today.replace(year=today.year + 1),
                            quantity_received=pieces, remaining_quantity=pieces))
            db.add(Inventory(sku_id=sku.id, warehouse_id=warehouse.id, total_quantity=pieces))
        skus.append(sku)
    admin = User(email=f"partial-admin-{n}@ascend.com", password_hash="x", role=EmployeeRole.ADMIN)
    db.add(admin)
    db.commit()
    return warehouse, retailer, skus, admin


def _order(db, warehouse, retailer, admin, lines, payment=None):
    """`lines`: (sku, pieces, discount for the line). Every piece lists at 10."""
    return create_outgoing_order(
        db,
        OrderCreate(
            retailer_id=retailer.id,
            warehouse_id=warehouse.id,
            payment_mode="CASH" if payment else None,
            payment_amount=payment,
            items=[OrderItemCreate(sku_id=sku.id, quantity=qty, unit_price=10, discount_amount=disc) for sku, qty, disc in lines],
        ),
        admin,
    )


def _accept(db, order, admin, allow_partial=True):
    update_order_status(db, order.id, StatusUpdate(status="READY_TO_SHIP", allow_partial=allow_partial), admin)
    db.refresh(order)
    return order


def _line(order, sku):
    return next(item for item in order.items if item.sku_id == sku.id)


def test_a_short_order_is_still_refused_unless_partial_is_asked_for(db):
    warehouse, retailer, (sku,), admin = _seed(db, [(6, 6)])
    order = _order(db, warehouse, retailer, admin, [(sku, 12, 0)])
    with pytest.raises(InsufficientStockError):
        _accept(db, order, admin, allow_partial=False)
    db.rollback()
    db.refresh(order)
    assert order.status == OrderStatus.PENDING


def test_partial_acceptance_supplies_whole_packs_and_scales_the_discount(db):
    # 10 pieces of a 6-piece ladi in stock: one whole ladi (6) is supplied, never the loose 4.
    warehouse, retailer, (short, full), admin = _seed(db, [(10, 6), (100, 6)])
    order = _order(db, warehouse, retailer, admin, [(short, 18, Decimal("45")), (full, 12, 0)])
    _accept(db, order, admin)

    line = _line(order, short)
    assert (line.quantity, line.ordered_quantity) == (6, 18)
    assert line.discount_amount == Decimal("15.00")  # a third of the pieces, a third of the discount
    assert _line(order, full).quantity == 12
    assert order.status == OrderStatus.READY_TO_SHIP
    # The invoice bills only what is supplied: 6 x 10 - 15 + 12 x 10.
    assert order.invoice.grand_total == Decimal("165.00")
    assert calculate_order_totals(order)["grand_total"] == Decimal("165.00")
    assert "part supplied" in order.trails[-1].description


def test_a_line_with_nothing_in_stock_is_left_off_the_invoice(db):
    warehouse, retailer, (empty, stocked), admin = _seed(db, [(0, 6), (12, 6)])
    order = _order(db, warehouse, retailer, admin, [(empty, 6, 0), (stocked, 6, 0)])
    _accept(db, order, admin)
    assert _line(order, empty).quantity == 0
    assert [line.sku_id for line in order.invoice.lines] == [stocked.id]


def test_an_order_with_nothing_in_stock_cannot_be_accepted(db):
    warehouse, retailer, (sku,), admin = _seed(db, [(4, 6)])  # 4 pieces: not one whole ladi
    order = _order(db, warehouse, retailer, admin, [(sku, 6, 0)])
    with pytest.raises(InsufficientStockError, match="Nothing on this order"):
        _accept(db, order, admin)
    db.rollback()
    db.refresh(order)
    assert order.status == OrderStatus.PENDING and order.invoice is None


def test_the_preview_says_what_acceptance_would_supply(db):
    warehouse, retailer, (short, full), admin = _seed(db, [(10, 6), (100, 6)])
    order = _order(db, warehouse, retailer, admin, [(short, 18, 0), (full, 12, 0)])
    preview = fulfilment_preview(db, order)
    assert not preview["complete"] and not preview["nothing_in_stock"]
    assert [(line["ordered"], line["can_supply"]) for line in preview["lines"]] == [(18, 6), (12, 12)]
    assert preview["supplied_total"] == 180.0
    assert order.status == OrderStatus.PENDING  # the preview changes nothing


def test_cash_beyond_the_reduced_bill_becomes_shop_credit_and_pays_the_next_bill(db):
    warehouse, retailer, (sku,), admin = _seed(db, [(12, 6)])
    first = _order(db, warehouse, retailer, admin, [(sku, 18, 0)], payment=180)  # paid in full at booking
    _accept(db, first, admin)  # only 12 supplied: a 120 bill, 60 over
    assert calculate_order_outstanding(first) == 0
    assert first.payment_status == PaymentStatus.PAID
    assert shop_credit_available(db, retailer.id) == Decimal("60.00")

    db.add(SKUBatch(sku_id=sku.id, warehouse_id=warehouse.id, quantity_received=60, remaining_quantity=60,
                    expiry_date=inventory_service.current_business_date().replace(year=2099)))
    db.query(Inventory).filter(Inventory.sku_id == sku.id).first().total_quantity += 60
    db.commit()
    second = _order(db, warehouse, retailer, admin, [(sku, 12, 0)])  # a 120 bill
    _accept(db, second, admin)
    assert calculate_order_outstanding(second) == Decimal("60.00")
    assert second.payment_status == PaymentStatus.PARTIAL
    assert shop_credit_available(db, retailer.id) == 0

    # The Finance view: no shop holds credit now; both movements listed, newest first.
    view = shop_credit(db)
    mine = [m for m in view["movements"] if m["retailer_id"] == retailer.id]
    assert [(m["order_id"], m["amount"]) for m in mine] == [(second.id, -60.0), (first.id, 60.0)]
    assert mine[0]["invoice_number"] == second.invoice.invoice_number
    assert all(row["retailer_id"] != retailer.id for row in view["shops"])


def test_cancelling_a_bill_gives_back_the_credit_spent_on_it(db):
    warehouse, retailer, (sku,), admin = _seed(db, [(30, 6)])
    first = _order(db, warehouse, retailer, admin, [(sku, 36, 0)], payment=360)
    _accept(db, first, admin)  # 30 supplied: 60 to credit
    second = _order(db, warehouse, retailer, admin, [(sku, 6, 0)])
    with pytest.raises(InsufficientStockError):
        _accept(db, second, admin)  # no stock left for it
    db.rollback()
    update_order_status(db, first.id, StatusUpdate(status="CANCELLED"), admin)
    assert shop_credit_available(db, retailer.id) == Decimal("60.00")  # first's own credit is untouched

    db.add(SKUBatch(sku_id=sku.id, warehouse_id=warehouse.id, quantity_received=6, remaining_quantity=6,
                    expiry_date=inventory_service.current_business_date().replace(year=2099)))
    db.query(Inventory).filter(Inventory.sku_id == sku.id).first().total_quantity += 6
    db.commit()
    _accept(db, second, admin)  # spends 60 of credit on a 60 bill
    assert shop_credit_available(db, retailer.id) == 0
    update_order_status(db, second.id, StatusUpdate(status="CANCELLED"), admin)
    assert shop_credit_available(db, retailer.id) == Decimal("60.00")


def test_available_to_promise_takes_off_what_pending_orders_already_ask_for(db):
    warehouse, retailer, (sku, other), admin = _seed(db, [(20, 6), (5, None)])
    _order(db, warehouse, retailer, admin, [(sku, 12, 0)])
    assert inventory_service.promisable_quantities(db, warehouse.id, [sku.id, other.id]) == {sku.id: 8, other.id: 5}
    _order(db, warehouse, retailer, admin, [(sku, 12, 0)])  # booked beyond stock: never below 0
    assert inventory_service.promisable_quantities(db, warehouse.id)[sku.id] == 0
