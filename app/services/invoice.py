"""Order invoice PDF generation (ReportLab).

Two document kinds share one renderer. A **faktura** is a numbered, legally-issued
invoice: its sequential gap-free number + issue date live in the ``invoices``
registry, assigned on the order's ``pending → paid`` transition (see
``app/crud/invoice.py``). A **proforma** is the pre-payment document (order
confirmation / pending download); it bears its own order-derived reference
(``derive_proforma_number`` → ``PF-…``) and is **not** part of the legal series.

``build_invoice_pdf`` is pure — the caller passes the resolved number + date +
kind. ``render_invoice_pdf`` is the DB-aware orchestrator that looks up the
registry and picks faktura vs proforma.

Prices are treated as VAT-inclusive (gross), the EU/PL B2C convention, so the
invoice decomposes net/VAT/gross at ``StoreIdentity.vat_rate``. A rate of 0
renders a plain receipt with no VAT block. The rate is applied uniformly across
currencies in v1 — per-currency VAT is a future refinement.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import registerFontFamily
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy.orm import Session

from app.core.money import ZERO_MONEY, quantize_money
from app.crud import corrective_invoice as crud_corrective
from app.crud import invoice as crud_invoice
from app.services.tax import TREATMENT_REVERSE_CHARGE

if TYPE_CHECKING:
    from app.core.config import Settings
    from app.models.order import Order, OrderItem
    from app.models.refund import Refund

_FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
_FONT_REGULAR = "DejaVuSans"
_FONT_BOLD = "DejaVuSans-Bold"
_fonts_registered = False


def _ensure_fonts_registered() -> None:
    """Register the bundled DejaVu fonts once (idempotent).

    The PDF base-14 fonts use WinAnsi encoding, which does not cover Polish
    diacritics (ł/ą/ę/…). DejaVuSans is full-Unicode TrueType. Registering the
    family lets ``<b>`` markup resolve to the bold TTF.
    """
    global _fonts_registered
    if _fonts_registered:
        return
    pdfmetrics.registerFont(TTFont(_FONT_REGULAR, str(_FONTS_DIR / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(_FONTS_DIR / "DejaVuSans-Bold.ttf")))
    registerFontFamily(
        _FONT_REGULAR,
        normal=_FONT_REGULAR,
        bold=_FONT_BOLD,
        italic=_FONT_REGULAR,
        boldItalic=_FONT_BOLD,
    )
    _fonts_registered = True


def _esc(value: str) -> str:
    """Escape the characters ReportLab's mini-markup parser treats specially."""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _item_label(item: OrderItem) -> str:
    """Line label: product name, with the variant title appended when present
    (``"Widget — Red / XL"``). Shared by the invoice and the corrective-invoice
    item tables so variant lines render identically on both documents."""
    if item.variant_title:
        return f"{item.product_name} — {item.variant_title}"
    return item.product_name


def _seller_lines(order: Order, store: StoreIdentity, labels: dict[str, str]) -> list[str]:
    """Seller ("Sold by") block lines — shared by the invoice and the corrective
    invoice so the two documents can't drift.

    Shared for the same reason ``_buyer_lines`` is, and with more cause: this
    block used to be copy-pasted, and the copy in the corrective renderer was
    missing the reverse-charge ``vat_id`` line, so a KOR silently fell back to
    the bare NIP for a transaction whose whole tax treatment depends on the EU
    VAT-ID being present.
    """
    seller = [f"<b>{labels['seller']}</b>", _esc(store.name)]
    seller += [_esc(v) for v in (store.address_line, store.postal_city, store.country) if v]
    if store.tax_id:
        seller.append(f"{labels['tax_id']}: {_esc(store.tax_id)}")
    # Reverse charge requires both parties' EU VAT-IDs on the document.
    if order.tax_treatment == TREATMENT_REVERSE_CHARGE and (store.vat_id or store.tax_id):
        seller.append(f"{labels['vat_id']}: {_esc(store.vat_id or store.tax_id)}")
    if store.email:
        seller.append(_esc(store.email))
    return seller


def is_reverse_charge(order: Order) -> bool:
    """Whether this order was sold under the EU reverse-charge mechanism.

    A named predicate rather than an inline comparison because three separate
    document elements depend on it (seller VAT-ID, buyer VAT-ID, the mandatory
    ``odwrotne obciążenie`` annotation) across two renderers — and the corrective
    renderer originally checked none of them.
    """
    return order.tax_treatment == TREATMENT_REVERSE_CHARGE


def _buyer_lines(order: Order, labels: dict[str, str]) -> list[str]:
    """Buyer ("Bill to") block lines — shared by the invoice and the corrective
    invoice so the two documents can't drift.

    Company details when the user has them, else the person's name; a **guest**
    order (``order.user`` is None) bills to the guest contact email — the only
    buyer identity a guest checkout collects (v1; no guest invoice download
    either, so this renders only on the emailed copy).
    """
    user = order.user
    buyer = [f"<b>{labels['bill_to']}</b>"]
    # B2C "na firmę": when the buyer requested a faktura on a NIP, that identity
    # (company name + NIP + the order's shipping address) takes precedence over
    # the account/guest identity — for both guest and authenticated orders.
    if order.invoice_nip:
        if order.invoice_name:
            buyer.append(_esc(order.invoice_name))
        buyer.append(f"{labels['tax_id']}: {_esc(order.invoice_nip)}")
        buyer.append(_esc(order.shipping_address))
        addr_city = " ".join(p for p in (order.shipping_postal_code, order.shipping_city) if p)
        if addr_city:
            buyer.append(_esc(addr_city))
        if order.shipping_country:
            buyer.append(_esc(order.shipping_country))
        contact = order.guest_email if user is None else user.email
        if contact:
            buyer.append(_esc(contact))
        return buyer
    if user is None:
        if order.guest_email:
            buyer.append(_esc(order.guest_email))
        return buyer
    if user.company_name:
        buyer.append(_esc(user.company_name))
        if user.company_tax_id:
            buyer.append(f"{labels['tax_id']}: {_esc(user.company_tax_id)}")
        if user.company_address_street:
            buyer.append(_esc(user.company_address_street))
        company_city = " ".join(
            p for p in (user.company_address_postal_code, user.company_address_city) if p
        )
        if company_city:
            buyer.append(_esc(company_city))
        if user.company_address_country:
            buyer.append(_esc(user.company_address_country))
    else:
        buyer.append(_esc(user.full_name))
    buyer.append(_esc(user.email))
    return buyer


