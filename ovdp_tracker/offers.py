"""Refresh bank snapshots, calculate quotation-date yields and estimate income starting today."""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import re

from .analytics import xirr
from .db import Database
from .money import parse_money
from .nbu import NbuClient, NbuError
from .privatbank import BANK_NAME, PROVIDER_KEY, PrivatBankClient, PrivatBankError
from .purchases import IssueValidationError, parse_date, validate_imported_issue

CURRENCIES = ("UAH", "USD", "EUR")


class OfferRefreshError(ValueError):
    """Bank quotations could not be loaded or validated; the saved snapshot remains unchanged."""


class ManualOfferValidationError(ValueError):
    """Carry manual quotation or NBU validation errors by field."""


    def __init__(self, errors: dict):
        """Store field-to-message mappings from errors for callers displaying a quotation form."""
        super().__init__("The manual quotation contains invalid fields.")
        self.errors = errors


def _validate_manual_values(values: dict) -> dict:
    # Check user-supplied fields before making any network request or storage write.
    errors = {}
    raw_isin = values.get("isin", "")
    isin = raw_isin.strip().upper() if isinstance(raw_isin, str) else ""
    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        errors["isin"] = "Enter a complete 12-character ISIN."
    raw_bank = values.get("bank_name", "")
    bank_name = raw_bank.strip() if isinstance(raw_bank, str) else ""
    if not bank_name:
        errors["bank_name"] = "Bank name must not be empty."
    try:
        price = parse_money(values.get("purchase_price", ""))
        if price <= 0:
            raise ValueError("Purchase price must be positive.")
    except ValueError as error:
        errors["purchase_price"] = str(error)
    try:
        raw_date = values.get("quote_date", "")
        if not isinstance(raw_date, str):
            raise ValueError("Enter a valid date in YYYY-MM-DD format.")
        quote_date = parse_date(raw_date).isoformat()
    except ValueError as error:
        errors["quote_date"] = str(error)
    if errors:
        raise ManualOfferValidationError(errors)
    return {"isin": isin, "bank_name": bank_name, "purchase_price": str(price), "quote_date": quote_date}


def _load_manual_issue(nbu_client: NbuClient, isin: str) -> dict:
    # Fetch and validate the complete NBU calendar independently of the portfolio.
    try:
        imported = validate_imported_issue(nbu_client.lookup(isin))
    except NbuError as error:
        raise ManualOfferValidationError({"isin": str(error)}) from error
    except IssueValidationError as error:
        raise ManualOfferValidationError({"nbu": "; ".join(error.errors.values())}) from error
    issue = imported["issue"]
    if issue["isin"] != isin:
        raise ManualOfferValidationError({"isin": "NBU returned a different ISIN."})

    # Store all source events, including historical and zero coupons, for later calculations.
    calendar = [
        {"kind": event["kind"], "payment_date": event["planned_date"], "amount": event["amount"]}
        for event in imported["payments"]
    ]
    return {
        **issue,
        "calendar": calendar, "calendar_complete": True, "calendar_error": None, "nominal_rate_error": None,
    }


def prepare_manual_offer(nbu_client: NbuClient, values: dict) -> dict:
    """Validate quotation values and return them with freshly loaded, validated NBU issue data.

    Require ISIN, bank_name, purchase_price and quote_date strings; validation and NBU failures
    raise ManualOfferValidationError with field-specific messages. Do not save the quotation.
    """

    # Validate the requested fields before fetching a fresh, independently checked NBU issue.
    fields = _validate_manual_values(values)
    return {**_load_manual_issue(nbu_client, fields["isin"]), **fields}


def create_manual_offer(database: Database, nbu_client: NbuClient, values: dict) -> dict:
    """Validate values, load the NBU issue and calendar, and save a manual quotation through database.

    Require ISIN, bank_name, purchase_price and quote_date strings. Return the saved quotation;
    validation and NBU failures raise ManualOfferValidationError with field-specific messages.
    Storage errors propagate without changing portfolio records.
    """

    # Load the source again on saving so submitted preview fields cannot override NBU data.
    return database.add_manual_bank_offer(prepare_manual_offer(nbu_client, values))


def update_manual_offer(database: Database, nbu_client: NbuClient, offer_id: int, values: dict) -> dict | None:
    """Update manual offer_id from values and return it, or None if the manual quotation does not exist.

    Reuse saved NBU data when ISIN is unchanged; otherwise fetch and validate the new issue before writing.
    Reject invalid input, failed lookups and concurrent changes without overwriting the existing quotation.
    """

    # Find the original manual quotation and validate all user-supplied fields.
    existing = database.get_manual_bank_offer(offer_id)
    if existing is None:
        return None
    fields = _validate_manual_values(values)

    # Reload source data only for a different ISIN and keep the original quote on any lookup failure.
    source = existing if fields["isin"] == existing["isin"] else _load_manual_issue(nbu_client, fields["isin"])
    updated = {**source, **fields}

    # Recheck the original under the write lock to avoid overwriting a concurrent edit or deletion.
    with database.transaction():
        current = database.get_manual_bank_offer(offer_id)
        if current != existing:
            raise ManualOfferValidationError({"form": "The quotation changed. Reload it and retry."})
        return database.update_manual_bank_offer(offer_id, updated)


