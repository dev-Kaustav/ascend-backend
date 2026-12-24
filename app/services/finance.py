from decimal import Decimal, ROUND_HALF_UP

from app.models import Order, CreditNote

# Rounding policy for this module: quantize to 2dp with ROUND_HALF_UP (not
# Decimal's default ROUND_HALF_EVEN / banker's rounding) so 0.125 rounds to
# 0.13, matching what an Indian tax invoice / a human reader expects.
TWO_PLACES = Decimal("0.01")
ZERO = Decimal("0")


def _round_money(value) -> Decimal:
    if value is None:
        return ZERO.quantize(TWO_PLACES)
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return d.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _as_decimal(value) -> Decimal:
    if value is None:
        return ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def inclusive_tax_amount(inclusive_value, total_rate) -> Decimal:
    """Extract GST already included in an amount at `total_rate` percent."""
    rate = _as_decimal(total_rate)
    return _round_money(_as_decimal(inclusive_value) * rate / (100 + rate))


def _order_item_taxable_value(item) -> Decimal:
    discount_amount = item.discount_amount or ZERO
    inclusive_value = max(item.quantity * item.unit_price - discount_amount, ZERO)
    return _round_money(max(inclusive_value - _order_item_tax_amount(item), ZERO))


def _order_item_tax_amount(item) -> Decimal:
    inclusive_value = max(item.quantity * item.unit_price - (item.discount_amount or ZERO), ZERO)
    total_rate = sum((tax.rate for tax in item.taxes), ZERO)
    return inclusive_tax_amount(inclusive_value, total_rate)


def calculate_order_item_totals(item) -> dict:
    gst_amount = _order_item_tax_amount(item)
    taxable_value = _order_item_taxable_value(item)
    line_total = _round_money(max((item.quantity or 0) * (item.unit_price or ZERO) - (item.discount_amount or ZERO), ZERO))
    return {
        "taxable_value": taxable_value,
        "gst_amount": gst_amount,
        "line_total": line_total,
    }


def pack_line(item, units_per_pack) -> dict:
    """An order line read as whole packs: how many, and the price of one after its discount, so
    pack_count x pack_price == line_total. Both None when the SKU has no pack, the quantity is not
    whole packs, or the price does not divide to the paisa; the line then reads in pieces."""
    none = {"pack_count": None, "pack_price": None}
    quantity = _as_decimal(item.quantity)
    if not units_per_pack or quantity <= ZERO or quantity % units_per_pack:
        return none
    pack_count = int(quantity / units_per_pack)
    line_total = calculate_order_item_totals(item)["line_total"]
    pack_price = _round_money(line_total / pack_count)
    if pack_price * pack_count != line_total:
        return none
    return {"pack_count": pack_count, "pack_price": pack_price}


def compute_delivery_charge(cart_value, min_order_value, percent) -> Decimal:
    """The GST-inclusive delivery charge for a cart (D-04, STORE-11): `percent` of the cart value,
    rounded half-up to 2 dp, when the cart is strictly below a positive minimum; otherwise 0.
    A minimum of 0 never charges."""
    cart_value = _as_decimal(cart_value)
    min_order_value = _as_decimal(min_order_value)
    if min_order_value <= ZERO or cart_value >= min_order_value:
        return _round_money(ZERO)
    return _round_money(cart_value * _as_decimal(percent) / 100)


def delivery_charge_totals(order) -> dict:
    """Taxable value, GST and line total of an order's delivery charge. The charge is GST-inclusive,
    so taxable_value + gst_amount == line_total exactly. Zeros when there is no charge, and for
    transient objects that carry no delivery attributes."""
    charge = _round_money(getattr(order, "delivery_charge", None))
    if charge <= ZERO:
        zero = _round_money(ZERO)
        return {"taxable_value": zero, "gst_amount": zero, "line_total": zero}
    gst_amount = inclusive_tax_amount(charge, getattr(order, "delivery_charge_gst_rate", None))
    return {
        "taxable_value": _round_money(charge - gst_amount),
        "gst_amount": gst_amount,
        "line_total": charge,
    }


def calculate_order_totals(order: Order) -> dict:
    taxable_value = ZERO
    gst_amount = ZERO
    # The bill as the shop reads it: MRP value of the lines, less their discounts.
    mrp_total = ZERO
    discount_total = ZERO
    for item in order.items:
        item_totals = calculate_order_item_totals(item)
        taxable_value += item_totals["taxable_value"]
        gst_amount += item_totals["gst_amount"]
        mrp_total += _as_decimal(item.quantity) * _as_decimal(item.unit_price)
        discount_total += _as_decimal(item.discount_amount)
    delivery = delivery_charge_totals(order)
    taxable_value += delivery["taxable_value"]
    gst_amount += delivery["gst_amount"]
    taxable_value = _round_money(taxable_value)
    gst_amount = _round_money(gst_amount)
    grand_total = _round_money(taxable_value + gst_amount)
    subtotal = grand_total
    return {
        "taxable_value": taxable_value,
        "gst_amount": gst_amount,
        "subtotal": subtotal,
        "grand_total": grand_total,
        "mrp_total": _round_money(mrp_total),
        "discount_total": _round_money(discount_total),
    }


def _tax_rate_by_sku(order: Order) -> dict[int, Decimal]:
    rates = {}
    for item in order.items:
        rates[item.sku_id] = sum((tax.rate for tax in item.taxes), ZERO)
    return rates


def calculate_credit_note_totals(credit_note: CreditNote) -> dict:
    order = credit_note.order
    rates = _tax_rate_by_sku(order) if order else {}
    taxable_value = ZERO
    gst_amount = ZERO
    for item in credit_note.items:
        inclusive_value = item.quantity * item.unit_price
        item_gst = inclusive_tax_amount(inclusive_value, rates.get(item.sku_id, ZERO))
        taxable_value += _round_money(max(inclusive_value - item_gst, ZERO))
        gst_amount += item_gst
    taxable_value = _round_money(taxable_value)
    gst_amount = _round_money(gst_amount)
    grand_total = _round_money(taxable_value + gst_amount)
    subtotal = grand_total
    return {
        "taxable_value": taxable_value,
        "gst_amount": gst_amount,
        "subtotal": subtotal,
        "grand_total": grand_total,
    }


def calculate_order_outstanding(order: Order) -> Decimal:
    return _round_money(max(order_balance(order), ZERO))


def order_balance(order: Order) -> Decimal:
    """What the order still owes; negative when more was paid than the bill (a short supply after
    cash was collected). Shop credit moved off the order adds back, credit spent on it takes off."""
    order_totals = calculate_order_totals(order)
    # Payments appended to `order.payments` in the same transaction (e.g.
    # create_payment, before flush) may still hold the raw Python value
    # assigned at construction rather than the Decimal SQLAlchemy would
    # return after a round-trip through the Numeric column. Route each
    # through _round_money so the accumulation is Decimal-native regardless
    # of flush state.
    payments_total = sum(
        (_round_money(payment.amount) for payment in order.payments), ZERO
    )
    credit_total = ZERO
    for credit_note in order.credit_notes:
        if getattr(credit_note, "applies_to_outstanding", True):
            credit_total += calculate_credit_note_totals(credit_note)["grand_total"]
    shop_credit = sum((_round_money(entry.amount) for entry in getattr(order, "shop_credit_entries", None) or []), ZERO)
    return _round_money(order_totals["grand_total"] - payments_total - credit_total + shop_credit)