@dataclass(frozen=True)
class StoreIdentity:
    """Seller identity + VAT rate printed on an invoice (decoupled from Settings)."""

    name: str
    address_line: str = ""
    postal_city: str = ""
    country: str = ""
    tax_id: str = ""
    email: str = ""
    vat_rate: int = 23
    # Country-prefixed EU VAT-ID, printed on a reverse-charge faktura beside the
    # buyer's. From env only (``store_config`` has no VAT-ID column yet).
    vat_id: str = ""

    @classmethod
    def from_settings(cls, settings: Settings) -> StoreIdentity:
        return cls(
            name=settings.STORE_NAME,
            address_line=settings.STORE_ADDRESS_LINE,
            postal_city=settings.STORE_POSTAL_CITY,
            country=settings.STORE_COUNTRY,
            tax_id=settings.STORE_TAX_ID,
            email=settings.STORE_EMAIL,
            vat_rate=settings.INVOICE_VAT_RATE,
            vat_id=settings.STORE_VAT_ID,
        )

    @classmethod
    def from_store_config(cls, db: Session, settings: Settings) -> StoreIdentity:
        """Build the identity from the admin-editable ``store_config`` singleton.

        Each text field uses the ``store_config`` value when non-blank
        (``.strip()``), else falls back to the env ``settings.STORE_*``. The
        singleton is seeded blank, so a blank config value must NOT wipe an
        identity that is configured via env — fall back instead of overwriting
        with empty. ``vat_rate`` always comes from the config row
        (``invoice_vat_rate`` has a real ``server_default`` of 23, so it is
        always present).
        """
        # Imported here (not at module scope) to avoid a circular import:
        # app.crud.store_config -> app.schemas.store_config, both of which sit
        # below the services layer.
        from app.crud import store_config as crud_store_config

        config = crud_store_config.get_singleton(db)

        def pick(config_value: str, env_value: str) -> str:
            return config_value if config_value.strip() else env_value

        return cls(
            name=pick(config.store_name, settings.STORE_NAME),
            address_line=pick(config.address_line, settings.STORE_ADDRESS_LINE),
            postal_city=pick(config.postal_city, settings.STORE_POSTAL_CITY),
            country=pick(config.country, settings.STORE_COUNTRY),
            tax_id=pick(config.tax_id, settings.STORE_TAX_ID),
            email=pick(config.email, settings.STORE_EMAIL),
            vat_rate=config.invoice_vat_rate,
            vat_id=settings.STORE_VAT_ID,
        )


def decompose_gross(total_gross: Decimal | float, vat_rate_pct: int) -> tuple[Decimal, Decimal]:
    """Split a VAT-inclusive (gross) amount into ``(net, vat)`` at the given rate.

    Returns ``(quantize_money(total_gross), 0.00)`` when the rate is <= 0. Both
    components are quantized to 2 decimals (ROUND_HALF_UP, the PL/EU VAT rule)
    and sum back to ``total_gross``; ``vat`` is derived as ``gross - net`` so the
    two always reconcile exactly to the gross (no penny gap on the faktura).
    """
    gross = quantize_money(total_gross)
    if vat_rate_pct <= 0:
        return gross, ZERO_MONEY
    net = quantize_money(gross / (1 + Decimal(vat_rate_pct) / 100))
    vat = quantize_money(gross - net)
    return net, vat


@dataclass(frozen=True)
class VatGroup:
    """One VAT-rate group on a faktura: the rate (%) and its net / VAT / gross."""

    rate: int
    net: Decimal
    vat: Decimal
    gross: Decimal


