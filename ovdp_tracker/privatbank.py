"""Fetch public Privat24 bond quotes in a fresh anonymous cookie session."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from http.cookiejar import CookieJar
import json
import re
import ssl
from urllib.error import URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import certifi

from ovdp_tracker.money import operation_amount, parse_money

PROVIDER_KEY = "privatbank"
BANK_NAME = "ПриватБанк"
ORIGIN = "https://next.privat24.ua/"
INIT_URL = urljoin(ORIGIN, "api/p24/init")
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class PrivatBankError(ValueError):
    """Public quotes could not be loaded or their required fields are invalid."""


class _NoRedirects(HTTPRedirectHandler):
    """Keep anonymous session requests on the explicitly validated URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Leave redirects unhandled so no session data reaches another endpoint."""
        return None


def _bonds_url(base_url: str) -> str:
    # Reject ambiguous URL spelling before resolving the public session's relative base.
    if not isinstance(base_url, str) or not base_url or not base_url.isascii():
        raise PrivatBankError("Privat24 returned an invalid public API address.")
    if "\\" in base_url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in base_url):
        raise PrivatBankError("Privat24 returned an invalid public API address.")

    # Allow only HTTPS on the bank's origin, without credentials, parameters or a fragment.
    try:
        base = urlsplit(urljoin(ORIGIN, base_url))
        valid = (
            base.scheme == "https" and base.hostname == "next.privat24.ua" and base.port in (None, 443)
            and base.username is None and base.password is None and not base.query and not base.fragment
            and base.path.endswith("/")
        )
    except ValueError:
        valid = False
    if not valid:
        raise PrivatBankError("Privat24 returned an invalid public API address.")
    return urljoin(base.geturl(), "bonds")


def _reject_constant(value: str):
    raise ValueError("Nonfinite JSON numbers are not supported.")


def _source_date(value, field: str) -> date:
    # Require the observed day-month-year source format before parsing a real calendar date.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", value):
        raise PrivatBankError(f"Privat24 returned an invalid {field}.")

    # Convert only validated calendar dates, without guessing a missing date or timezone.
    try:
        return datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError:
        raise PrivatBankError(f"Privat24 returned an invalid {field}.") from None


def _number_text(value) -> str:
    # Accept only decimal-compatible source types, never binary floats or booleans.
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Expected a finite decimal value.")
    if not isinstance(value, Decimal):
        return str(value)

    # Expand numeric JSON exponents within the response limit without discarding exact digits.
    if not value.is_finite() or abs(value.adjusted()) > MAX_RESPONSE_BYTES:
        raise ValueError("Expected a finite decimal value within the response limit.")
    return format(value, "f")


def _money(value) -> str:
    # Apply the shared precision check before formatting exact nonnegative amounts to cents.
    amount = parse_money(_number_text(value))
    if amount < 0:
        raise ValueError("Money must not be negative.")

    # Normalize signed zero as an ordinary zero while preserving large values without rounding.
    return str(operation_amount(Decimal(0) if amount == 0 else amount))


def _bank_yield(record: dict) -> dict:
    # Preserve the supported bank convention independently of the rate's availability.
    yield_type = record.get("yieldType")
    if yield_type not in ("SIM", "YTM"):
        return {"bank_yield": None, "bank_yield_type": None, "bank_yield_error": "Unsupported bank yield type."}

    # Retain every decimal digit of a finite rate, including a genuine zero or negative yield.
    try:
        text = _number_text(record.get("sellYield"))
        rate = Decimal(text)
        if not rate.is_finite():
            raise ValueError("The bank yield must be finite.")
        return {"bank_yield": text, "bank_yield_type": yield_type, "bank_yield_error": None}
    except (ValueError, InvalidOperation):
        return {"bank_yield": None, "bank_yield_type": yield_type, "bank_yield_error": "Bank yield is unavailable."}


def _calendar(events, maturity_date: date) -> list[dict]:
    # Require a complete source calendar rather than manufacturing missing redemption or coupon values.
    if not isinstance(events, list) or not events:
        raise ValueError("Missing or incomplete payment calendar.")
    result, coupon_dates, redemptions = [], set(), []
    kinds = {"Купон": "coupon", "Погашення": "redemption"}

    # Validate historical events too, retaining each event's own amount and its distinct payment kind.
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("type"), str) or event["type"] not in kinds:
            raise ValueError("Unsupported payment type.")
        kind = kinds[event["type"]]
        day = _source_date(event.get("paymentDate"), "payment date")
        amount = _money(event.get("value"))
        if day > maturity_date:
            raise ValueError("A payment occurs after maturity.")
        if kind == "redemption":
            if day != maturity_date or Decimal(amount) <= 0:
                raise ValueError("Redemption must have a positive amount and match maturity.")
            redemptions.append(day)
        elif day in coupon_dates:
            raise ValueError("The calendar contains duplicate coupon dates.")
        else:
            coupon_dates.add(day)
        result.append({"kind": kind, "payment_date": day.isoformat(), "amount": amount})

    # Keep all validated events so calculations can use either today or the quotation date as their cutoff.
    if len(redemptions) != 1:
        raise ValueError("The calendar must contain exactly one redemption.")
    return sorted(result, key=lambda event: (event["payment_date"], event["kind"]))


def parse_offers(records: list[dict]) -> list[dict]:
    """Normalize public quotes, rejecting invalid required fields while retaining prices with unusable calendars."""
    # Reject a malformed collection instead of presenting it as a successful empty catalogue.
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        raise PrivatBankError("Privat24 returned invalid quote data.")
    offers, seen = [], set()

    # Validate every quote's identity and dates, including entries without a customer purchase price.
    for record in records:
        isin = record.get("isin")
        if not isinstance(isin, str) or not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin.strip().upper()):
            raise PrivatBankError("Privat24 returned an invalid ISIN.")
        isin = isin.strip().upper()
        if isin in seen:
            raise PrivatBankError("Privat24 returned duplicate ISIN quotes.")
        seen.add(isin)
        currency = record.get("currency")
        if currency not in ("UAH", "USD", "EUR"):
            raise PrivatBankError("Privat24 returned an unsupported currency.")
        quote_date = _source_date(record.get("quotationDate"), "quotation date")
        maturity_date = _source_date(record.get("maturity"), "maturity date")
        if maturity_date < quote_date:
            raise PrivatBankError("Privat24 maturity precedes the quotation date.")

        # Use only the bank's sale price; missing and zero prices are not customer purchase offers.
        if record.get("sellPrice") is None:
            continue
        try:
            price = _money(record["sellPrice"])
        except ValueError:
            raise PrivatBankError("Privat24 returned an invalid purchase price.") from None
        if price == "0.00":
            continue

        # Keep valid prices and rates when the complete source calendar cannot be used safely.
        calendar_error = None
        try:
            calendar = _calendar(record.get("coupons"), maturity_date)
        except ValueError as error:
            calendar, calendar_error = [], str(error)
        offers.append({
            "provider_key": PROVIDER_KEY, "bank_name": BANK_NAME, "isin": isin, "currency": currency,
            "quote_date": quote_date.isoformat(), "maturity_date": maturity_date.isoformat(),
            "purchase_price": price, **_bank_yield(record), "calendar": calendar, "calendar_error": calendar_error,
            "calendar_complete": calendar_error is None,
        })
    return offers


class PrivatBankClient:
    """Read public bond offers without bank credentials or a persistent session."""

    def __init__(self, *, timeout: float = 10):
        """Configure the timeout per request in seconds, up to ten seconds."""
        if isinstance(timeout, bool) or not 0 < timeout <= 10:
            raise ValueError("Privat24 timeout must be positive and at most ten seconds.")
        self._timeout = timeout


    def _request(self, opener, url: str, body: bytes):
        # Send only a public form request and read at most one byte beyond the response limit.
        request = Request(url, data=body, headers={"Accept": "application/json"}, method="POST")
        try:
            with opener.open(request, timeout=self._timeout) as response:
                if response.status != 200:
                    raise PrivatBankError("Privat24 returned an unsuccessful HTTP response.")
                payload = response.read(MAX_RESPONSE_BYTES + 1)
        except (URLError, OSError, HTTPException):
            raise PrivatBankError("Could not load public Privat24 offers. Retry later.") from None
        if len(payload) > MAX_RESPONSE_BYTES:
            raise PrivatBankError("The Privat24 response is too large.")

        # Decode decimal literals exactly and never expose the response or session in errors.
        try:
            envelope = json.loads(payload, parse_float=Decimal, parse_constant=_reject_constant)
        except (ValueError, InvalidOperation, RecursionError):
            raise PrivatBankError("Privat24 returned invalid JSON.") from None
        if not isinstance(envelope, dict) or envelope.get("status") != "success":
            raise PrivatBankError("Privat24 returned an unsuccessful response.")
        return envelope.get("data")


    def fetch_offers(self) -> list[dict]:
        """Load all public quote currencies in a fresh anonymous session and return normalized offers.

        Money and rates are decimal strings; unusable calendars carry a reason without hiding the price.
        Raise PrivatBankError for transport errors or invalid required quote fields.
        """
        # Initialize an isolated cookie jar without any saved account or browser credentials.
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        opener = build_opener(HTTPCookieProcessor(CookieJar()), _NoRedirects(), HTTPSHandler(context=context))
        session = self._request(opener, INIT_URL, b"")
        if not isinstance(session, dict) or session.get("session_type") != "public":
            raise PrivatBankError("Privat24 did not create a public session.")
        xref = session.get("xref")
        if not isinstance(xref, str) or not xref.strip():
            raise PrivatBankError("Privat24 returned an incomplete public session.")
        endpoint = _bonds_url(session.get("base_url"))

        # Request quotations through the returned public base, never a trading or login action.
        try:
            body = urlencode({"action": "bargaining", "xref": xref}).encode("ascii")
        except UnicodeError:
            raise PrivatBankError("Privat24 returned an incomplete public session.") from None
        records = self._request(opener, endpoint, body)
        return parse_offers(records)
