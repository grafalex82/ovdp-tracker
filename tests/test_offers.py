"""Check quotation-date offer calculations with exact money and no portfolio operations."""

from copy import deepcopy
from datetime import date
from decimal import Decimal, localcontext
import json
from pathlib import Path

import pytest

from ovdp_tracker.offers import prepare_offer_rows, prepare_saved_offer_rows
from ovdp_tracker.privatbank import parse_offers


@pytest.fixture
def offer_snapshot():
    # Use the sanitized public examples as the source of independently stored offers.
    path = Path(__file__).parent / "fixtures" / "privatbank_bargaining.json"
    records = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)["data"]
    offers = parse_offers(records)

    # Keep the nominal and bank rates distinct from the calculated fractional return.
    for offer, rate in zip(offers, ("15.68", "17.10", "3.13", "3.24")):
        offer.update({"nominal_rate": rate, "nominal_rate_error": None})
    return {
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T15:30:00Z",
        "nbu_warning": None, "offers": offers,
    }


def test_saved_offers_calculate_independently_for_each_bank(database, offer_snapshot):
    # Save an automatic quotation and two manual quotations of the same ISIN with different terms.
    automatic = deepcopy(offer_snapshot["offers"][0])
    database.replace_bank_offer_snapshot({**offer_snapshot, "offers": [automatic]})
    manual = database.add_manual_bank_offer({
        **automatic, "bank_name": "Банк А", "purchase_price": "1031.38", "calendar_complete": True,
    })
    alternate_calendar = deepcopy(automatic["calendar"])
    alternate_calendar[0]["amount"] = "60.00"
    second = database.add_manual_bank_offer({
        **automatic, "bank_name": "Банк Б", "purchase_price": "1000.00", "quote_date": "2026-11-17",
        "calendar": alternate_calendar, "calendar_complete": True,
    })
    before = database.list_bank_offers()

    # Calculate each source with its own price, date and source calendar, without mutating storage.
    rows = prepare_saved_offer_rows(database, "UAH", today=date(2026, 11, 16))
    assert len(rows) == 3 and {row["isin"] for row in rows} == {automatic["isin"]}
    rows_by_bank = {row["bank_name"]: row for row in rows}
    assert rows_by_bank["ПриватБанк"]["calendar_source"] == "ПриватБанк"
    assert rows_by_bank["Банк А"]["calendar_source"] == rows_by_bank["Банк Б"]["calendar_source"] == "НБУ"
    assert rows_by_bank["Банк А"]["id"] == manual["id"] and rows_by_bank["Банк Б"]["id"] == second["id"]
    assert rows_by_bank["Банк А"]["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)
    assert f'{rows_by_bank["Банк А"]["xirr"]["rate"] * 100:.2f}' == "13.56"
    assert rows_by_bank["Банк А"]["total_income"] == Decimal("47.02")
    assert rows_by_bank["Банк Б"]["flows"][0] == {"date": "2026-11-17", "amount": Decimal("-1000.00")}
    assert rows_by_bank["Банк Б"]["next_coupon"]["amount"] == "60.00"
    assert rows_by_bank["Банк Б"]["xirr"]["rate"] != rows_by_bank["Банк А"]["xirr"]["rate"]
    assert database.list_bank_offers() == before
    assert prepare_saved_offer_rows(database, "USD", today=date(2026, 11, 16)) == []


def test_saved_manual_offer_calculates_without_bank_snapshot(database, offer_snapshot):
    # A manual quotation remains independently calculable without any automatic snapshot.
    offer = database.add_manual_bank_offer({**offer_snapshot["offers"][0], "bank_name": "Банк А"})
    rows = prepare_saved_offer_rows(database, today=date(2026, 11, 16))
    assert len(rows) == 1 and rows[0]["id"] == offer["id"]
    assert rows[0]["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)


@pytest.mark.parametrize(("index", "days", "coupon", "rate", "display"), [
    (0, 128, "78.40", 0.13555872, "13.56"), (1, 219, "85.50", 0.15150168, "15.15"),
])
def test_public_quotes_match_reference_xirr(offer_snapshot, index, days, coupon, rate, display):
    # Calculate directly from the saved quote without changing money, dates or independent rates.
    original = deepcopy(offer_snapshot)
    row = prepare_offer_rows(offer_snapshot)[index]
    assert offer_snapshot == original
    assert row["days_to_maturity"] == days
    assert row["next_coupon"]["amount"] == coupon
    assert row["flows"][0] == {
        "date": "2026-11-16", "amount": Decimal(offer_snapshot["offers"][index]["purchase_price"]).copy_negate(),
    }

    # Retain an unrounded fractional rate while allowing two-decimal percent presentation.
    assert row["xirr"]["reason"] is None
    assert row["xirr"]["rate"] == pytest.approx(rate, abs=0.000001)
    assert f'{row["xirr"]["rate"] * 100:.2f}' == display
    assert row["bank_yield"] == offer_snapshot["offers"][index]["bank_yield"]
    assert row["nominal_rate"] == offer_snapshot["offers"][index]["nominal_rate"]


def test_past_coupon_is_excluded_and_same_day_redemption_is_not_a_coupon(offer_snapshot):
    # Mix a historical coupon and reversed same-day events into the persisted calendar.
    offer = offer_snapshot["offers"][0]
    offer["calendar"].reverse()
    offer["calendar"].append({"kind": "coupon", "payment_date": "2026-11-15", "amount": "999.99"})

    # Use the maturity coupon's own amount and leave same-day summation to the shared solver.
    row = prepare_offer_rows(offer_snapshot)[0]
    assert row["next_coupon"] == {"kind": "coupon", "payment_date": "2027-03-24", "amount": "78.40"}
    assert row["flows"] == [
        {"date": "2026-11-16", "amount": Decimal("-1031.38")},
        {"date": "2027-03-24", "amount": Decimal("78.40")},
        {"date": "2027-03-24", "amount": Decimal("1000.00")},
    ]
    assert row["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)


@pytest.mark.parametrize("coupon", ["0.00", "80.00"])
def test_unequal_and_zero_coupons_keep_their_own_dates_and_amounts(offer_snapshot, coupon):
    # Replace the intermediate coupon while leaving the final coupon unchanged.
    offer = offer_snapshot["offers"][1]
    offer["calendar"][0]["amount"] = coupon
    row = prepare_offer_rows(offer_snapshot)[1]

    # The nearest coupon may be zero, and both original event amounts enter the calculation.
    assert row["next_coupon"]["amount"] == coupon
    assert row["flows"] == [
        {"date": "2026-11-16", "amount": Decimal("-1081.69")},
        {"date": "2026-12-23", "amount": Decimal(coupon)},
        {"date": "2027-06-23", "amount": Decimal("85.50")},
        {"date": "2027-06-23", "amount": Decimal("1000.00")},
    ]

    # Independently discount the two payment dates to verify the calculated rate against the actual cash flows.
    assert row["xirr"]["reason"] is None
    rate = row["xirr"]["rate"]
    residual = -1081.69 + float(coupon) / (1 + rate) ** (37 / 365) + 1085.50 / (1 + rate) ** (219 / 365)
    assert abs(residual) < 0.00000001


def test_quotation_day_coupon_is_included_in_xirr(offer_snapshot):
    # Put the intermediate coupon on the quotation day so it offsets part of the purchase price.
    offer = offer_snapshot["offers"][1]
    offer["calendar"][0]["payment_date"] = offer["quote_date"]

    # The remaining maturity return uses the exact net initial payment of 996.19 UAH.
    row = prepare_offer_rows(offer_snapshot)[1]
    assert row["next_coupon"]["payment_date"] == "2026-11-16"
    assert row["xirr"]["rate"] == pytest.approx((1085.50 / 996.19) ** (365 / 219) - 1, abs=0.000001)


def test_valid_calendar_without_coupons_is_distinct_from_unavailable_calendar(offer_snapshot):
    # A zero-coupon bond still has its bank-provided redemption and a calculable return.
    offer = offer_snapshot["offers"][0]
    offer["calendar"] = [event for event in offer["calendar"] if event["kind"] == "redemption"]
    row = prepare_offer_rows(offer_snapshot)[0]

    # No future coupon is a known absence, while the negative yield remains a valid result.
    assert row["next_coupon"] is None and row["calendar_error"] is None
    assert row["xirr"]["reason"] is None
    assert row["xirr"]["rate"] == pytest.approx((1000 / 1031.38) ** (365 / 128) - 1, abs=0.000001)


@pytest.mark.parametrize("calendar", [[], None, "partial"])
def test_unavailable_calendar_keeps_price_and_rates_without_calculating_partial_flows(offer_snapshot, calendar):
    # Treat an absent calendar and a rejected partial calendar as unavailable, never as zero income.
    offer = offer_snapshot["offers"][0]
    if calendar == "partial":
        offer["calendar"] = offer["calendar"][:1]
        offer["calendar_error"] = "The calendar must contain exactly one redemption."
    else:
        offer["calendar"] = calendar

    # Preserve all useful source fields while withholding both the coupon and calculated yield.
    row = prepare_offer_rows(offer_snapshot)[0]
    assert row["purchase_price"] == "1031.38" and row["nominal_rate"] == "15.68" and row["bank_yield"] == "13.0"
    assert row["days_to_maturity"] == 128
    assert row["next_coupon"] is None and row["calendar_error"]
    assert row["total_income"] is None and row["total_income_error"] == row["calendar_error"]
    assert row["flows"] == []
    assert row["xirr"] == {"rate": None, "reason": "invalid_calendar"}


def test_zero_term_preserves_the_quote_and_explains_unavailable_xirr(offer_snapshot):
    # A same-day quotation and maturity is valid data with no annualizable duration.
    offer = offer_snapshot["offers"][0]
    offer["quote_date"] = offer["maturity_date"]
    row = prepare_offer_rows(offer_snapshot)[0]

    # Preserve the current-day coupon and price while returning the shared solver's reason.
    assert row["days_to_maturity"] == 0
    assert row["purchase_price"] == "1031.38" and row["next_coupon"]["amount"] == "78.40"
    assert row["xirr"] == {"rate": None, "reason": "zero_duration"}


def test_same_day_coupon_cannot_create_a_return_without_an_outgoing_net_flow(offer_snapshot):
    # A large quotation-day coupon can offset the entire initial payment after same-day netting.
    offer = offer_snapshot["offers"][1]
    offer["calendar"][0].update({"payment_date": offer["quote_date"], "amount": "1081.69"})
    row = prepare_offer_rows(offer_snapshot)[1]

    # Preserve the known coupon and price while explaining the absence of both cash-flow signs.
    assert row["next_coupon"]["amount"] == row["purchase_price"] == "1081.69"
    assert row["xirr"] == {"rate": None, "reason": "missing_sign"}


def test_numerical_failure_keeps_the_price_coupon_and_reference_rates(offer_snapshot, monkeypatch):
    # Simulate a numerical refinement failure in the shared solver rather than substituting a fake yield.
    monkeypatch.setattr("ovdp_tracker.analytics._bisect", lambda *args: 0.0)
    row = prepare_offer_rows(offer_snapshot)[0]

    # Every independent source field stays available alongside the structured calculation failure.
    assert row["xirr"] == {"rate": None, "reason": "numerical_failure"}
    assert row["purchase_price"] == "1031.38" and row["next_coupon"]["amount"] == "78.40"
    assert row["nominal_rate"] == "15.68" and row["bank_yield"] == "13.0"


def test_xirr_does_not_depend_on_today_or_either_source_rate(offer_snapshot):
    # Change both external rates and today's income cutoff without changing the quotation-date flows.
    expected = prepare_offer_rows(offer_snapshot, today=date(2026, 11, 14))
    for offer in offer_snapshot["offers"]:
        offer.update({"nominal_rate": None, "bank_yield": "999", "bank_yield_type": "YTM"})
    rows = prepare_offer_rows(offer_snapshot, today=date(2027, 1, 1))
    assert [row["xirr"] for row in rows] == [row["xirr"] for row in expected]
    assert [row["days_to_maturity"] for row in rows] == [128, 219]
    assert expected[1]["total_income"] == Decimal("89.31")
    assert rows[1]["total_income"] == Decimal("3.81")


def test_rows_use_their_own_quote_dates_and_sort_by_maturity_then_isin(offer_snapshot):
    # Store a later-dated quote and two equal-maturity rows in an arbitrary order.
    offer_snapshot["offers"][1]["quote_date"] = "2026-11-17"
    neighbor = {**offer_snapshot["offers"][0], "isin": "UA4000000001"}
    offer_snapshot["offers"] = [offer_snapshot["offers"][1], offer_snapshot["offers"][0], neighbor]

    # Order equal maturities by ISIN and calculate the later quote's shorter term independently.
    rows = prepare_offer_rows(offer_snapshot)
    assert [row["isin"] for row in rows] == ["UA4000000001", "UA4000238976", "UA4000237424"]
    assert [row["days_to_maturity"] for row in rows] == [128, 128, 218]


@pytest.mark.parametrize(("currency", "count"), [("UAH", 2), ("USD", 1), ("EUR", 1), ("unknown", 2)])
def test_rows_select_one_currency_with_uah_fallback(offer_snapshot, currency, count):
    rows = prepare_offer_rows(offer_snapshot, currency)
    assert len(rows) == count
    assert {row["currency"] for row in rows} == {currency if currency in ("UAH", "USD", "EUR") else "UAH"}


def test_absent_and_empty_snapshots_have_no_rows():
    assert prepare_offer_rows(None) == []
    assert prepare_offer_rows({"offers": []}) == []
    assert prepare_offer_rows({"offers": []}, "USD") == []


def test_large_money_remains_exact_under_low_decimal_precision(offer_snapshot):
    # Use amounts beyond the ambient precision without allowing negation to round the price.
    offer = offer_snapshot["offers"][0]
    offer["purchase_price"] = "999999999999999999999999.99"
    offer["calendar"][1]["amount"] = "999999999999999999999999.99"

    # Every amount passed to XIRR remains the original exact Decimal, with cents intact.
    with localcontext() as context:
        context.prec = 6
        row = prepare_offer_rows(offer_snapshot, today=date(2026, 11, 14))[0]
    assert row["flows"][0]["amount"] == Decimal("-999999999999999999999999.99")
    assert row["flows"][2]["amount"] == Decimal("999999999999999999999999.99")
    assert row["xirr"]["reason"] is None
    assert row["total_income"] == Decimal("78.40")


@pytest.mark.parametrize("today, expected", [
    (date(2026, 11, 14), "54.77"), (date(2026, 11, 15), "52.27"), (date(2026, 11, 16), "47.02"),
    (date(2027, 3, 24), "47.02"), (date(2027, 3, 25), "-31.38"),
])
def test_total_income_includes_today_and_future_coupons_independently_of_quote_date(offer_snapshot, today, expected):
    # Keep coupons before, on and after today's cutoff, including events before the future quotation date.
    offer = offer_snapshot["offers"][0]
    offer["calendar"].extend([
        {"kind": "coupon", "payment_date": "2026-11-13", "amount": "99.99"},
        {"kind": "coupon", "payment_date": "2026-11-14", "amount": "2.50"},
        {"kind": "coupon", "payment_date": "2026-11-15", "amount": "5.25"},
    ])
    original = deepcopy(offer_snapshot)

    # Apply the requested nominal-plus-coupons-minus-price formula while leaving the source and XIRR unchanged.
    row = prepare_offer_rows(offer_snapshot, today=today)[0]
    assert row["total_income"] == Decimal(expected) and row["total_income_error"] is None
    assert row["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)
    assert offer_snapshot == original


@pytest.mark.parametrize("coupon, nominal, price, expected", [
    ("0.00", "500.00", "499.99", "0.01"), ("2.51", "500.00", "501.50", "1.01"),
    ("0.00", "1000.00", "1000.00", "0.00"), (None, "500.00", "510.25", "-10.25"),
])
def test_total_income_uses_actual_principal_and_exact_signed_money(offer_snapshot, coupon, nominal, price, expected):
    # Use a principal other than a fixed thousand and permit known zero coupons or a coupon-free bond.
    offer = offer_snapshot["offers"][0]
    offer["purchase_price"] = price
    offer["calendar"] = [{"kind": "redemption", "payment_date": "2027-03-24", "amount": nominal}]
    if coupon is not None:
        offer["calendar"].append({"kind": "coupon", "payment_date": "2026-11-14", "amount": coupon})

    # Preserve cents and distinguish a real zero or loss from an unavailable result.
    row = prepare_offer_rows(offer_snapshot, today=date(2026, 11, 14))[0]
    assert row["total_income"] == Decimal(expected) and row["total_income_error"] is None


def test_legacy_snapshot_requires_refresh_only_when_today_precedes_its_calendar_cutoff(offer_snapshot):
    # Represent a snapshot written before complete source calendars were retained.
    offer_snapshot["offers"][0].pop("calendar_complete")
    early = prepare_offer_rows(offer_snapshot, today=date(2026, 11, 14))[0]
    on_quote = prepare_offer_rows(offer_snapshot, today=date(2026, 11, 16))[0]

    # Keep the old quote usable and avoid claiming complete income for potentially discarded coupons.
    assert early["total_income"] is None and "Refresh bank offers" in early["total_income_error"]
    assert early["xirr"] == on_quote["xirr"]
    assert on_quote["total_income"] == Decimal("47.02") and on_quote["total_income_error"] is None
