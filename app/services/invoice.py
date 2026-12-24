"""Turns an accepted order into an immutable Invoice snapshot (INV-01, INV-02, INV-05).

The only source of an invoice line's tax figures is
`finance.calculate_order_item_totals`; this module allocates that already-computed
number across an item's CGST/SGST/IGST rows, it does not compute tax itself (D-03).
The acceptance transition calls `issue_invoice_for_order` after reserving stock.
"""
import hashlib
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import Brand, CompanyProfile, Invoice, InvoiceLine, Retailer, SKU, Warehouse
from app.models.enums import INDIAN_STATES, InvoiceStatus, InvoiceType, SupplyType
from app.models.invoice import DEFAULT_UQC
from app.services.finance import calculate_order_item_totals, delivery_charge_totals, _round_money
from app.services.invoice_pdf import render_invoice_pdf

ZERO = Decimal("0")

# D-36: the delivery charge is a service, not a counted good, so its unit quantity code is OTH
# (GST "others"), and it carries the HSN of the highest-rate item line. CA confirmation pending.
DELIVERY_CHARGE_UQC = "OTH"
DELIVERY_CHARGE_DESCRIPTION = "Delivery charge"

# tax_type -> InvoiceLine column prefix. Only these three families have a component
# column; CESS has no source anywhere in this codebase today (see _tax_components_for_item).
_KNOWN_TAX_PREFIXES = {"CGST": "cgst", "SGST": "sgst", "IGST": "igst", "CESS": "cess"}


class MultiBrandInvoiceError(Exception):
    """Raised when an order's lines span more than one brand.

    The invoice number carries a single brand code (ASC/JAB/ON/00001), so a mixed-brand
    order has no correct number to issue. Ascend's orders are single-brand in practice;
    this surfaces the case loudly at dispatch rather than stamping an arbitrary brand
    onto a legal tax record that can never be corrected (invoices are immutable, D-01).
    """


INVOICE_SERIES_CODE_LENGTH = 3


def brand_series_code(brand_name: str | None) -> str:
    """Derive the brand segment of an invoice number from the brand name.

    First three alphanumerics, uppercased: "Jabsons Foods" -> "JAB". Shorter names yield
    a shorter code rather than being padded.

    Two brands sharing a three-letter prefix derive the *same* code. That is tolerated,
    not prevented: the counter is keyed on the code (see InvoiceNumberCounter), so they
    share one series and their numbers still never collide.
    """
    cleaned = "".join(ch for ch in (brand_name or "") if ch.isalnum())
    code = cleaned[:INVOICE_SERIES_CODE_LENGTH].upper()
    if not code:
        raise ValueError(f"brand name {brand_name!r} yields no invoice series code")
    return code


def _order_series_code(db: Session, order) -> str:
    """The series code for an order, via the single brand its lines belong to."""
    sku_ids = {item.sku_id for item in order.items}
    if not sku_ids:
        raise MultiBrandInvoiceError(f"order {order.id} has no lines to invoice")

    rows = (
        db.query(Brand.id, Brand.name)
        .join(SKU, SKU.brand_id == Brand.id)
        .filter(SKU.id.in_(sku_ids))
        .distinct()
        .all()
    )
    if len(rows) != 1:
        names = sorted(name for _, name in rows)
        raise MultiBrandInvoiceError(
            f"order {order.id} spans {len(rows)} brands ({', '.join(names)}); "
            "an invoice number carries exactly one brand code"
        )
    return brand_series_code(rows[0][1])


def _next_series_serial(db: Session, series_code: str) -> int:
    """Draw the next serial within one brand series.

    A single atomic statement — upsert-and-increment, returning the new value — so two
    concurrent dispatches for the same brand can never read the same serial. This keeps
    D-04's rule (the database allocates, never a read-modify-write in Python) now that a
    global `nextval` can no longer express a per-brand series.
    """
    return db.execute(
        text(
            """
            INSERT INTO invoice_number_counters (series_code, last_serial)
            VALUES (:series_code, 1)
            ON CONFLICT (series_code) DO UPDATE
                SET last_serial = invoice_number_counters.last_serial + 1
            RETURNING last_serial
            """
        ),
        {"series_code": series_code},
    ).scalar_one()


