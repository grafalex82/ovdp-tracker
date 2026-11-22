"""Check exact public quote normalization independently of network and portfolio storage."""

from copy import deepcopy
from decimal import Decimal, localcontext
import json
from pathlib import Path

import pytest

from ovdp_tracker.privatbank import PrivatBankError, parse_offers

QUOTES_PATH = Path(__file__).parent / "fixtures" / "privatbank_bargaining.json"


@pytest.fixture
def quotes():
    return json.loads(QUOTES_PATH.read_text(encoding="utf-8"), parse_float=Decimal)["data"]


def test_public_examples_preserve_prices_rates_currencies_and_separate_same_day_events(quotes):
    # Parse the sanitized public examples without modifying or retaining the raw response.
    original = deepcopy(quotes)
    offers = parse_offers(quotes)
    assert quotes == original
    assert len(offers) == 4
    assert {offer["currency"] for offer in offers} == {"UAH", "USD", "EUR"}
    assert {offer["provider_key"] for offer in offers} == {"privatbank"}
    assert {offer["bank_name"] for offer in offers} == {"ПриватБанк"}

    # Match the customer purchase side and preserve annual bank yields independently of the calendar.
    first, second, usd, eur = offers
    assert first["isin"] == "UA4000238976" and first["quote_date"] == "2026-11-16"
    assert first["maturity_date"] == "2027-03-24" and first["purchase_price"] == "1031.38"
    assert first["bank_yield"] == "13.0" and first["bank_yield_type"] == "SIM"
    assert first["calendar_error"] is first["bank_yield_error"] is None
    assert first["calendar"] == [
        {"kind": "coupon", "payment_date": "2027-03-24", "amount": "78.40"},
        {"kind": "redemption", "payment_date": "2027-03-24", "amount": "1000.00"},
    ]
    assert second["bank_yield"] == "15.15" and second["bank_yield_type"] == "YTM"
    assert second["purchase_price"] == "1081.69"
    assert second["calendar"] == [
        {"kind": "coupon", "payment_date": "2026-12-23", "amount": "85.50"},
        {"kind": "coupon", "payment_date": "2027-06-23", "amount": "85.50"},
        {"kind": "redemption", "payment_date": "2027-06-23", "amount": "1000.00"},
    ]
    assert usd["purchase_price"] == "1008.05" and eur["purchase_price"] == "1006.30"
    assert usd["calendar"][0]["payment_date"] == "2027-04-01"
    assert json.loads(json.dumps(offers)) == offers


def test_examples_contain_only_allowlisted_market_fields():
    # Restrict the stored examples to quote data without raw session or task identifiers.
    envelope = json.loads(QUOTES_PATH.read_text(encoding="utf-8"))
    allowed = {
        "isin", "maturity", "quotationDate", "currency", "sellPrice", "sellYield", "yieldType",
        "buyPrice", "buyYield", "coupons", "commissions",
    }
    assert set(envelope) == {"status", "data"}
    for quote in envelope["data"]:
        assert set(quote) <= allowed
        assert all(set(event) == {"type", "value", "paymentDate"} for event in quote["coupons"])
        assert all(set(fee) == {"type", "value", "ccy"} for fee in quote["commissions"])


@pytest.mark.parametrize("price", [None, 0, Decimal("0.00"), "0", "-0.00", "missing"])
def test_missing_or_zero_sale_price_is_not_replaced_by_repurchase_price(quotes, price):
    # Keep a positive repurchase quote while removing the customer purchase opportunity.
    quote = quotes[0]
    if price == "missing":
        del quote["sellPrice"]
    else:
        quote["sellPrice"] = price
    assert quote["buyPrice"] > 0

    # A correct response with no sale prices is a successful empty catalogue.
    assert parse_offers([quote]) == []
    assert parse_offers([]) == []


@pytest.mark.parametrize("price", [
    -1, Decimal("-0.01"), Decimal("1031.385"), "1031.380", "0.000", "not-money", "", True,
    float("inf"), 1031.38, Decimal("NaN"), Decimal("Infinity"), "Infinity", {}, [],
])
def test_invalid_purchase_money_rejects_the_complete_response(quotes, price):
    quotes[1]["sellPrice"] = price
    with pytest.raises(PrivatBankError, match="purchase price"):
        parse_offers(quotes)