def delete_manual_offer(database: Database, offer_id: int) -> bool:
    """Delete the manual quotation with offer_id and return whether it existed."""
    return database.delete_manual_bank_offer(offer_id)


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


def _total_income(offer: dict, today: date) -> dict:
    # Refuse incomplete legacy calendars when today's cutoff precedes their saved quotation-date cutoff.
    if today.isoformat() < offer["quote_date"] and not offer.get("calendar_complete"):
        return {"total_income": None, "total_income_error": "Refresh bank offers to calculate income from today."}
    redemptions = [event for event in offer["calendar"] if event["kind"] == "redemption"]
    if len(redemptions) != 1:
        return {"total_income": None, "total_income_error": "The calendar must contain exactly one redemption."}

    # Use the actual principal and each coupon from today onward, including today's and zero-value coupons.
    amounts = [parse_money(redemptions[0]["amount"]), parse_money(offer["purchase_price"]).copy_negate()]
    amounts.extend(
        parse_money(event["amount"]) for event in offer["calendar"]
        if event["kind"] == "coupon" and event["payment_date"] >= today.isoformat()
    )

    # Reserve enough decimal digits for an exact sum even under a caller's small precision context.
    with localcontext() as context:
        context.prec = max(amount.adjusted() for amount in amounts) + 3 + len(str(len(amounts)))
        return {"total_income": sum(amounts, Decimal("0.00")), "total_income_error": None}


def _prepare_offer(offer: dict, today: date) -> dict:
    # Preserve the source fields and calculate the term from this row's quotation date.
    quote_date = date.fromisoformat(offer["quote_date"])
    maturity_date = date.fromisoformat(offer["maturity_date"])
    row = {**offer, "days_to_maturity": (maturity_date - quote_date).days}
    calendar_error = offer.get("calendar_error")
    if not offer.get("calendar"):
        calendar_error = calendar_error or "Missing payment calendar."
    row.update({
        "calendar_error": calendar_error, "next_coupon": None, "flows": [],
        "total_income": None, "total_income_error": calendar_error,
    })

    # Do not calculate from a partial calendar or manufacture an unknown coupon amount.
    if calendar_error:
        row["xirr"] = {"rate": None, "reason": "invalid_calendar"}
        return row

    # Calculate today's monetary income independently of the quotation-date yield.
    row.update(_total_income(offer, today))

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


def prepare_offer_rows(snapshot: dict | None, currency: str = "UAH", *, today: date | None = None) -> list[dict]:
    """Return one currency's saved offers ordered by maturity and ISIN, without network or storage operations.

    Use UAH for an unknown currency and return an empty list for an absent or empty snapshot.
    Each new row adds days_to_maturity, next_coupon, Decimal flows, total_income and a fractional xirr result.
    Total income uses coupons from today inclusively plus redemption principal minus the purchase price.
    Use the local current date when today is omitted; incomplete calendars return an income error instead.
    A missing next_coupon with no calendar_error means there are no future coupons. Zero coupons remain real events.
    """
    # Select a single supported currency without changing any saved quotation data.
    currency = currency if currency in CURRENCIES else "UAH"
    offers = [] if snapshot is None else [offer for offer in snapshot["offers"] if offer["currency"] == currency]
    today = today if today is not None else date.today()

    # Calculate each row on its own quotation date and keep the catalogue's deterministic initial order.
    ordered = sorted(offers, key=lambda offer: (offer["maturity_date"], offer["isin"]))
    return [_prepare_offer(offer, today) for offer in ordered]


def prepare_saved_offer_rows(database: Database, currency: str = "UAH", *, today: date | None = None) -> list[dict]:
    """Calculate saved bank quotations for currency using database and the optional local today date.

    Return rows with their bank, provider and calendar source, retaining each quotation's own date and calendar.
    Use UAH for unsupported currencies and perform no network requests or storage writes.
    """

    # Read all sources together, retaining the authoritative bank and source identity of each saved row.
    offers = database.list_bank_offers()
    for offer in offers:
        offer["calendar_source"] = "НБУ" if offer["provider_key"] == "manual" else offer["bank_name"]

    # Reuse the existing filtering, ordering and per-quotation financial calculations.
    return prepare_offer_rows({"offers": offers}, currency, today=today)