# The supplier-side fields a valid GST tax invoice must carry, declared here — beside
# the code that stamps them onto the immutable snapshot — so the ops UI warns against the
# same list issuance actually reads. `state` stays required even though issuance falls
# back to the dispatching warehouse's state: the fallback is a safety net, not the intent.
REQUIRED_COMPANY_INVOICE_FIELDS = (
    "legal_name",
    "gstin",
    "state",
    "address_line1",
    "pincode",
)


def missing_company_invoice_fields(profile: CompanyProfile | None) -> list[str]:
    """Which supplier fields are still blank on the company profile.

    Non-empty means every invoice issued from now on is stamped incomplete — and invoices
    are immutable, so it cannot be corrected after the fact. Issuance is deliberately not
    blocked on this; the ops UI surfaces it as a warning instead.
    """
    if profile is None:
        return list(REQUIRED_COMPANY_INVOICE_FIELDS)
    return [
        field
        for field in REQUIRED_COMPANY_INVOICE_FIELDS
        if not (getattr(profile, field, None) or "").strip()
    ]


def _get_or_create_company_profile(db: Session) -> CompanyProfile:
    """Mirror app/services/order.py:_get_company_profile_for_update minus the row lock —
    there is no longer a counter on this row to protect (D-04)."""
    profile = db.query(CompanyProfile).order_by(CompanyProfile.id.asc()).first()
    if profile:
        return profile
    profile = CompanyProfile(legal_name="Ascend Foods", invoice_prefix="ASC")
    db.add(profile)
    db.flush()
    return profile


def next_invoice_number(db: Session, series_code: str) -> tuple[str, int]:
    """Return (formatted_number, serial) for one brand series, e.g. ("ASC/JAB/ON/00001", 1).

    Does not read or write the old read-modify-write counter column on company_profile —
    that column was dropped in plan 02-03's migration 0046 (D-04); this function never
    depended on it.
    """
    profile = _get_or_create_company_profile(db)
    prefix = (profile.invoice_prefix or "ASC").strip().upper() or "ASC"
    serial = _next_series_serial(db, series_code)
    return f"{prefix}/{series_code}/{serial:05d}", serial


def _tax_components_for_item(item, gst_amount: Decimal) -> dict[str, Decimal]:
    """Allocate the already-computed `gst_amount` across an item's OrderItemTax rows.

    This function never computes tax — it splits a total that
    `finance.calculate_order_item_totals` already returned. Every row except the last
    known-family row gets a proportional share (`gst_amount * rate / total_rate`); the
    last known-family row absorbs the remainder, so the components sum to `gst_amount`
    exactly with no rounding drift.
    """
    components = {
        "cgst_rate": ZERO, "cgst_amount": ZERO,
        "sgst_rate": ZERO, "sgst_amount": ZERO,
        "igst_rate": ZERO, "igst_amount": ZERO,
        "cess_rate": ZERO, "cess_amount": ZERO,
    }
    rows = [((tax.tax_type or "").upper(), tax.rate or ZERO) for tax in item.taxes]
    # Seeded with Decimal ZERO, not int 0 — Phase 1 (01-03) hit a real TypeError from an
    # int-seeded sum landing in a Decimal / float division on the zero-tax-rows path.
    total_rate = sum((rate for _, rate in rows), ZERO)
    # Rows outside the three known families (there are none in this codebase today,
    # per app/services/order.py:_tax_rows_for_item) are not written to a component —
    # there is no bucket for them — but their rate is still included in total_rate
    # above, so their implicit share folds into the last known row's remainder rather
    # than silently vanishing.
    known_rows = [(_KNOWN_TAX_PREFIXES[tax_type], rate) for tax_type, rate in rows if tax_type in _KNOWN_TAX_PREFIXES]
    if total_rate == ZERO or not known_rows:
        return components

    allocated = ZERO
    last_index = len(known_rows) - 1
    for index, (prefix, rate) in enumerate(known_rows):
        components[f"{prefix}_rate"] = rate
        if index < last_index:
            amount = _round_money(gst_amount * rate / total_rate)
            components[f"{prefix}_amount"] = amount
            allocated += amount
        else:
            components[f"{prefix}_amount"] = _round_money(gst_amount - allocated)
    return components