def test_large_and_exponent_money_is_exact_even_with_small_decimal_context(quotes):
    # Keep a large price exact and expand the exponent form used for redemption by the public source.
    quote = quotes[0]
    quote["sellPrice"] = Decimal("999999999999999999999999.99")
    quote["coupons"][-1]["value"] = Decimal("1.0E+3")

    # Use the same cent-preserving helpers as portfolio money without ambient-context rounding.
    with localcontext() as context:
        context.prec = 6
        offer, = parse_offers([quote])
    assert offer["purchase_price"] == "999999999999999999999999.99"
    assert offer["calendar"][-1]["amount"] == "1000.00"


@pytest.mark.parametrize(("field", "value"), [
    ("isin", None), ("isin", "UA4000"), ("isin", 123), ("currency", "JPY"), ("currency", None),
    ("quotationDate", "31.02.2026"), ("quotationDate", "2026-11-16"), ("quotationDate", "1.11.2026"),
    ("maturity", "24.13.2027"), ("maturity", None), ("maturity", "15.11.2026"),
])
def test_invalid_required_metadata_rejects_all_quotes(quotes, field, value):
    quotes[1][field] = value
    with pytest.raises(PrivatBankError):
        parse_offers(quotes)


@pytest.mark.parametrize("sale_price", [None, Decimal("1031.38")])
def test_duplicate_normalized_isin_is_rejected_even_without_sale_price(quotes, sale_price):
    duplicate = {**quotes[0], "isin": " ua4000238976 ", "sellPrice": sale_price}
    with pytest.raises(PrivatBankError, match="duplicate ISIN"):
        parse_offers([*quotes, duplicate])


def test_metadata_is_validated_even_without_a_sale_price(quotes):
    quotes[-1]["maturity"] = "invalid"
    with pytest.raises(PrivatBankError, match="maturity date"):
        parse_offers(quotes)


@pytest.mark.parametrize("value", [None, {}, "quotes", [1], [None]])
def test_invalid_collection_is_not_a_successful_empty_result(value):
    with pytest.raises(PrivatBankError, match="quote data"):
        parse_offers(value)


@pytest.mark.parametrize("problem", [
    "missing", "empty", "not-list", "invalid-event", "unknown-type", "invalid-type", "missing-amount",
    "negative", "too-precise", "boolean", "binary-float", "nonfinite", "invalid-date", "missing-redemption",
    "two-redemptions", "wrong-redemption-date", "zero-redemption", "duplicate-coupon", "late-coupon",
])
def test_unusable_calendar_preserves_price_metadata_and_bank_yield(quotes, problem):
    # Damage just the calendar while retaining a valid market quote and rate.
    quote = quotes[0]
    events = quote["coupons"]
    if problem == "missing":
        del quote["coupons"]
    elif problem == "empty":
        quote["coupons"] = []
    elif problem == "not-list":
        quote["coupons"] = {}
    elif problem == "invalid-event":
        events.append(None)
    elif problem in ("unknown-type", "invalid-type"):
        events[0]["type"] = "Other payment" if problem == "unknown-type" else []
    elif problem == "missing-amount":
        del events[0]["value"]
    elif problem in ("negative", "too-precise", "boolean", "binary-float", "nonfinite"):
        events[0]["value"] = {
            "negative": -1, "too-precise": Decimal("78.401"), "boolean": True,
            "binary-float": 78.4, "nonfinite": Decimal("NaN"),
        }[problem]
    elif problem == "invalid-date":
        events[0]["paymentDate"] = "31.02.2027"
    elif problem == "missing-redemption":
        events.pop()
    elif problem == "two-redemptions":
        events.append(deepcopy(events[-1]))
    elif problem == "wrong-redemption-date":
        events[-1]["paymentDate"] = "23.03.2027"
    elif problem == "zero-redemption":
        events[-1]["value"] = 0
    elif problem == "duplicate-coupon":
        events.append(deepcopy(events[0]))
    else:
        events[0]["paymentDate"] = "25.03.2027"

    # Return no partial cash flow that could produce a misleading yield from the surviving events.
    offer, = parse_offers([quote])
    assert offer["purchase_price"] == "1031.38" and offer["currency"] == "UAH"
    assert offer["isin"] == "UA4000238976" and offer["maturity_date"] == "2027-03-24"
    assert offer["bank_yield"] == "13.0" and offer["bank_yield_type"] == "SIM"
    assert offer["calendar"] == [] and offer["calendar_error"]


