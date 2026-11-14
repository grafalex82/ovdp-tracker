"""Verify all-currency refreshes, independent NBU diagnostics and preservation of portfolio history."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from ovdp_tracker.db import Database, DatabaseError
from ovdp_tracker.nbu import NbuClient, NbuError
from ovdp_tracker.offers import OfferRefreshError, prepare_offer_rows, refresh_offers
from ovdp_tracker.privatbank import PrivatBankClient, PrivatBankError, parse_offers

FETCHED_AT = "2026-11-14T15:30:00Z"


@pytest.fixture
def sources(monkeypatch):
    # Reuse public quote examples while preventing every actual bank and NBU network request.
    path = Path(__file__).parent / "fixtures" / "privatbank_bargaining.json"
    records = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)["data"]
    offers = parse_offers(records)
    bank = Mock(spec=PrivatBankClient)
    bank.fetch_offers.return_value = offers
    nbu = Mock(spec=NbuClient)
    nbu.lookup_many.return_value = {
        offer["isin"]: {"data": {"issue": {
            "isin": offer["isin"], "currency": offer["currency"], "maturity_date": offer["maturity_date"],
            "nominal_rate": "15.1234567890123456789",
        }, "payments": []}, "error": None}
        for offer in offers
    }

    # Give successful replacements a deterministic UTC timestamp distinct from the old snapshot.
    class RefreshTime(datetime):
        @classmethod
        def now(cls, tz=None):
            """Return the fixed successful loading time in the requested timezone."""
            assert tz is timezone.utc
            return cls(2026, 11, 14, 15, 30, tzinfo=tz)

    monkeypatch.setattr("ovdp_tracker.offers.datetime", RefreshTime)
    return {"bank": bank, "nbu": nbu, "records": records, "offers": offers, "results": nbu.lookup_many.return_value}


@pytest.fixture
def previous_snapshot(database, sources):
    # Commit old prices and nominal rates in all currencies so stale data reuse is observable.
    offers = deepcopy(sources["offers"])
    for offer in offers:
        offer.update({"purchase_price": "999.99", "nominal_rate": "99.99", "nominal_rate_error": None})
    snapshot = {
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T15:30:00Z",
        "offers": offers, "nbu_warning": None,
    }
    database.replace_bank_offer_snapshot(snapshot)
    return snapshot


def test_refresh_replaces_all_currencies_with_one_batch_and_survives_restart(database, database_path, sources):
    # Fetch and enrich the full set without modifying the normalized bank response or NBU results.
    original_offers, original_results = deepcopy(sources["offers"]), deepcopy(sources["results"])
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])
    sources["bank"].fetch_offers.assert_called_once_with()
    sources["nbu"].lookup_many.assert_called_once_with([offer["isin"] for offer in sources["offers"]])
    assert sources["offers"] == original_offers and sources["results"] == original_results
    assert snapshot == database.get_bank_offer_snapshot("privatbank")
    assert snapshot["fetched_at"] == FETCHED_AT and snapshot["nbu_warning"] is None

    # Preserve every currency and each reference rate's full precision without persisting calculated XIRR.
    assert {offer["currency"] for offer in snapshot["offers"]} == {"UAH", "USD", "EUR"}
    assert all(offer["nominal_rate"] == "15.1234567890123456789" for offer in snapshot["offers"])
    assert all(offer["nominal_rate_error"] is None and "xirr" not in offer for offer in snapshot["offers"])
    assert [offer["calendar"] for offer in snapshot["offers"]] == [offer["calendar"] for offer in original_offers]
    assert database.list_banks() == database.list_issues() == database.list_lots() == []
    assert database.list_sales() == database.list_scheduled_payments() == database.list_actual_payments() == []
    database.close()

    # Reopen the temporary file and reproduce the same calculations entirely from the saved snapshot.
    with Database(database_path) as reopened:
        saved = reopened.get_bank_offer_snapshot("privatbank")
        assert saved == snapshot
        assert prepare_offer_rows(saved)[0]["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)


def test_nbu_failure_saves_fresh_prices_and_calendars_without_old_rates(database, sources, previous_snapshot):
    # Fail reference enrichment after the bank supplies a new price and an updated coupon amount.
    sources["offers"][0]["purchase_price"] = "1032.38"
    sources["offers"][0]["calendar"][0]["amount"] = "79.40"
    sources["nbu"].lookup_many.side_effect = NbuError("Could not load the NBU directory.")

    # Commit all new currencies and mark every nominal rate unavailable, retaining calculable bank flows.
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])
    assert snapshot == database.get_bank_offer_snapshot("privatbank")
    assert snapshot["fetched_at"] == FETCHED_AT != previous_snapshot["fetched_at"]
    assert snapshot["nbu_warning"] and "NBU" in snapshot["nbu_warning"]
    assert all(offer["nominal_rate"] is None for offer in snapshot["offers"])
    assert all(offer["nominal_rate_error"] == snapshot["nbu_warning"] for offer in snapshot["offers"])
    row = prepare_offer_rows(snapshot)[0]
    assert row["purchase_price"] == "1032.38" and row["next_coupon"]["amount"] == "79.40"
    assert row["xirr"]["rate"] == pytest.approx((1079.40 / 1032.38) ** (365 / 128) - 1, abs=0.000001)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("currency", "USD", "currency"), ("currency", "JPY", "currency"),
    ("maturity_date", "2027-03-25", "maturity"), ("maturity_date", "invalid date", "maturity"),
    ("nominal_rate", "NaN", "nominal rate"), ("nominal_rate", "Infinity", "nominal rate"),
    ("nominal_rate", "-1", "nominal rate"), ("nominal_rate", "unknown", "nominal rate"),
    ("nominal_rate", "", "nominal rate"), ("nominal_rate", None, "nominal rate"),
])
def test_conflicting_or_unsupported_reference_data_affects_only_its_rate(
    database, sources, previous_snapshot, field, value, reason,
):
    # Corrupt only the first reference record, leaving healthy neighbors and a stale saved rate available.
    sources["results"]["UA4000238976"]["data"]["issue"][field] = value
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])
    first, second = snapshot["offers"][:2]

    # Keep the new quote and XIRR rather than substituting a nominal rate from the preceding snapshot.
    assert snapshot["nbu_warning"] is None
    assert first["nominal_rate"] is None and reason in first["nominal_rate_error"]
    assert first["purchase_price"] == "1031.38"
    assert second["nominal_rate"] == "15.1234567890123456789" and second["nominal_rate_error"] is None
    assert prepare_offer_rows(snapshot)[0]["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)
    assert database.get_bank_offer_snapshot("privatbank") == snapshot


@pytest.mark.parametrize("rate", ["0", "17.1234567890123456789"])
def test_nominal_rate_retains_zero_and_all_source_digits(database, sources, rate):
    sources["results"]["UA4000238976"]["data"]["issue"]["nominal_rate"] = rate
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])
    assert snapshot["offers"][0]["nominal_rate"] == rate
    assert snapshot["offers"][0]["nominal_rate_error"] is None


@pytest.mark.parametrize("reason", [
    "ISIN was not found in the NBU domestic bond directory.",
    "NBU returned multiple records for this ISIN.",
    "NBU returned an incomplete or malformed bond record.",
])
def test_per_isin_nbu_failure_preserves_its_reason_and_healthy_neighbors(database, sources, reason):
    sources["results"]["UA4000238976"] = {"data": None, "error": reason}
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])
    assert snapshot["offers"][0]["nominal_rate"] is None
    assert snapshot["offers"][0]["nominal_rate_error"] == reason
    assert snapshot["offers"][1]["nominal_rate_error"] is None
    assert snapshot["nbu_warning"] is None


@pytest.mark.parametrize("failure", ["timeout", "price", "duplicate"])
def test_bank_failure_keeps_the_entire_previous_snapshot(database, database_path, sources, previous_snapshot, failure):
    # Raise a transport failure or run real mandatory-field validation on an invalid response.
    if failure == "timeout":
        sources["bank"].fetch_offers.side_effect = PrivatBankError("Could not load public Privat24 offers.")
    else:
        if failure == "price":
            sources["records"][0]["sellPrice"] = Decimal("1031.385")
        else:
            sources["records"].append(deepcopy(sources["records"][0]))
        sources["bank"].fetch_offers.side_effect = lambda: parse_offers(sources["records"])

    # Reject the refresh before reference requests or writes, without advancing its successful loading time.
    with pytest.raises(OfferRefreshError, match="Could not refresh bank offers"):
        refresh_offers(database, sources["bank"], sources["nbu"])
    sources["nbu"].lookup_many.assert_not_called()
    assert database.get_bank_offer_snapshot("privatbank") == previous_snapshot
    with Database(database_path) as observer:
        assert observer.get_bank_offer_snapshot("privatbank") == previous_snapshot


def test_failed_commit_propagates_storage_error_and_rolls_back_snapshot(
    database, database_path, sources, previous_snapshot, monkeypatch,
):
    # Fail after the actual replacement statement, exercising rollback through the public transaction API.
    original_transaction = database.transaction

    @contextmanager
    def failing_transaction():
        with original_transaction():
            yield
            raise DatabaseError("Injected offer snapshot commit failure.")

    # Keep storage errors distinct from source failures and retain all previous currencies and timestamps.
    with monkeypatch.context() as patch:
        patch.setattr(database, "transaction", failing_transaction)
        with pytest.raises(DatabaseError, match="Injected offer snapshot commit failure"):
            refresh_offers(database, sources["bank"], sources["nbu"])
    assert database.get_bank_offer_snapshot("privatbank") == previous_snapshot
    with Database(database_path) as observer:
        assert observer.get_bank_offer_snapshot("privatbank") == previous_snapshot


def test_successful_empty_response_replaces_all_previous_currencies_without_nbu(database, sources, previous_snapshot):
    # A valid empty bank response is a successful replacement rather than a refresh failure.
    sources["bank"].fetch_offers.return_value = []
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])

    # Remove old rows and advance loading time while keeping the empty snapshot distinguishable from no snapshot.
    assert snapshot == {**previous_snapshot, "offers": [], "fetched_at": FETCHED_AT}
    assert database.get_bank_offer_snapshot("privatbank") == snapshot
    sources["nbu"].lookup_many.assert_not_called()


def test_refresh_and_calculation_preserve_corrected_issue_sales_and_actual_payments(database, database_path, sources):
    # Persist a purchase with confirmed income, a partial sale and a user-corrected calendar of the same ISIN.
    issue = database.add_issue(isin="UA4000238976", nominal="1000", currency="UAH", maturity_date="2027-03-24")
    bank = database.add_bank("My portfolio bank")
    lot = database.add_lot(issue_id=issue["id"], purchase_date="2025-01-01", purchase_price="950.01",
                           quantity=10, bank_id=bank["id"])
    coupon = database.add_scheduled_payment(issue_id=issue["id"], kind="coupon", planned_date="2026-03-24",
                                            amount="70.00")
    database.add_scheduled_payment(issue_id=issue["id"], kind="redemption", planned_date="2027-03-24", amount="1000")
    database.add_actual_payment(lot_id=lot["id"], scheduled_payment_id=coupon["id"], actual_date="2026-03-25",
                                amount="699.99")
    database.add_sale(lot_id=lot["id"], sale_date="2026-05-01", sale_price="1010.01", quantity=3)
    database.update_issue(
        issue["id"], nominal="1000", currency="UAH", maturity_date="2027-03-24", issue_date="2025-01-01",
        nominal_rate="99.00", coupon_period=182, bond_type="Corrected issue",
        payments=[
            {"kind": "coupon", "planned_date": "2026-03-24", "amount": "71.25"},
            {"kind": "coupon", "planned_date": "2027-03-24", "amount": "90.00"},
            {"kind": "redemption", "planned_date": "2027-03-24", "amount": "1000.00"},
        ],
    )

    # Snapshot every public portfolio collection before refreshing and calculating the independent bank catalogue.
    readers = (database.list_banks, database.list_issues, database.list_lots, database.list_scheduled_payments,
               database.list_actual_payments, database.list_sales)
    before = [reader() for reader in readers]
    snapshot = refresh_offers(database, sources["bank"], sources["nbu"])
    rows = prepare_offer_rows(snapshot)
    assert rows[0]["next_coupon"]["amount"] == "78.40"
    assert rows[0]["nominal_rate"] == "15.1234567890123456789"
    assert rows[0]["xirr"]["rate"] == pytest.approx(0.13555872, abs=0.000001)
    assert [reader() for reader in readers] == before
    database.close()

    # Preserve the exact original IDs, corrected event amounts, sales and confirmations across reopening.
    with Database(database_path) as reopened:
        readers = (reopened.list_banks, reopened.list_issues, reopened.list_lots, reopened.list_scheduled_payments,
                   reopened.list_actual_payments, reopened.list_sales)
        assert [reader() for reader in readers] == before