def _line_total_rate(line) -> Decimal:
    return sum(
        (getattr(line, f"{prefix}_rate", None) or ZERO for prefix in ("cgst", "sgst", "igst", "cess")),
        ZERO,
    )


def _delivery_charge_hsn(item_lines) -> str | None:
    """HSN printed on the delivery line (D-36): that of the item line with the highest total GST
    rate, the lowest line number winning a tie. Read from the already-built item-line snapshots, so
    the invoice, its PDF and the GST export agree and never re-read the live SKU classification. A
    nullable item HSN stays NULL."""
    if not item_lines:
        return None
    chosen = min(item_lines, key=lambda line: (-_line_total_rate(line), line.line_number))
    return chosen.hsn_code


def _delivery_charge_components(rate: Decimal, gst_amount: Decimal, inter_state: bool) -> dict[str, Decimal]:
    """Split the delivery GST like an item's: IGST at the full rate between states, otherwise CGST
    rate/2 and SGST the remainder of the rate, with `_tax_components_for_item` allocating the
    amount so the components sum to it exactly. D-35 decides inter_state."""
    if inter_state:
        rows = [SimpleNamespace(tax_type="IGST", rate=rate)]
    else:
        half = _round_money(rate / 2)
        rows = [
            SimpleNamespace(tax_type="CGST", rate=half),
            SimpleNamespace(tax_type="SGST", rate=_round_money(rate - half)),
        ]
    return _tax_components_for_item(SimpleNamespace(taxes=rows), gst_amount)


def _norm(value) -> str:
    return str(value).strip() if value is not None else ""


def _ship_to_snapshot(order, retailer) -> tuple[str | None, str | None, str | None]:
    """(address, state, pincode) to print under Ship To, or all None when the goods go to the
    retailer's registered address.

    A store order carries the chosen address as ship_to_* columns (08-09). Only when its line1,
    line2, state or pincode differ from the registered shop address is a separate Ship To
    recorded (D-29); salesman orders have no snapshot and stay NULL, which renders as before.
    """
    if not getattr(order, "ship_to_line1", None):
        return None, None, None
    chosen = tuple(_norm(getattr(order, f"ship_to_{f}", None)) for f in ("line1", "line2", "state", "pincode"))
    registered = tuple(
        _norm(getattr(retailer, f, None)) for f in ("address_line1", "address_line2", "state", "pincode")
    )
    if chosen == registered:
        return None, None, None
    address = ", ".join(
        part
        for part in (_norm(getattr(order, f"ship_to_{f}", None)) for f in ("line1", "line2", "landmark", "city"))
        if part
    )
    return address, order.ship_to_state, _norm(order.ship_to_pincode) or None