def test_different_zero_and_historical_coupons_are_preserved_for_date_specific_calculations(quotes):
    # Include an unsorted historical coupon, a same-day zero coupon and distinct future amounts.
    quote = quotes[1]
    quote["coupons"][0]["value"] = Decimal("80.12")
    quote["coupons"].extend([
        {"type": "Купон", "value": Decimal("99.99"), "paymentDate": "15.11.2026"},
        {"type": "Купон", "value": 0, "paymentDate": "16.11.2026"},
    ])

    # Never derive a coupon from either bank yield or a fixed nominal amount.
    offer, = parse_offers([quote])
    assert offer["calendar_error"] is None and offer["calendar_complete"] is True
    assert offer["calendar"] == [
        {"kind": "coupon", "payment_date": "2026-11-15", "amount": "99.99"},
        {"kind": "coupon", "payment_date": "2026-11-16", "amount": "0.00"},
        {"kind": "coupon", "payment_date": "2026-12-23", "amount": "80.12"},
        {"kind": "coupon", "payment_date": "2027-06-23", "amount": "85.50"},
        {"kind": "redemption", "payment_date": "2027-06-23", "amount": "1000.00"},
    ]


def test_historical_calendar_errors_also_make_the_calendar_unavailable(quotes):
    quote = quotes[0]
    quote["coupons"].append({"type": "Купон", "paymentDate": "15.11.2026"})
    offer, = parse_offers([quote])
    assert offer["calendar_error"] and offer["calendar"] == []
    assert offer["purchase_price"] == "1031.38"


def test_redemption_without_coupons_and_zero_term_are_valid(quotes):
    quote = quotes[0]
    quote["quotationDate"] = quote["maturity"]
    quote["coupons"] = [quote["coupons"][-1]]
    offer, = parse_offers([quote])
    assert offer["quote_date"] == offer["maturity_date"] == "2027-03-24"
    assert offer["calendar_error"] is None
    assert offer["calendar"] == [{"kind": "redemption", "payment_date": "2027-03-24", "amount": "1000.00"}]


@pytest.mark.parametrize("yield_type", ["SIM", "YTM"])
@pytest.mark.parametrize("rate", [0, Decimal("-0.12"), Decimal("13.12345678901234567890123456789")])
def test_known_bank_yields_preserve_all_source_digits(quotes, yield_type, rate):
    quote = {**quotes[0], "yieldType": yield_type, "sellYield": rate}
    offer, = parse_offers([quote])
    assert offer["bank_yield"] == str(rate) and offer["bank_yield_type"] == yield_type
    assert offer["bank_yield_error"] is None


@pytest.mark.parametrize("rate", [None, True, [], "unknown", Decimal("Infinity"), Decimal("NaN"), 13.01])
def test_unavailable_yield_is_not_replaced_by_repurchase_yield(quotes, rate):
    offer, = parse_offers([{**quotes[0], "sellYield": rate}])
    assert offer["bank_yield"] is None and offer["bank_yield_error"]
    assert offer["bank_yield_type"] == "SIM" and offer["calendar_error"] is None
    assert offer["purchase_price"] == "1031.38"


@pytest.mark.parametrize("yield_type", [None, "OTHER", [], 12])
def test_unsupported_yield_type_has_a_reason_without_affecting_the_calendar(quotes, yield_type):
    offer, = parse_offers([{**quotes[0], "yieldType": yield_type}])
    assert offer["bank_yield"] is offer["bank_yield_type"] is None
    assert offer["bank_yield_error"] and offer["calendar_error"] is None
