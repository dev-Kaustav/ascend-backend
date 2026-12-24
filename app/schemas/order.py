from pydantic import BaseModel, ConfigDict, Field
from decimal import Decimal
from uuid import UUID
from typing import Literal, Optional
from datetime import datetime

class OrderItemTaxCreate(BaseModel):
    tax_type: str
    rate: float

class OrderItemCreate(BaseModel):
    sku_id: int
    quantity: int
    unit_price: float
    discount_amount: float = 0
    taxes: list[OrderItemTaxCreate] = Field(default_factory=list)

class OrderCreate(BaseModel):
    retailer_id: int
    items: list[OrderItemCreate]
    # Optional on the wire, required in practice: create_outgoing_order rejects a missing
    # warehouse with a ValueError -> 400 whose detail is a string the order form can render.
    # A required field here would 422 with a list-of-objects detail instead (INVT-07).
    warehouse_id: Optional[int] = None
    payment_mode: Optional[str] = None
    payment_amount: Optional[float] = None
    salesman_id: Optional[int] = None
    # No order_date: a booked order is dated by the server clock. Accepting one let any
    # caller backdate an order, which is the same class of problem as inventing a retailer —
    # it rewrites history with nothing to check it against. Historical loads do not come
    # through here; excel_import builds Order rows directly with their own created_at.
    delivery_date: Optional[str] = None
    panel_status: Optional[str] = None
    issue_category: Optional[str] = None
    description: Optional[str] = None

class CashCollectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2, allow_inf_nan=False)
    collection_id: UUID
    # How the salesman was paid. Defaults to cash, which is all older clients send.
    payment_mode: Literal["CASH", "UPI", "CHEQUE"] = "CASH"


class OrderItemTaxResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    tax_type: str
    rate: float

class OrderItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    sku_id: int
    sku_name: Optional[str] = None
    sku_code: Optional[str] = None
    hsn_code: Optional[str] = None
    # The SKU's pack, so an app can show "3 ladi" for 36 pieces.
    pack_type: Optional[str] = None
    units_per_pack: Optional[int] = None
    # finance.pack_line: whole packs and the price of one after discount; None when the line
    # does not read as whole packs.
    pack_count: Optional[int] = None
    pack_price: Optional[float] = None
    quantity: float
    # What the shop asked for; above `quantity` when acceptance supplied less.
    ordered_quantity: Optional[float] = None
    unit_price: float
    discount_amount: float
    taxable_value: Optional[float] = None
    gst_amount: Optional[float] = None
    line_total: Optional[float] = None
    taxes: list[OrderItemTaxResponse] = []

class PaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    amount: float
    transaction_reference: str
    payment_mode: Optional[str] = None
    created_at: Optional[datetime] = None

class CreditNoteItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    sku_id: int
    quantity: float
    unit_price: float

class CreditNoteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    credit_note_number: str
    applies_to_outstanding: bool
    created_at: Optional[datetime] = None
    items: list[CreditNoteItemResponse] = []

class OrderTrailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    order_status: str
    description: Optional[str] = None
    changed_by_name: Optional[str] = None
    created_at: Optional[datetime] = None

class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    from_entity_type: str
    from_entity_id: int
    to_entity_type: str
    to_entity_id: int
    status: str
    invoice_number: Optional[str]
    channel: str = "OFFLINE"
    salesman_id: Optional[int]
    beat_id: Optional[int] = None
    beat_name: Optional[str] = None
    delivery_driver_id: Optional[int] = None
    delivery_date: Optional[datetime] = None
    panel_status: Optional[str] = None
    issue_category: Optional[str] = None
    description: Optional[str] = None
    payment_status: Optional[str]
    items: list[OrderItemResponse]
    warehouse_name: Optional[str] = None
    warehouse_state: Optional[str] = None
    retailer_name: Optional[str] = None
    retailer_address_line1: Optional[str] = None
    retailer_city: Optional[str] = None
    retailer_state: Optional[str] = None
    retailer_pincode: Optional[int] = None
    retailer_gst_number: Optional[str] = None
    salesman_name: Optional[str] = None
    salesman_phone: Optional[int] = None
    delivery_driver_name: Optional[str] = None
    total_amount: Optional[float] = None
    pending_amount: Optional[float] = None
    amount_paid: Optional[float] = None
    shop_credit_amount: Optional[float] = None
    can_collect_cash: bool = False
    taxable_value: Optional[float] = None
    gst_amount: Optional[float] = None
    subtotal: Optional[float] = None
    grand_total: Optional[float] = None
    mrp_total: Optional[float] = None
    discount_total: Optional[float] = None
    # 08-11: the server-computed storefront delivery charge, already inside grand_total (0 for
    # salesman/admin orders).
    delivery_charge: Optional[float] = None
    payments: list[PaymentResponse] = []
    credit_notes: list[CreditNoteResponse] = []
    # Every status change with who made it and when. The serializer always built this list,
    # but the response model left it out, so no screen could show an order's history.
    trails: list[OrderTrailResponse] = []
    created_at: Optional[datetime] = None
    # 08-09 / D-29: where a storefront order was placed to, copied at order time. All None for
    # salesman orders, which deliver to the retailer's registered address.
    delivery_address_id: Optional[int] = None
    ship_to_label: Optional[str] = None
    ship_to_line1: Optional[str] = None
    ship_to_line2: Optional[str] = None
    ship_to_landmark: Optional[str] = None
    ship_to_city: Optional[str] = None
    ship_to_state: Optional[str] = None
    ship_to_pincode: Optional[int] = None
    ship_to_latitude: Optional[float] = None
    ship_to_longitude: Optional[float] = None

class OrderListResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    from_entity_type: str
    from_entity_id: int
    to_entity_type: str
    to_entity_id: int
    status: str
    invoice_number: Optional[str]
    channel: str = "OFFLINE"
    salesman_id: Optional[int]
    delivery_driver_id: Optional[int] = None
    payment_status: Optional[str]
    created_at: Optional[datetime] = None
    total_amount: Optional[float] = None
    pending_amount: Optional[float] = None
    warehouse_name: Optional[str] = None
    retailer_name: Optional[str] = None
    salesman_name: Optional[str] = None

class OrderListPage(BaseModel):
    items: list[OrderListResponse]
    total: int
    # What the listed orders (all pages) are worth, cancelled ones excluded unless listed.
    total_value: Optional[float] = None

class StatusUpdate(BaseModel):
    status: str
    # Accepting only: supply what is in stock (whole packs) instead of refusing a short order.
    allow_partial: bool = False
    delivery_driver_id: Optional[int] = None
    payment_mode: Optional[str] = None
    payment_amount: Optional[float] = None
    payment_status: Optional[str] = None
    delivery_date: Optional[str] = None
    panel_status: Optional[str] = None
    issue_category: Optional[str] = None
    description: Optional[str] = None
    # Where the driver stood when they marked it delivered. Only read on the DELIVERED
    # transition, and optional even there: a phone with location off must still be able to
    # close out the day's orders, so a missing fix is recorded as a missing fix, not an error.
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    accuracy_m: Optional[float] = None

class InvoiceView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    order: OrderResponse
    taxable_value: float
    gst_amount: float
    subtotal: float
    grand_total: float