def issue_invoice_for_order(
    db: Session,
    order,
    invoice_number: str | None = None,
    invoice_date: datetime | None = None,
) -> Invoice:
    """Turn an accepted Order into a persisted, immutable Invoice + InvoiceLines.

    Idempotent: a second call on an order that already has an invoice returns the
    existing invoice and consumes no sequence value — dispatch must not mint a
    second legal document.
    """
    if order.invoice is not None:
        return order.invoice

    # Local import avoids the order.py -> invoice.py -> order.py circular import.
    from app.services.order import _is_inter_state, _registered_shop_state

    profile = _get_or_create_company_profile(db)
    warehouse = db.query(Warehouse).filter(Warehouse.id == order.from_entity_id).first()
    retailer = db.query(Retailer).filter(Retailer.id == order.to_entity_id).first()
    inter_state = _is_inter_state(warehouse, retailer)

    buyer_name = retailer.name if retailer and retailer.name else f"Retailer {order.to_entity_id}"
    # Place of supply is required on every invoice and comes from the shop's state. A shop saved
    # without one used to surface here as a bare database error on Accept.
    if _registered_shop_state(retailer) not in INDIAN_STATES:
        raise ValueError(
            f"{buyer_name} has no state saved. Add the shop's state under Retailers, then try again: "
            "the invoice's place of supply comes from it."
        )
    buyer_gstin = getattr(retailer, "gst_number", None)
    buyer_state = getattr(retailer, "state", None)
    buyer_address = ", ".join(filter(None, [
        getattr(retailer, "address_line1", None),
        getattr(retailer, "address_line2", None),
    ])) or None
    buyer_pincode = str(retailer.pincode) if retailer and retailer.pincode is not None else None

    ship_to_address, ship_to_state, ship_to_pincode = _ship_to_snapshot(order, retailer)

    supplier_address = ", ".join(filter(None, [profile.address_line1, profile.address_line2])) or None
    # Goods leave the warehouse, so its state is the fallback when the profile's own
    # state is NULL (true in the dev database today; every warehouse has a state).
    supplier_state = profile.state or getattr(warehouse, "state", None)

    invoice = Invoice(
        order=order,
        # Set explicitly rather than relying on the relationship's FK sync, which the ORM
        # only performs at flush time. This originally guarded a byte-identity break: the
        # PDF printed an "Order ID" line that read None at issue time and the real id on
        # any later regeneration. That line has since been removed from the invoice (it is
        # an internal key, not a GST field), so the digest no longer depends on it — but
        # order_id is NOT NULL, so setting it here rather than at flush is still correct.
        order_id=order.id,
        invoice_date=invoice_date or datetime.utcnow(),
        status=InvoiceStatus.ISSUED.value,
        invoice_type=InvoiceType.B2B.value if buyer_gstin else InvoiceType.B2C.value,
        supply_type=SupplyType.REGULAR.value,
        reverse_charge=False,
        # Place of supply follows the registered shop state (D-35), not the Ship To address.
        # CA confirmation of this reading is still pending.
        place_of_supply=_registered_shop_state(retailer),
        is_inter_state=inter_state,
        supplier_legal_name=profile.legal_name or "Ascend Foods",
        supplier_gstin=profile.gstin,
        supplier_state=supplier_state,
        supplier_address=supplier_address,
        supplier_pincode=profile.pincode,
        # Payment instructions frozen here rather than read at render time — see the
        # column comments on Invoice. The QR is carried as the ORM object, not the id,
        # because render_invoice_pdf runs against this still-transient invoice below.
        supplier_bank_name=profile.bank_name,
        supplier_bank_account_name=profile.bank_account_name,
        supplier_bank_account_number=profile.bank_account_number,
        supplier_bank_ifsc=profile.bank_ifsc,
        supplier_bank_branch=profile.bank_branch,
        payment_qr_image=profile.payment_qr_image,
        buyer_name=buyer_name,
        buyer_gstin=buyer_gstin,
        buyer_state=buyer_state,
        buyer_address=buyer_address,
        buyer_pincode=buyer_pincode,
        ship_to_address=ship_to_address,
        ship_to_state=ship_to_state,
        ship_to_pincode=ship_to_pincode,
        taxable_value=ZERO,
        discount_amount=ZERO,
        cgst_amount=ZERO,
        sgst_amount=ZERO,
        igst_amount=ZERO,
        cess_amount=ZERO,
        total_tax_amount=ZERO,
        grand_total=ZERO,
    )

    if invoice_number:
        # Externally assigned number — historical import (plan 02-03's Excel path).
        # No sequence value consumed; invoice_serial stays NULL by design.
        invoice.invoice_number = invoice_number
        invoice.invoice_serial = None
    else:
        # The channel segment makes online and offline invoices separate series: ASC/JAB/ON/00001.
        series_code = f"{_order_series_code(db, order)}/{'ON' if order.channel == 'ONLINE' else 'OF'}"
        number, serial = next_invoice_number(db, series_code)
        invoice.invoice_number = number
        invoice.invoice_series = series_code
        invoice.invoice_serial = serial

    sku_ids = [item.sku_id for item in order.items]
    sku_map = {sku.id: sku for sku in db.query(SKU).filter(SKU.id.in_(sku_ids)).all()} if sku_ids else {}

    taxable_total = ZERO
    discount_total = ZERO
    cgst_total = ZERO
    sgst_total = ZERO
    igst_total = ZERO
    cess_total = ZERO
    tax_total = ZERO
    grand_total = ZERO

    # Stable, id-ordered — line_number must be reproducible across reads (PDF
    # byte-identity in plan 02-04 depends on it).
    # A line nothing was supplied on (a short supply cut it to 0) is not billed, so it has no line.
    supplied = [item for item in sorted(order.items, key=lambda i: i.id) if item.quantity]
    for line_number, item in enumerate(supplied, start=1):
        # The single tax entry point (D-03) — every money figure on this line traces
        # back to this one call.
        totals = calculate_order_item_totals(item)
        components = _tax_components_for_item(item, totals["gst_amount"])
        sku = sku_map.get(item.sku_id)
        line = InvoiceLine(
            line_number=line_number,
            sku_id=item.sku_id,
            description=sku.name if sku and sku.name else f"SKU {item.sku_id}",
            hsn_code=sku.hsn_code if sku else None,
            quantity=item.quantity,
            uqc=DEFAULT_UQC,
            unit_rate=_round_money(item.unit_price),
            discount_amount=_round_money(item.discount_amount),
            taxable_value=totals["taxable_value"],
            total_tax_amount=totals["gst_amount"],
            line_total=totals["line_total"],
            **components,
        )
        invoice.lines.append(line)

        taxable_total += totals["taxable_value"]
        discount_total += _round_money(item.discount_amount)
        cgst_total += components["cgst_amount"]
        sgst_total += components["sgst_amount"]
        igst_total += components["igst_amount"]
        cess_total += components["cess_amount"]
        tax_total += totals["gst_amount"]
        grand_total += totals["line_total"]

    # STORE-11 / D-06: the delivery charge is its own line after every item line, never merged into
    # one. A zero charge adds nothing, so every existing invoice renders exactly as before.
    delivery = delivery_charge_totals(order)
    if delivery["line_total"] > ZERO:
        components = _delivery_charge_components(
            _round_money(order.delivery_charge_gst_rate), delivery["gst_amount"], inter_state
        )
        invoice.lines.append(
            InvoiceLine(
                line_number=len(invoice.lines) + 1,
                sku_id=None,
                description=DELIVERY_CHARGE_DESCRIPTION,
                hsn_code=_delivery_charge_hsn(list(invoice.lines)),
                quantity=1,
                uqc=DELIVERY_CHARGE_UQC,
                unit_rate=delivery["line_total"],
                discount_amount=ZERO,
                taxable_value=delivery["taxable_value"],
                total_tax_amount=delivery["gst_amount"],
                line_total=delivery["line_total"],
                **components,
            )
        )
        taxable_total += delivery["taxable_value"]
        cgst_total += components["cgst_amount"]
        sgst_total += components["sgst_amount"]
        igst_total += components["igst_amount"]
        cess_total += components["cess_amount"]
        tax_total += delivery["gst_amount"]
        grand_total += delivery["line_total"]

    # Rolled up from the stored lines, not re-invoked from calculate_order_totals(order)
    # — a reader adding up the printed lines gets the printed total.
    invoice.taxable_value = _round_money(taxable_total)
    invoice.discount_amount = _round_money(discount_total)
    invoice.cgst_amount = _round_money(cgst_total)
    invoice.sgst_amount = _round_money(sgst_total)
    invoice.igst_amount = _round_money(igst_total)
    invoice.cess_amount = _round_money(cess_total)
    invoice.total_tax_amount = _round_money(tax_total)
    invoice.grand_total = _round_money(grand_total)

    # Capture the PDF digest from the transient invoice, before db.add. Plan 02-01's
    # before_update listener raises on any UPDATE to a persisted Invoice, so
    # pdf_sha256 cannot be filled in after flush — it must be computed now, while
    # invoice.id is still None. Rendering from a transient object is also the
    # property that proves the renderer cannot join back to live order data (INV-03).
    # Let a renderer failure propagate: a dispatch that cannot produce a verifiable
    # invoice must not silently issue one with a NULL digest.
    pdf_bytes = render_invoice_pdf(invoice, profile).getvalue()
    invoice.pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    db.add(invoice)
    db.flush()
    return invoice
