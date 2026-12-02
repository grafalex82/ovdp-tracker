"""Verify manual quotation validation and NBU-backed saving without network access."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from ovdp_tracker.db import DataIntegrityError
from ovdp_tracker.nbu import NbuClient, NbuError, NbuNotFound, parse_bond_data
from ovdp_tracker.offers import (ManualOfferValidationError, create_manual_offer, delete_manual_offer,
                                 update_manual_offer)


@pytest.fixture
def nbu_data():
    return parse_bond_data({
        "cpcode": "UA4000238976", "cptype": "DCP", "nominal": 1000, "val_code": "UAH",
        "razm_date": "2024-01-01", "pgs_date": "2027-03-24", "auk_proc": "15.680",
        "pay_period": 182, "cpdescr": "ОВДП", "payments": [
            {"pay_type": "1", "pay_date": "2026-11-14", "pay_val": "0.00"},
            {"pay_type": "1", "pay_date": "2027-03-24", "pay_val": "78.40"},
            {"pay_type": "2", "pay_date": "2027-03-24", "pay_val": "1000.00"},
        ],
    })


@pytest.fixture
def nbu_client(nbu_data):
    client = Mock(spec=NbuClient)
    client.lookup.return_value = nbu_data
    return client


@pytest.fixture
def offer_values():
    return {"isin": " ua4000238976 ", "bank_name": "  Банк А ", "purchase_price": "1031,38",
            "quote_date": "2026-11-16"}


def test_create_manual_offer_saves_exact_nbu_calendar_without_touching_portfolio(
    database, lot, nbu_client, nbu_data, offer_values,
):
    # Capture the existing portfolio and all user and source input before the request.
    issue = database.get_issue(lot["issue_id"])
    portfolio = (
        database.list_banks(), database.list_issues(), database.list_lots(), database.list_scheduled_payments()
    )
    values_before, nbu_before = deepcopy(offer_values), deepcopy(nbu_data)

    # Save only the validated input and the freshly loaded source data.
    saved = create_manual_offer(database, nbu_client, offer_values)
    nbu_client.lookup.assert_called_once_with("UA4000238976")
    assert saved["isin"] == "UA4000238976" and saved["bank_name"] == "Банк А"
    assert saved["purchase_price"] == "1031.38" and saved["quote_date"] == "2026-11-16"
    assert saved["currency"] == "UAH" and saved["nominal"] == "1000"
    assert saved["maturity_date"] == "2027-03-24" and saved["nominal_rate"] == "15.680"
    assert saved["calendar"] == [
        {"kind": "coupon", "payment_date": "2026-11-14", "amount": "0.00"},
        {"kind": "coupon", "payment_date": "2027-03-24", "amount": "78.40"},
        {"kind": "redemption", "payment_date": "2027-03-24", "amount": "1000.00"},
    ]
    assert saved["calendar_complete"] and saved["calendar_error"] is None

    # Leave the source, user values and portfolio records untouched.
    assert offer_values == values_before and nbu_data == nbu_before
    assert database.list_bank_offers() == [saved] and database.get_issue(lot["issue_id"]) == issue
    assert (database.list_banks(), database.list_issues(), database.list_lots(),
            database.list_scheduled_payments()) == portfolio


@pytest.mark.parametrize("field, value", [
    ("isin", "bad"), ("isin", None), ("bank_name", " \t"), ("bank_name", None),
    ("purchase_price", "0"), ("purchase_price", "-1"), ("purchase_price", "10.001"),
    ("purchase_price", "NaN"), ("purchase_price", 10.0), ("quote_date", "2026-02-30"),
    ("quote_date", "2026-1-01"), ("quote_date", None),
])
def test_invalid_manual_input_is_rejected_before_nbu_or_storage(database, nbu_client, offer_values, field, value):
    # Report the invalid field without attempting to fetch data or persist a partial quotation.
    with pytest.raises(ManualOfferValidationError) as failure:
        create_manual_offer(database, nbu_client, {**offer_values, field: value})
    assert field in failure.value.errors
    nbu_client.lookup.assert_not_called()
    assert database.list_bank_offers() == []


@pytest.mark.parametrize("error", [NbuNotFound("ISIN not found."), NbuError("NBU is unavailable.")])
def test_nbu_failures_preserve_form_input_and_saved_data(database, nbu_client, offer_values, error):
    # Keep the exact request available to a caller that needs to display and retry it.
    original = deepcopy(offer_values)
    nbu_client.lookup.side_effect = error
    with pytest.raises(ManualOfferValidationError) as failure:
        create_manual_offer(database, nbu_client, offer_values)
    assert failure.value.errors["isin"] == str(error)
    assert offer_values == original and database.list_bank_offers() == []


@pytest.mark.parametrize("problem", ["missing_redemption", "unknown_event", "bad_coupon", "different_isin"])
def test_unsupported_nbu_data_does_not_create_quotation(database, nbu_client, nbu_data, offer_values, problem):
    # Simulate incomplete or inconsistent source data without modifying a saved portfolio issue.
    if problem == "missing_redemption":
        nbu_data["payments"].pop()
    elif problem == "unknown_event":
        nbu_data["payments"][0]["kind"] = "unknown"
    elif problem == "bad_coupon":
        nbu_data["payments"][0]["amount"] = "78.123"
    else:
        nbu_data["issue"]["isin"] = "UA4000000001"

    # Show a source validation error and leave the catalogue empty.
    with pytest.raises(ManualOfferValidationError) as failure:
        create_manual_offer(database, nbu_client, offer_values)
    assert "nbu" in failure.value.errors or "isin" in failure.value.errors
    assert database.list_bank_offers() == []


def test_duplicate_manual_offer_preserves_existing_record(database, nbu_client, offer_values):
    # Storage uniqueness remains authoritative even when a fresh lookup succeeds.
    saved = create_manual_offer(database, nbu_client, offer_values)
    with pytest.raises(DataIntegrityError):
        create_manual_offer(database, nbu_client, {**offer_values, "bank_name": "БАНК А"})
    assert database.list_bank_offers() == [saved]


def test_source_parameters_cannot_be_overridden_by_user_values(database, nbu_client, offer_values):
    # Ignore submitted issue and calendar fields even if they contradict the NBU response.
    saved = create_manual_offer(database, nbu_client, {
        **offer_values, "currency": "USD", "nominal": "999", "calendar": [], "nominal_rate": "99",
    })
    assert saved["currency"] == "UAH" and saved["nominal"] == "1000" and saved["nominal_rate"] == "15.680"
    assert len(saved["calendar"]) == 3


def test_failed_lookup_preserves_existing_manual_quotation(database, nbu_client, offer_values):
    # Keep an existing saved quotation even if another bank's fresh NBU lookup fails.
    saved = create_manual_offer(database, nbu_client, offer_values)
    nbu_client.lookup.side_effect = NbuError("NBU is unavailable.")
    with pytest.raises(ManualOfferValidationError):
        create_manual_offer(database, nbu_client, {**offer_values, "bank_name": "Банк Б"})
    assert database.list_bank_offers() == [saved]


def test_edit_manual_offer_offline_keeps_source_data_and_other_records(database, nbu_client, offer_values):
    # Save two independent manual offers and make the network unavailable for editing.
    saved = create_manual_offer(database, nbu_client, offer_values)
    other = create_manual_offer(database, nbu_client, {**offer_values, "bank_name": "Банк Б"})
    nbu_client.reset_mock()
    nbu_client.lookup.side_effect = NbuError("NBU is unavailable.")

    # Change user fields while ignoring attempted source-data overrides.
    updated = update_manual_offer(database, nbu_client, saved["id"], {
        **offer_values, "bank_name": "Банк В", "quote_date": "2026-11-17", "purchase_price": "999.01",
        "currency": "USD", "calendar": [],
    })
    nbu_client.lookup.assert_not_called()
    assert updated["bank_name"] == "Банк В" and updated["quote_date"] == "2026-11-17"
    assert updated["purchase_price"] == "999.01" and updated["currency"] == saved["currency"]
    assert updated["calendar"] == saved["calendar"] and updated["nominal_rate"] == saved["nominal_rate"]
    assert database.get_manual_bank_offer(other["id"]) == other


def test_edit_changed_isin_loads_fresh_nbu_data(database, nbu_client, nbu_data, offer_values):
    # Save the first issue and configure a distinct NBU issue with a different calendar.
    saved = create_manual_offer(database, nbu_client, offer_values)
    new_data = deepcopy(nbu_data)
    new_data["issue"].update(isin="UA4000000001", currency="USD", nominal_rate="4.50")
    new_data["payments"][1]["amount"] = "20.25"
    nbu_client.lookup.return_value = new_data
    nbu_client.reset_mock()

    # Replace the ISIN only after the new issue is fetched and validated.
    updated = update_manual_offer(database, nbu_client, saved["id"], {**offer_values, "isin": "ua4000000001"})
    nbu_client.lookup.assert_called_once_with("UA4000000001")
    assert updated["id"] == saved["id"] and updated["currency"] == "USD"
    assert updated["isin"] == "UA4000000001" and updated["nominal_rate"] == "4.50"
    assert updated["calendar"][1]["amount"] == "20.25"


@pytest.mark.parametrize("failure", ["unavailable", "invalid_calendar", "duplicate", "invalid_price"])
def test_failed_edit_preserves_both_manual_quotations(database, nbu_client, nbu_data, offer_values, failure):
    # Establish two independent quotations and prepare one failing update.
    saved = create_manual_offer(database, nbu_client, offer_values)
    other = create_manual_offer(database, nbu_client, {**offer_values, "bank_name": "Банк Б"})
    changed = {**offer_values, "isin": "UA4000000001"}
    if failure == "unavailable":
        nbu_client.lookup.side_effect = NbuError("NBU is unavailable.")
    elif failure == "invalid_calendar":
        nbu_data["issue"]["isin"] = "UA4000000001"
        nbu_data["payments"].pop()
    elif failure == "duplicate":
        changed = {**offer_values, "bank_name": " БАНК б "}
    else:
        changed = {**offer_values, "purchase_price": "1.001"}

    # Reject the update without changing either saved record.
    expected = DataIntegrityError if failure == "duplicate" else ManualOfferValidationError
    with pytest.raises(expected):
        update_manual_offer(database, nbu_client, saved["id"], changed)
    assert database.get_manual_bank_offer(saved["id"]) == saved
    assert database.get_manual_bank_offer(other["id"]) == other


def test_concurrent_change_during_lookup_does_not_overwrite_newer_offer(database, nbu_client, nbu_data, offer_values):
    # Change the saved quote while a new ISIN is being loaded.
    saved = create_manual_offer(database, nbu_client, offer_values)
    new_data = deepcopy(nbu_data)
    new_data["issue"]["isin"] = "UA4000000001"

    def lookup_after_edit(isin):
        database.update_manual_bank_offer(saved["id"], {**saved, "purchase_price": "777.00"})
        return new_data

    nbu_client.lookup.side_effect = lookup_after_edit
    with pytest.raises(ManualOfferValidationError, match="invalid fields") as failure:
        update_manual_offer(database, nbu_client, saved["id"], {**offer_values, "isin": "UA4000000001"})
    assert "changed" in failure.value.errors["form"]
    assert database.get_manual_bank_offer(saved["id"])["purchase_price"] == "777.00"


def test_delete_manual_offer_preserves_other_sources(database, nbu_client, offer_values):
    # Keep another manual quote while deleting only the requested ID.
    saved = create_manual_offer(database, nbu_client, offer_values)
    other = create_manual_offer(database, nbu_client, {**offer_values, "bank_name": "Банк Б"})
    nbu_client.reset_mock()
    assert delete_manual_offer(database, saved["id"])
    assert not delete_manual_offer(database, saved["id"])
    assert update_manual_offer(database, nbu_client, saved["id"], offer_values) is None
    assert database.list_bank_offers() == [other]
    nbu_client.lookup.assert_not_called()