def compute_vat_breakdown(order: Order, shipping_vat_rate: int) -> list[VatGroup]:
    """Per-rate VAT breakdown for a (possibly mixed-rate) faktura.

    Goods lines are grouped by their snapshotted ``vat_rate`` (a line with no
    snapshot falls back to ``shipping_vat_rate`` — the store standard). The
    goods-only order discount is allocated across groups in proportion to each
    group's gross, the last group absorbing the rounding remainder so the parts
    sum to the discount exactly. Shipping is its own group at ``shipping_vat_rate``
    (delivery is a standard-rate service in PL). Each group's discounted gross is
    split into net + VAT, so every group reconciles and the group grosses sum to
    ``order.total``. Returned sorted by rate descending (23, 8, 5, 0) — the
    conventional faktura order.

    For a single-rate order the one group's gross equals ``order.total``, so the
    decomposition is identical to ``decompose_gross(order.total, rate)``.
    """
    goods_gross: dict[int, Decimal] = {}
    for item in order.items:
        rate = item.vat_rate if item.vat_rate is not None else shipping_vat_rate
        goods_gross[rate] = goods_gross.get(rate, ZERO_MONEY) + quantize_money(item.total_price)

    subtotal = quantize_money(sum(goods_gross.values(), ZERO_MONEY))
    discount = quantize_money(order.discount or ZERO_MONEY)

    discounted: dict[int, Decimal] = {}
    rates = sorted(goods_gross, reverse=True)
    allocated = ZERO_MONEY
    for i, rate in enumerate(rates):
        gross = goods_gross[rate]
        if discount > 0 and subtotal > 0:
            if i == len(rates) - 1:
                share = discount - allocated  # last group absorbs the remainder
            else:
                share = quantize_money(discount * gross / subtotal)
                allocated += share
        else:
            share = ZERO_MONEY
        discounted[rate] = gross - share

    shipping = quantize_money(order.shipping or ZERO_MONEY)
    if shipping > 0:
        discounted[shipping_vat_rate] = discounted.get(shipping_vat_rate, ZERO_MONEY) + shipping

    groups: list[VatGroup] = []
    for rate in sorted(discounted, reverse=True):
        gross = discounted[rate]
        if gross <= 0:
            continue
        net, vat = decompose_gross(gross, rate)
        groups.append(VatGroup(rate=rate, net=net, vat=vat, gross=gross))
    return groups


@dataclass(frozen=True)
class CorrectionGroup:
    """One VAT-rate group on a faktura korygująca.

    Carries the before/after pair for a single rate; the legal "wartość korekty"
    (difference) is derived, never stored, so the three columns can never drift
    out of agreement.
    """

    rate: int
    before: VatGroup
    after: VatGroup

    @property
    def diff_net(self) -> Decimal:
        return quantize_money(self.after.net - self.before.net)

    @property
    def diff_vat(self) -> Decimal:
        return quantize_money(self.after.vat - self.before.vat)

    @property
    def diff_gross(self) -> Decimal:
        return quantize_money(self.after.gross - self.before.gross)


def _refund_weights_by_rate(
    order: Order, refund: Refund, shipping_vat_rate: int, before: list[VatGroup]
) -> dict[int, Decimal]:
    """Relative weight of each VAT rate in what is being refunded.

    Two sources, in order of precision:

    1. **The refund's line picker** (``refund.items``), when the admin picked
       lines. The rate mix then comes from the actual goods coming back, which
       is the only way a mixed-rate order can be corrected correctly — refunding
       a 5% book out of a cart that is mostly 23% electronics must not correct
       23% VAT.
    2. **The order's own rate mix**, when the refund is amount-only (the picker
       is optional — a goodwill refund has no lines). Pro-rata across the
       faktura's groups is the only defensible reading of "refund X currency
       units of this order".

    Weights, not amounts: the caller scales them to ``refund.amount``, which is
    the legally binding figure. Deriving amounts here instead would let line
    prices (pre-discount) disagree with the refund total on a discounted order.
    """
    weights: dict[int, Decimal] = {}
    for item in refund.items or []:
        order_item = item.order_item
        if order_item is None:
            continue
        rate = order_item.vat_rate if order_item.vat_rate is not None else shipping_vat_rate
        weights[rate] = weights.get(rate, ZERO_MONEY) + quantize_money(
            order_item.unit_price * item.quantity
        )

    if not weights:
        weights = {group.rate: group.gross for group in before}
    return weights


