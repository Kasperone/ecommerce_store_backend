"""B2B price-list resolution for a shopping user (Shopify-gap P2 #14).

The single choke point that answers: "for this authenticated user, what
negotiated prices apply?" Both the money-path (checkout, ``create_with_items``)
and the storefront display path (product reads) go through
``resolve_active_entry_map`` and ``price_for`` so they can never diverge.

A user gets negotiated pricing iff: they have an **active** company membership
(``crud_company_user.get_active_membership``), their company has a
``price_list_id``, and that price list is **active**. Otherwise ``None`` — the
caller keeps catalog prices everywhere. Guests (``user_id is None``) always get
``None``.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

from app import crud
from app.models.price_list import PriceListEntry
from app.models.product import Product
from app.models.product_variant import ProductVariant


def resolve_active_entry_map(
    db: Session, *, user_id: int | None
) -> dict[tuple[int, int | None], PriceListEntry] | None:
    """The ``(product_id, variant_id) -> entry`` map for ``user_id``, or ``None``.

    ``None`` means "no negotiated pricing applies" (guest, non-B2B account,
    company with no list, or an inactive list). An empty dict is possible for an
    active-but-entryless list — the caller then keeps catalog everywhere, which
    is the same net effect as ``None`` but distinguishes "list exists, no entry
    for this product" cleanly.
    """
    if user_id is None:
        return None
    membership = crud.company_user.get_active_membership(db, user_id=user_id)
    if membership is None:
        return None
    price_list_id = membership.company.price_list_id
    if price_list_id is None:
        return None
    price_list = crud.price_list.get(db, price_list_id)
    if price_list is None or not price_list.is_active:
        return None
    return crud.price_list.resolve_entry_map(db, price_list_id=price_list_id)


def _stamp_negotiated_prices(
    target: Product | ProductVariant,
    entry_map: dict[tuple[int, int | None], PriceListEntry] | None,
    *,
    product_id: int,
    variant_id: int | None,
) -> None:
    """Write the three currency prices ``price_for`` would charge for this grain.

    Always writes, including ``None``, so a stamp from an earlier call on the
    same ORM instance (a session reused across requests) cannot leak. ``None``
    for a currency means checkout keeps the catalog price in that currency.
    A variant uses the same grain precedence as checkout: its own entry wins,
    otherwise the product-grain entry. A variant entry that lacks a currency
    does not fall through to the product entry for that currency.
    """
    if entry_map is None:
        usd = pln = eur = None
    else:
        usd = crud.price_list.price_for(
            entry_map, product_id=product_id, variant_id=variant_id, currency="USD"
        )
        pln = crud.price_list.price_for(
            entry_map, product_id=product_id, variant_id=variant_id, currency="PLN"
        )
        eur = crud.price_list.price_for(
            entry_map, product_id=product_id, variant_id=variant_id, currency="EUR"
        )
    # Shadow the ClassVar transient in the instance __dict__ (getattr /
    # Pydantic from_attributes read it there first). Writing __dict__ keeps
    # both linters happy — direct assignment trips pyright's assign-to-
    # classvar check, and setattr with a literal name trips ruff B010.
    target.__dict__["b2b_price_usd"] = usd
    target.__dict__["b2b_price_pln"] = pln
    target.__dict__["b2b_price_eur"] = eur


def annotate_products_for_user(
    db: Session, *, products: Iterable[Product], user_id: int | None
) -> None:
    """Set ``b2b_price_usd/pln/eur`` on each product and its variants (in place).

    Reads the caller's active price list once. The product fields are the
    **product-grain** negotiated prices (``ProductResponse``). Each variant is
    stamped with the price checkout would charge for that variant
    (variant-grain wins, else product-grain), which ``ProductVariantPublic``
    surfaces on the detail payload. Guests and non-B2B callers are stamped
    ``None``. A currency checkout would leave at the catalog price is ``None``.
    """
    entry_map = resolve_active_entry_map(db, user_id=user_id)
    for product in products:
        _stamp_negotiated_prices(product, entry_map, product_id=product.id, variant_id=None)
        for variant in product.variants:
            _stamp_negotiated_prices(
                variant, entry_map, product_id=product.id, variant_id=variant.id
            )
