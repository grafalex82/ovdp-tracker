"""Refresh independent bank snapshots and calculate offers on their quotation dates."""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from .analytics import xirr
from .db import Database
from .money import parse_money
from .nbu import NbuClient, NbuError
from .privatbank import BANK_NAME, PROVIDER_KEY, PrivatBankClient, PrivatBankError

CURRENCIES = ("UAH", "USD", "EUR")


class OfferRefreshError(ValueError):
    """Bank quotations could not be loaded or validated; the saved snapshot remains unchanged."""


def _nominal_rate(offer: dict, result: dict | None) -> dict:
    # Preserve the batch lookup's per-ISIN reason without reusing a previous snapshot or portfolio issue.
    if result is None or result["data"] is None:
        error = result["error"] if result is not None else "NBU reference data is unavailable."
        return {"nominal_rate": None, "nominal_rate_error": error}
    issue = result["data"]["issue"]

    # Accept reference data only when its currency and maturity agree with the bank's quotation.
    if issue["currency"] != offer["currency"]:
        return {"nominal_rate": None, "nominal_rate_error": "NBU currency differs from the bank quotation."}
    if issue["maturity_date"] != offer["maturity_date"]:
        return {"nominal_rate": None, "nominal_rate_error": "NBU maturity differs from the bank quotation."}

    # Validate the nominal percentage independently of either source's payment calendar or bank yield.
    rate = issue["nominal_rate"]
    try:
        if not isinstance(rate, str) or not Decimal(rate).is_finite() or Decimal(rate) < 0:
            raise ValueError
    except (ValueError, InvalidOperation):
        return {"nominal_rate": None, "nominal_rate_error": "NBU nominal rate must be a finite nonnegative percentage."}
    return {"nominal_rate": rate, "nominal_rate_error": None}


def refresh_offers(database: Database, bank_client: PrivatBankClient, nbu_client: NbuClient) -> dict:
    """Replace all PrivatBank currencies through database after one bank fetch and one NBU batch lookup.

    Use the supplied clients without retaining their sessions or reusing old reference data.
    Return the saved normalized snapshot with a UTC fetched_at and an optional nbu_warning.
    Bank failures raise OfferRefreshError; NBU failures leave new prices usable with unknown nominal rates.
    Storage exceptions propagate unchanged, and a failed replacement preserves the previous snapshot.
    """
    # Fetch and validate all currencies before opening any storage write transaction.
    try:
        offers = bank_client.fetch_offers()
    except PrivatBankError as error:
        raise OfferRefreshError(f"Could not refresh bank offers: {error}") from error

    # Supplement the whole fresh set once, allowing a directory failure without losing valid bank prices.
    reference, warning = {}, None
    if offers:
        try:
            reference = nbu_client.lookup_many([offer["isin"] for offer in offers])
        except NbuError as error:
            warning = f"NBU reference data is unavailable: {error}"
    enriched = []
    for offer in offers:
        nominal = _nominal_rate(offer, reference.get(offer["isin"]))
        if warning:
            nominal = {"nominal_rate": None, "nominal_rate_error": warning}
        enriched.append({**offer, **nominal})

    # Publish a complete or successfully empty snapshot in the storage API's single atomic write.
    snapshot = {
        "provider_key": PROVIDER_KEY, "bank_name": BANK_NAME,
        "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "offers": enriched, "nbu_warning": warning,
    }
    database.replace_bank_offer_snapshot(snapshot)
    return snapshot


def _prepare_offer(offer: dict) -> dict:
    # Preserve the source fields and calculate the term from this row's quotation date.
    quote_date = date.fromisoformat(offer["quote_date"])
    maturity_date = date.fromisoformat(offer["maturity_date"])
    row = {**offer, "days_to_maturity": (maturity_date - quote_date).days}
    calendar_error = offer.get("calendar_error")
    if not offer.get("calendar"):
        calendar_error = calendar_error or "Missing payment calendar."
    row.update({"calendar_error": calendar_error, "next_coupon": None, "flows": []})

    # Do not calculate from a partial calendar or manufacture an unknown coupon amount.
    if calendar_error:
        row["xirr"] = {"rate": None, "reason": "invalid_calendar"}
        return row

    # Retain each future payment's own exact amount, including zero and quotation-day coupons.
    events = sorted(
        (event for event in offer["calendar"] if event["payment_date"] >= offer["quote_date"]),
        key=lambda event: (event["payment_date"], event["kind"]),
    )
    row["next_coupon"] = next((dict(event) for event in events if event["kind"] == "coupon"), None)
    row["flows"] = [{"date": offer["quote_date"], "amount": parse_money(offer["purchase_price"]).copy_negate()}]
    row["flows"].extend(
        {"date": event["payment_date"], "amount": parse_money(event["amount"])} for event in events
    )

    # Let the shared solver net same-day events and retain its unrounded rate or failure reason.
    row["xirr"] = xirr(row["flows"])
    return row


def prepare_offer_rows(snapshot: dict | None, currency: str = "UAH") -> list[dict]:
    """Return one currency's saved offers ordered by maturity and ISIN, without network or storage operations.

    Use UAH for an unknown currency and return an empty list for an absent or empty snapshot.
    Each new row adds days_to_maturity, next_coupon, Decimal flows and a fractional xirr result.
    A missing next_coupon with no calendar_error means there are no future coupons. Zero coupons remain real events.
    """
    # Select a single supported currency without changing any saved quotation data.
    currency = currency if currency in CURRENCIES else "UAH"
    offers = [] if snapshot is None else [offer for offer in snapshot["offers"] if offer["currency"] == currency]

    # Calculate each row on its own quotation date and keep the catalogue's deterministic initial order.
    ordered = sorted(offers, key=lambda offer: (offer["maturity_date"], offer["isin"]))
    return [_prepare_offer(offer) for offer in ordered]