def _naive_utc(value: dt.datetime | None) -> dt.datetime | None:
    """Strip tzinfo so DB timestamps (naive) and aware values can be ordered."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)
    return value


def _refund_issued_key(refund: Refund) -> tuple[dt.datetime, int]:
    return (_naive_utc(refund.created_at) or dt.datetime.min, refund.id or 0)


def _issued_before(earlier: Refund, later: Refund) -> bool:
    """True when ``earlier`` was issued before ``later``.

    An unsaved ``later`` (no id yet) treats every persisted sibling as prior.
    Equal or missing timestamps fall back to id, which matches insertion order.
    """
    if later.id is None:
        return earlier.id is not None
    if earlier.id is None:
        return False
    earlier_at = _naive_utc(earlier.created_at)
    later_at = _naive_utc(later.created_at)
    if earlier_at is not None and later_at is not None and earlier_at != later_at:
        return earlier_at < later_at
    return earlier.id < later.id


def _prior_refunds(order: Order, refund: Refund) -> list[Refund]:
    """Refunds issued strictly before ``refund``, oldest first.

    A later faktura korygująca opens from the running total these left.
    Re-rendering an earlier KOR ignores refunds that came after it, so that
    document stays stable.

    Reads ``order.refunds`` (eager-loaded by the order fetch, or lazy-loaded
    while the session that renders the PDF is still open).
    """
    prior: list[Refund] = []
    for other in order.refunds or []:
        if other is refund or (refund.id is not None and other.id == refund.id):
            continue
        if _issued_before(other, refund):
            prior.append(other)
    prior.sort(key=_refund_issued_key)
    return prior


def _allocate_refund_shares(
    before: list[VatGroup], refunded_total: Decimal, weights: dict[int, Decimal]
) -> dict[int, Decimal]:
    """Split ``refunded_total`` across baseline rates, never past each gross.

    Preferred weights come from the line picker, or from the baseline itself
    for an amount-only refund. The last rate that still has room absorbs the
    rounding remainder. A share that would exceed that rate's gross is capped
    and the leftover is spread across the other rates that still have room.

    If every preferred weight sits on a rate that is no longer in the baseline
    (already corrected to zero and dropped), the whole amount is spread across
    the groups that remain, in proportion to their gross. The parts still sum
    to ``refunded_total`` whenever the baseline has room for it — which the
    running-total guard guarantees for a real refund.
    """
    rates = [group.rate for group in before if group.gross > 0]
    room = {group.rate: quantize_money(group.gross) for group in before if group.gross > 0}
    shares = {rate: ZERO_MONEY for rate in rates}
    leftover = quantize_money(refunded_total)

    # Each pass either places the leftover or fills at least one rate, so a
    # pass per rate plus one is the longest this can run.
    for _ in range(len(rates) + 1):
        if leftover <= 0 or not rates:
            break
        eligible = [rate for rate in rates if room[rate] > 0 and weights.get(rate, ZERO_MONEY) > 0]
        if eligible:
            use_weights = {rate: weights[rate] for rate in eligible}
        else:
            eligible = [rate for rate in rates if room[rate] > 0]
            use_weights = {rate: room[rate] for rate in eligible}
        if not eligible:
            break

        weight_total = quantize_money(sum(use_weights.values(), ZERO_MONEY))
        allocated = ZERO_MONEY
        overflow = ZERO_MONEY
        for i, rate in enumerate(eligible):
            if i == len(eligible) - 1:
                share = quantize_money(leftover - allocated)
            elif weight_total > 0:
                share = quantize_money(leftover * use_weights[rate] / weight_total)
                allocated += share
            else:
                share = ZERO_MONEY
            if share < 0:
                share = ZERO_MONEY
            capped = share if share <= room[rate] else room[rate]
            shares[rate] = quantize_money(shares[rate] + capped)
            room[rate] = quantize_money(room[rate] - capped)
            overflow = quantize_money(overflow + (share - capped))
        leftover = overflow
    return shares


def _correction_from_baseline(
    order: Order, refund: Refund, shipping_vat_rate: int, before: list[VatGroup]
) -> list[CorrectionGroup]:
    """Before/after groups for ``refund`` starting from an explicit baseline.

    The refunded amount is allocated across the rate groups by
    ``_refund_weights_by_rate``, then capped so no rate's After gross goes
    negative. The last group with room absorbs the rounding remainder, and
    any amount that does not fit on its preferred rate spills onto the other
    rates still open. The parts sum to ``refund.amount``.
    """
    if not before:
        return []

    refunded_total = quantize_money(refund.amount)
    weights = _refund_weights_by_rate(order, refund, shipping_vat_rate, before)
    refunded_by_rate = _allocate_refund_shares(before, refunded_total, weights)

    groups: list[CorrectionGroup] = []
    for group in before:
        refunded = refunded_by_rate.get(group.rate, ZERO_MONEY)
        after_gross = quantize_money(group.gross - refunded)
        after_net, after_vat = decompose_gross(after_gross, group.rate)
        groups.append(
            CorrectionGroup(
                rate=group.rate,
                before=group,
                after=VatGroup(rate=group.rate, net=after_net, vat=after_vat, gross=after_gross),
            )
        )
    return groups


def compute_correction_breakdown(
    order: Order, refund: Refund, shipping_vat_rate: int
) -> list[CorrectionGroup]:
    """Per-rate before/after breakdown for a faktura korygująca.

    The first correction's "before" side is ``compute_vat_breakdown`` — the
    same function the original faktura rendered from. That is deliberate: a
    korygująca is only valid if it reconciles against the document it
    corrects, and sharing the function makes agreement structural. (This
    renderer used to decompose the whole document at one flat
    ``store.vat_rate``, so any refund on a mixed-rate or reverse-charge order
    printed VAT that never existed on the original.)

    A later partial refund does not restart from that original sale. Its
    baseline is the previous running total: the faktura breakdown after every
    earlier refund on the order has been applied, in issue order. The second
    document's Before column is therefore the first document's After column,
    and After is that balance minus this refund. Each rate's share is capped
    at the gross still open, so After stays non-negative and the next
    document does not reopen above the cash left. A picker whose rate was
    already zeroed spreads this refund across the groups that remain.

    Reverse charge needs no special case here: such an order's lines carry
    ``vat_rate = 0``, so every group decomposes to net == gross with zero VAT,
    and the correction stays a pure net movement. The *annotation* is the
    renderer's job.
    """
    before = compute_vat_breakdown(order, shipping_vat_rate)
    for prior in _prior_refunds(order, refund):
        before = [
            group.after
            for group in _correction_from_baseline(order, prior, shipping_vat_rate, before)
            if group.after.gross > 0
        ]
    return _correction_from_baseline(order, refund, shipping_vat_rate, before)


def derive_proforma_number(order: Order) -> str:
    """Proforma reference derived 1:1 from the order number (``ORD-`` → ``PF-``).

    Unique + stable per order (the order number is unique), so a client holding
    proformas for several orders can tell them apart and pay each. Not a legal
    series and intentionally distinct from the gap-free faktura ``FV/…`` numbers —
    a proforma that never gets paid must never consume a faktura number.
    """
    number = order.order_number
    if number.startswith("ORD-"):
        return "PF-" + number[len("ORD-") :]
    return "PF-" + number


_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "invoice": "INVOICE",
        "proforma": "PROFORMA INVOICE",
        "invoice_no": "Invoice no.",
        "proforma_no": "Proforma no.",
        "issue_date": "Issue date",
        "order_no": "Order no.",
        "order_date": "Order date",
        "seller": "Seller",
        "bill_to": "Bill to",
        "ship_to": "Ship to",
        "tax_id": "Tax ID",
        "vat_id": "EU VAT ID",
        "reverse_charge": "Reverse charge — VAT to be accounted for by the customer "
        "(Art. 196 of Directive 2006/112/EC).",
        "item": "Item",
        "sku": "SKU",
        "qty": "Qty",
        "unit_price": "Unit price",
        "line_total": "Amount",
        "subtotal": "Subtotal",
        "discount": "Discount",
        "shipping": "Shipping",
        "net": "Net",
        "vat": "VAT",
        "total_due": "Total",
        "payment_method": "Payment method",
        "payment_transfer": "Bank transfer",
        "due_date": "Payment due",
        "status": "Status",
        "thank_you": "Thank you for your order.",
        # Corrective-invoice (faktura korygująca) labels.
        "kor_title": "CORRECTIVE INVOICE",
        "kor_no": "Corrective invoice no.",
        "original_ref": "Issued to invoice",
        "original_date": "Original issue date",
        "refund_reason": "Reason for correction",
        "before_correction": "Before correction",
        "after_correction": "After correction",
        "difference": "Difference (refunded)",
        "kor_thank_you": "Refund has been recorded. Funds will be credited via "
        "the original payment method within 5-10 business days.",
        # Refund-reason translations used on the KOR PDF.
        "refund_reason_defective": "Defective product",
        "refund_reason_wrong_item": "Wrong item shipped",
        "refund_reason_customer_request": "Customer request",
        "refund_reason_lost_in_transit": "Lost in transit",
        "refund_reason_damaged_in_transit": "Damaged in transit",
        "refund_reason_other": "Other",
    },
    "pl": {
        "invoice": "FAKTURA",
        "proforma": "FAKTURA PROFORMA",
        "invoice_no": "Nr faktury",
        "proforma_no": "Nr proformy",
        "issue_date": "Data wystawienia",
        "order_no": "Nr zamówienia",
        "order_date": "Data zamówienia",
        "seller": "Sprzedawca",
        "bill_to": "Nabywca",
        "ship_to": "Adres dostawy",
        "tax_id": "NIP",
        "vat_id": "VAT UE",
        "reverse_charge": "Odwrotne obciążenie — podatek VAT rozlicza nabywca "
        "(art. 196 dyrektywy 2006/112/WE).",
        "item": "Pozycja",
        "sku": "SKU",
        "qty": "Ilość",
        "unit_price": "Cena jedn.",
        "line_total": "Wartość",
        "subtotal": "Suma częściowa",
        "discount": "Rabat",
        "shipping": "Dostawa",
        "net": "Netto",
        "vat": "VAT",
        "total_due": "Razem do zapłaty",
        "payment_method": "Metoda płatności",
        "payment_transfer": "Przelew",
        "due_date": "Termin płatności",
        "status": "Status",
        "thank_you": "Dziękujemy za zamówienie.",
        # Corrective-invoice (faktura korygująca) labels.
        "kor_title": "FAKTURA KORYGUJĄCA",
        "kor_no": "Nr faktury korygującej",
        "original_ref": "Wystawiona do faktury",
        "original_date": "Data wystawienia oryginału",
        "refund_reason": "Przyczyna korekty",
        "before_correction": "Przed korektą",
        "after_correction": "Po korekcie",
        "difference": "Różnica (zwrot)",
        "kor_thank_you": "Zwrot został zarejestrowany. Środki zostaną zwrócone "
        "tą samą metodą płatności w ciągu 5-10 dni roboczych.",
        # Refund-reason translations used on the KOR PDF.
        "refund_reason_defective": "Wadliwy produkt",
        "refund_reason_wrong_item": "Wysłano niewłaściwy produkt",
        "refund_reason_customer_request": "Na życzenie klienta",
        "refund_reason_lost_in_transit": "Zaginął w transporcie",
        "refund_reason_damaged_in_transit": "Uszkodzony w transporcie",
        "refund_reason_other": "Inny",
    },
}

_MUTED = colors.HexColor("#6b7280")
_BORDER = colors.HexColor("#9ca3af")
_RULE = colors.HexColor("#e5e7eb")
_HEAD_BG = colors.HexColor("#f3f4f6")


def build_invoice_pdf(
    order: Order,
    *,
    store: StoreIdentity,
    invoice_number: str,
    issued_at: dt.date,
    is_proforma: bool = False,
    lang: str = "en",
) -> bytes:
    """Render a one-page order invoice PDF and return its bytes.

    Reads only its arguments — ``order`` (eager-loaded ``items`` + ``user``),
    ``store``, and the resolved ``invoice_number``/``issued_at`` — with no DB
    access, so it is unit-testable in isolation. The caller resolves whether this
    is a numbered faktura or a ``is_proforma`` document (see ``render_invoice_pdf``):
    a proforma uses the proforma title + reference and is not part of the legal
    series. ``issued_at`` is the stable issue date (a faktura's is stamped once at
    allocation; a proforma's is the render day).
    """
    _ensure_fonts_registered()
    labels = _LABELS.get(lang, _LABELS["en"])
    title_label = labels["proforma"] if is_proforma else labels["invoice"]
    number_label = labels["proforma_no"] if is_proforma else labels["invoice_no"]
    currency = order.currency

    def money(amount: Decimal) -> str:
        return f"{amount:,.2f} {currency}"

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"{title_label} {invoice_number}",
    )

    sample = getSampleStyleSheet()
    base = ParagraphStyle(
        "inv_base", parent=sample["Normal"], fontName=_FONT_REGULAR, fontSize=9, leading=13
    )
    title_style = ParagraphStyle(
        "inv_title", parent=base, fontName=_FONT_BOLD, fontSize=22, leading=26
    )
    right = ParagraphStyle("inv_right", parent=base, alignment=TA_RIGHT)
    footer = ParagraphStyle("inv_footer", parent=base, textColor=_MUTED)

    order_date = order.created_at.date().isoformat() if order.created_at else ""
    meta = "<br/>".join(
        [
            f"<b>{number_label}:</b> {_esc(invoice_number)}",
            f"<b>{labels['issue_date']}:</b> {issued_at.isoformat()}",
            f"<b>{labels['order_no']}:</b> {_esc(order.order_number)}",
            f"<b>{labels['order_date']}:</b> {order_date}",
        ]
    )
    header = Table(
        [[Paragraph(_esc(title_label), title_style), Paragraph(meta, right)]],
        colWidths=[doc.width * 0.55, doc.width * 0.45],
    )
    header.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    # Seller block.
    seller = _seller_lines(order, store, labels)

    # Buyer block — company details when present, else the person (guest
    # orders bill to the guest email).
    buyer = _buyer_lines(order, labels)
    if is_reverse_charge(order) and order.buyer_vat_id:
        buyer.append(f"{labels['vat_id']}: {_esc(order.buyer_vat_id)}")

    parties = Table(
        [[Paragraph("<br/>".join(seller), base), Paragraph("<br/>".join(buyer), base)]],
        colWidths=[doc.width * 0.5, doc.width * 0.5],
    )
    parties.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (0, -1), 0),
                ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
            ]
        )
    )

    # Ship-to block.
    ship = [f"<b>{labels['ship_to']}</b>", _esc(order.shipping_address or "")]
    ship_city = " ".join(p for p in (order.shipping_postal_code, order.shipping_city) if p)
    if ship_city:
        ship.append(_esc(ship_city))
    if order.shipping_country:
        ship.append(_esc(order.shipping_country))
    ship_para = Paragraph("<br/>".join(ship), base)

    # Line items.
    item_rows: list[list] = [
        [labels["item"], labels["sku"], labels["qty"], labels["unit_price"], labels["line_total"]]
    ]
    for it in order.items:
        item_rows.append(
            [
                Paragraph(_esc(_item_label(it)), base),
                Paragraph(_esc(it.product_sku) if it.product_sku else "—", base),
                str(it.quantity),
                money(it.unit_price),
                money(it.total_price),
            ]
        )
    items_tbl = Table(
        item_rows,
        colWidths=[
            doc.width * 0.42,
            doc.width * 0.16,
            doc.width * 0.08,
            doc.width * 0.17,
            doc.width * 0.17,
        ],
        repeatRows=1,
    )
    items_tbl.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), _FONT_REGULAR),
                ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("BACKGROUND", (0, 0), (-1, 0), _HEAD_BG),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, _BORDER),
                ("LINEBELOW", (0, 1), (-1, -1), 0.25, _RULE),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )

    # Totals. When the seller is a VAT payer (store.vat_rate > 0) the faktura
    # shows a per-rate net/VAT breakdown (a mixed-rate cart bills 23/8/5/0
    # separately); for a single-rate cart this collapses to one net/VAT pair
    # whose values equal decompose_gross(order.total, rate).
    totals_rows = [
        [labels["subtotal"], money(order.subtotal)],
    ]
    # Coupon discount line (only when one was applied) — shown as a negative
    # amount between subtotal and shipping. The per-rate breakdown allocates the
    # discount across groups, so net/VAT stay internally consistent.
    discount = order.discount or ZERO_MONEY
    if discount > 0:
        discount_label = labels["discount"]
        if order.coupon_code:
            discount_label = f"{discount_label} ({order.coupon_code})"
        totals_rows.append([discount_label, f"-{money(discount)}"])
    totals_rows.append([labels["shipping"], money(order.shipping)])
    if store.vat_rate > 0:
        for group in compute_vat_breakdown(order, store.vat_rate):
            totals_rows.append([f"{labels['net']} ({group.rate}%)", money(group.net)])
            totals_rows.append([f"{labels['vat']} ({group.rate}%)", money(group.vat)])
    totals_rows.append([labels["total_due"], money(order.total)])
    last = len(totals_rows) - 1
    totals_tbl = Table(totals_rows, colWidths=[doc.width * 0.28, doc.width * 0.22])
    totals_tbl.hAlign = "RIGHT"
    totals_tbl.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), _FONT_REGULAR),
                ("FONTNAME", (0, last), (-1, last), _FONT_BOLD),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("LINEABOVE", (0, last), (-1, last), 0.5, _BORDER),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )

    # Payment + status.
    status_str = order.status.value if hasattr(order.status, "value") else str(order.status)
    pay_bits = []
    # Net terms (pay on account): the faktura is the pay-by-invoice instrument —
    # render "bank transfer" + the printed ``termin płatności`` (due date) so it's
    # a compliant Polish VAT faktura with payment terms, not a raw method code.
    if order.payment_method == "net_terms":
        pay_bits.append(f"<b>{labels['payment_method']}:</b> {_esc(labels['payment_transfer'])}")
        if order.payment_due_at:
            pay_bits.append(
                f"<b>{labels['due_date']}:</b> {order.payment_due_at.date().isoformat()}"
            )
    elif order.payment_method:
        pay_bits.append(f"<b>{labels['payment_method']}:</b> {_esc(order.payment_method)}")
    pay_bits.append(f"<b>{labels['status']}:</b> {_esc(status_str)}")
    # Mandatory reverse-charge annotation (odwrotne obciążenie).
    if is_reverse_charge(order):
        pay_bits.append(f"<b>{labels['reverse_charge']}</b>")
    pay_para = Paragraph("<br/>".join(pay_bits), base)

    doc.build(
        [
            header,
            Spacer(1, 8 * mm),
            parties,
            Spacer(1, 5 * mm),
            ship_para,
            Spacer(1, 8 * mm),
            items_tbl,
            Spacer(1, 6 * mm),
            totals_tbl,
            Spacer(1, 8 * mm),
            pay_para,
            Spacer(1, 10 * mm),
            Paragraph(_esc(labels["thank_you"]), footer),
        ]
    )
    return buf.getvalue()


def render_invoice_pdf(
    db: Session, order: Order, *, store: StoreIdentity, lang: str = "en"
) -> bytes:
    """Render the right document for an order: a numbered faktura, else a proforma.

    Looks up the ``invoices`` registry — an order gains a faktura on its
    ``pending → paid`` transition — and feeds the resolved number + stable issue
    date into the pure ``build_invoice_pdf``. Orders without a registry row
    (pending, cancelled) render a proforma bearing the order-derived reference.
    """
    issued = crud_invoice.get_by_order_id(db, order.id)
    if issued is not None:
        return build_invoice_pdf(
            order,
            store=store,
            invoice_number=issued.invoice_number,
            issued_at=issued.issued_at.date(),
            is_proforma=False,
            lang=lang,
        )
    return build_invoice_pdf(
        order,
        store=store,
        invoice_number=derive_proforma_number(order),
        issued_at=dt.date.today(),
        is_proforma=True,
        lang=lang,
    )


# ----------------------------------------------------------------------
# Faktura korygująca (corrective invoice for a refund)
# ----------------------------------------------------------------------


def _localized_refund_reason(reason: str, labels: dict[str, str]) -> str:
    """Translate the raw enum value to its EN/PL label, falling back to the value."""
    return labels.get(f"refund_reason_{reason}", reason)


def build_corrective_invoice_pdf(
    refund: Refund,
    *,
    order: Order,
    store: StoreIdentity,
    kor_number: str,
    issued_at: dt.date,
    original_invoice_number: str,
    original_issued_at: dt.date,
    lang: str = "en",
) -> bytes:
    """Render a one-page faktura korygująca PDF and return its bytes.

    Reads only its arguments: ``refund`` (and its line picker), the order
    (items, buyer, and ``order.refunds``, so a later partial opens from the
    previous running total), ``store``, and the resolved KOR / original
    faktura references. No explicit queries — those relationships must already
    be loaded, or the session that loaded the order must still be open.
    ``render_corrective_invoice_pdf`` is the DB-aware orchestrator that looks
    up the KOR registry and the original ``invoices`` row before calling this.

    Layout (mirrors a real PL faktura korygująca):

    - Header: title + KOR number + issue date.
    - Reference block: original invoice number + its issue date + the refund
      reason (translated).
    - Seller / buyer, carrying the same identifiers the original faktura did
      (including both EU VAT-IDs under reverse charge).
    - Line items table — the picked refund lines when the refund has a picker,
      else the order's lines.
    - **Before / After / Difference** columns, broken down **per VAT rate**
      (23 / 8 / 5 / 0) from ``compute_correction_breakdown``, plus the gross
      total row. The first refund's Before is the original sale; a later
      partial opens from the previous running total. The difference column
      is the legal "wartość korekty" for this refund only.
    - The reverse-charge annotation, when the order was reverse-charged.
    """
    _ensure_fonts_registered()
    labels = _LABELS.get(lang, _LABELS["en"])
    currency = order.currency

    def money(amount: Decimal) -> str:
        return f"{amount:,.2f} {currency}"

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"{labels['kor_title']} {kor_number}",
    )

    sample = getSampleStyleSheet()
    base = ParagraphStyle(
        "kor_base", parent=sample["Normal"], fontName=_FONT_REGULAR, fontSize=9, leading=13
    )
    title_style = ParagraphStyle(
        "kor_title", parent=base, fontName=_FONT_BOLD, fontSize=22, leading=26
    )
    right = ParagraphStyle("kor_right", parent=base, alignment=TA_RIGHT)
    footer = ParagraphStyle("kor_footer", parent=base, textColor=_MUTED)

    # Header.
    meta = "<br/>".join(
        [
            f"<b>{labels['kor_no']}:</b> {_esc(kor_number)}",
            f"<b>{labels['issue_date']}:</b> {issued_at.isoformat()}",
            f"<b>{labels['order_no']}:</b> {_esc(order.order_number)}",
        ]
    )
    header = Table(
        [[Paragraph(_esc(labels["kor_title"]), title_style), Paragraph(meta, right)]],
        colWidths=[doc.width * 0.55, doc.width * 0.45],
    )
    header.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    # Original-invoice reference + refund reason.
    reason_label = _localized_refund_reason(refund.reason, labels)
    ref_para = Paragraph(
        "<br/>".join(
            [
                f"<b>{labels['original_ref']}:</b> {_esc(original_invoice_number)}",
                f"<b>{labels['original_date']}:</b> {original_issued_at.isoformat()}",
                f"<b>{labels['refund_reason']}:</b> {_esc(reason_label)}",
            ]
        ),
        base,
    )

    # Seller / buyer — must carry the SAME identifiers the original faktura did.
    # A korygująca that drops the reverse-charge VAT-IDs stops evidencing the
    # transaction it is correcting.
    seller = _seller_lines(order, store, labels)

    buyer = _buyer_lines(order, labels)
    if is_reverse_charge(order) and order.buyer_vat_id:
        buyer.append(f"{labels['vat_id']}: {_esc(order.buyer_vat_id)}")

    parties = Table(
        [[Paragraph("<br/>".join(seller), base), Paragraph("<br/>".join(buyer), base)]],
        colWidths=[doc.width * 0.5, doc.width * 0.5],
    )
    parties.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (0, -1), 0),
                ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
            ]
        )
    )

    # Line items — the lines actually coming back when the refund carries a
    # picker, else the original order's lines. Listing all of them for a
    # PARTIAL refund would claim the whole order was corrected while the totals
    # block corrects a fraction of it, so the picker is used whenever present.
    item_rows: list[list] = [
        [labels["item"], labels["sku"], labels["qty"], labels["unit_price"], labels["line_total"]]
    ]
    refunded_lines = [item for item in (refund.items or []) if item.order_item is not None]
    if refunded_lines:
        rendered = [
            (
                item.order_item,
                item.quantity,
                quantize_money(item.order_item.unit_price * item.quantity),
            )
            for item in refunded_lines
        ]
    else:
        rendered = [(it, it.quantity, quantize_money(it.total_price)) for it in order.items]
    for order_item, quantity, line_total in rendered:
        item_rows.append(
            [
                Paragraph(_esc(_item_label(order_item)), base),
                Paragraph(_esc(order_item.product_sku) if order_item.product_sku else "—", base),
                str(quantity),
                money(order_item.unit_price),
                money(line_total),
            ]
        )
    items_tbl = Table(
        item_rows,
        colWidths=[
            doc.width * 0.42,
            doc.width * 0.16,
            doc.width * 0.08,
            doc.width * 0.17,
            doc.width * 0.17,
        ],
        repeatRows=1,
    )
    items_tbl.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), _FONT_REGULAR),
                ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("BACKGROUND", (0, 0), (-1, 0), _HEAD_BG),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, _BORDER),
                ("LINEBELOW", (0, 1), (-1, -1), 0.25, _RULE),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )

    # Before / After / Difference totals (the legal "wartość korekty" block),
    # broken down PER VAT RATE. The total row is the sum of those groups so it
    # cannot drift from them: a later partial refund opens from the previous
    # running total, not from ``order.total`` again.
    correction = compute_correction_breakdown(order, refund, store.vat_rate)
    if correction:
        before_gross = quantize_money(sum((group.before.gross for group in correction), ZERO_MONEY))
        after_gross = quantize_money(sum((group.after.gross for group in correction), ZERO_MONEY))
    else:
        prior_refunded = quantize_money(
            sum((prior.amount for prior in _prior_refunds(order, refund)), ZERO_MONEY)
        )
        before_gross = quantize_money(quantize_money(order.total) - prior_refunded)
        after_gross = quantize_money(before_gross - quantize_money(refund.amount))
    diff_gross = quantize_money(after_gross - before_gross)

    totals_rows: list[list[str]] = [
        ["", labels["before_correction"], labels["after_correction"], labels["difference"]],
    ]
    if store.vat_rate > 0:
        for group in correction:
            totals_rows.append(
                [
                    f"{labels['net']} ({group.rate}%)",
                    money(group.before.net),
                    money(group.after.net),
                    money(group.diff_net),
                ]
            )
            totals_rows.append(
                [
                    f"{labels['vat']} ({group.rate}%)",
                    money(group.before.vat),
                    money(group.after.vat),
                    money(group.diff_vat),
                ]
            )
    totals_rows.append(
        [labels["total_due"], money(before_gross), money(after_gross), money(diff_gross)]
    )
    last = len(totals_rows) - 1
    totals_tbl = Table(
        totals_rows,
        colWidths=[doc.width * 0.22, doc.width * 0.26, doc.width * 0.26, doc.width * 0.26],
    )
    totals_tbl.hAlign = "RIGHT"
    totals_tbl.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), _FONT_REGULAR),
                ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD),
                ("FONTNAME", (0, last), (-1, last), _FONT_BOLD),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ("BACKGROUND", (0, 0), (-1, 0), _HEAD_BG),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, _BORDER),
                ("LINEABOVE", (0, last), (-1, last), 0.5, _BORDER),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )

    story: list = [
        header,
        Spacer(1, 6 * mm),
        ref_para,
        Spacer(1, 6 * mm),
        parties,
        Spacer(1, 8 * mm),
        items_tbl,
        Spacer(1, 6 * mm),
        totals_tbl,
    ]
    # The reverse-charge annotation is mandatory on the correction too: the
    # corrected document must still say who accounts for the VAT.
    if is_reverse_charge(order):
        story += [Spacer(1, 6 * mm), Paragraph(f"<b>{labels['reverse_charge']}</b>", base)]
    story += [Spacer(1, 10 * mm), Paragraph(_esc(labels["kor_thank_you"]), footer)]

    doc.build(story)
    return buf.getvalue()


def render_corrective_invoice_pdf(
    db: Session, refund: Refund, *, store: StoreIdentity, lang: str = "en"
) -> bytes | None:
    """Render the issued faktura korygująca for a refund, or None if none was issued.

    Looks up the ``corrective_invoices`` registry (the KOR is assigned in the
    same transaction as the refund — see ``crud_corrective.issue_for_refund``)
    and feeds the resolved KOR + original faktura references into the pure
    ``build_corrective_invoice_pdf``. Returns ``None`` when the refund has no
    KOR (a refund against an order that never had a faktura — legacy or a
    future "refund without invoice" path).
    """
    kor = crud_corrective.get_by_refund_id(db, refund.id)
    if kor is None:
        return None
    original = kor.original_invoice
    return build_corrective_invoice_pdf(
        refund,
        order=refund.order,
        store=store,
        kor_number=kor.kor_number,
        issued_at=kor.issued_at.date(),
        original_invoice_number=original.invoice_number,
        original_issued_at=original.issued_at.date(),
        lang=lang,
    )
