"""Check complete bank offer snapshots through the public storage API without SQLite access."""

from contextlib import contextmanager
from copy import deepcopy

import pytest

from ovdp_tracker.db import Database, DatabaseError, DataIntegrityError


@pytest.fixture
def offer_snapshot():
    return {
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T15:30:00Z",
        "nbu_warning": None,
        "offers": [
            {
                "provider_key": "privatbank", "bank_name": "ПриватБанк", "isin": "UA4000238976",
                "currency": "UAH", "quote_date": "2026-11-16", "maturity_date": "2027-03-24",
                "purchase_price": "1031.38", "bank_yield": "13.1234567890123456789", "bank_yield_type": "SIM",
                "nominal_rate": "15.68", "nominal_rate_error": None, "calendar_error": None,
                "calendar": [
                    {"kind": "coupon", "payment_date": "2027-03-24", "amount": "78.40"},
                    {"kind": "redemption", "payment_date": "2027-03-24", "amount": "1000.00"},
                ],
            },
            {
                "provider_key": "privatbank", "bank_name": "ПриватБанк", "isin": "UA4000000002",
                "currency": "USD", "quote_date": "2026-11-17", "maturity_date": "2027-06-23",
                "purchase_price": "1000.01", "bank_yield": "4.15", "bank_yield_type": "YTM",
                "nominal_rate": None, "nominal_rate_error": "Issue not found.", "calendar_error": None,
                "calendar": [
                    {"kind": "coupon", "payment_date": "2026-12-23", "amount": "0.00"},
                    {"kind": "coupon", "payment_date": "2027-06-23", "amount": "20.15"},
                    {"kind": "redemption", "payment_date": "2027-06-23", "amount": "1000.00"},
                ],
            },
            {
                "provider_key": "privatbank", "bank_name": "ПриватБанк", "isin": "UA4000000003",
                "currency": "EUR", "quote_date": "2026-11-16", "maturity_date": "2027-06-23",
                "purchase_price": "999999999999999999999999.99", "bank_yield": None, "bank_yield_type": None,
                "nominal_rate": "3.25", "nominal_rate_error": None,
                "calendar": [], "calendar_error": "Incomplete payment calendar.",
            },
        ],
    }


def test_unloaded_source_has_no_snapshot(database):
    assert database.get_bank_offer_snapshot("privatbank") is None
    assert database.get_bank_offer_snapshot("unknown") is None


def test_snapshot_survives_restart_with_exact_money_rates_and_source_dates(database, database_path, offer_snapshot):
    # Save normalized strings without mutating the supplied domain dictionary.
    expected = deepcopy(offer_snapshot)
    database.replace_bank_offer_snapshot(offer_snapshot)
    assert offer_snapshot == expected
    assert database.get_bank_offer_snapshot("privatbank") == expected
    database.close()

    # Restore all currencies, distinct quote dates, event kinds and unavailable-field diagnostics.
    with Database(database_path) as reopened:
        saved = reopened.get_bank_offer_snapshot("privatbank")
        assert saved == expected
        assert saved["offers"][0]["purchase_price"] == "1031.38"
        assert saved["offers"][0]["bank_yield"] == "13.1234567890123456789"
        assert saved["offers"][1]["calendar"][0]["amount"] == "0.00"
        assert saved["offers"][2]["purchase_price"] == "999999999999999999999999.99"
        assert reopened.list_banks() == reopened.list_issues() == reopened.list_lots() == []
        assert reopened.list_scheduled_payments() == reopened.list_actual_payments() == reopened.list_sales() == []


@pytest.mark.parametrize("empty", [False, True])
def test_replacement_removes_all_old_currencies_and_preserves_other_sources(
    database, database_path, offer_snapshot, empty,
):
    # Store two independently keyed sources without creating any portfolio bank.
    database.replace_bank_offer_snapshot(offer_snapshot)
    neighbor = {**offer_snapshot, "provider_key": "other-source", "bank_name": "Other bank", "offers": []}
    database.replace_bank_offer_snapshot(neighbor)

    # Replace the whole source with a subset or a valid empty result, retaining NBU diagnostics.
    updated = {
        **offer_snapshot, "offers": [] if empty else [offer_snapshot["offers"][2]],
        "fetched_at": "2026-11-14T15:30:00Z", "nbu_warning": "NBU is unavailable.",
    }
    database.replace_bank_offer_snapshot(updated)
    assert database.get_bank_offer_snapshot("privatbank") == updated
    assert database.get_bank_offer_snapshot("other-source") == neighbor
    database.close()

    # Keep the successful empty snapshot distinguishable from a source that was never loaded.
    with Database(database_path) as reopened:
        assert reopened.get_bank_offer_snapshot("privatbank") == updated
        assert reopened.get_bank_offer_snapshot("other-source") == neighbor
        assert reopened.get_bank_offer_snapshot("unloaded-source") is None


def test_snapshot_is_visible_to_other_connections_only_after_commit(database, database_path, offer_snapshot):
    # Open the observer before acquiring the write lock and prepare a complete replacement.
    database.replace_bank_offer_snapshot(offer_snapshot)
    updated = {**offer_snapshot, "offers": [], "fetched_at": "2026-11-14T15:30:00Z"}
    with Database(database_path) as observer:
        # Keep both the previous offers and timestamp visible until the grouped transaction commits.
        with database.transaction():
            database.replace_bank_offer_snapshot(updated)
            assert database.get_bank_offer_snapshot("privatbank") == updated
            assert observer.get_bank_offer_snapshot("privatbank") == offer_snapshot

        # Publish the complete replacement in one step.
        assert observer.get_bank_offer_snapshot("privatbank") == updated


@pytest.mark.parametrize("failure", ["constraint", "commit", "grouped"])
def test_failed_write_keeps_previous_snapshot_and_loading_time(
    database, database_path, offer_snapshot, monkeypatch, failure,
):
    # Establish a successfully committed snapshot before simulating a replacement failure.
    database.replace_bank_offer_snapshot(offer_snapshot)
    updated = {**offer_snapshot, "offers": [], "fetched_at": "2026-11-14T15:30:00Z"}
    original_transaction = database.transaction

    # Fail at the end of a real write transaction to exercise rollback after the upsert.
    @contextmanager
    def failing_transaction():
        with original_transaction():
            yield
            raise DatabaseError("Injected snapshot commit failure.")

    with monkeypatch.context() as patch:
        if failure == "commit":
            patch.setattr(database, "transaction", failing_transaction)

        # Exercise a database constraint, an independent write failure or a related operation's failure.
        expected_error = DataIntegrityError if failure == "constraint" else DatabaseError
        with pytest.raises(expected_error):
            if failure == "constraint":
                database.replace_bank_offer_snapshot({**updated, "fetched_at": None})
            elif failure == "grouped":
                with database.transaction():
                    database.replace_bank_offer_snapshot(updated)
                    database.add_bank("Temporary bank")
                    raise DatabaseError("Related operation failed.")
            else:
                database.replace_bank_offer_snapshot(updated)

    # Preserve the exact previous payload and fetched_at, including after reopening the file.
    assert database.get_bank_offer_snapshot("privatbank") == offer_snapshot
    assert database.list_banks() == []
    database.close()
    with Database(database_path) as reopened:
        assert reopened.get_bank_offer_snapshot("privatbank") == offer_snapshot


def test_nonserializable_snapshot_preserves_previous_data(database, offer_snapshot):
    # Commit a valid snapshot before supplying a payload that cannot be serialized.
    database.replace_bank_offer_snapshot(offer_snapshot)

    # Reject the bad payload without discarding the previously committed offers or loading time.
    with pytest.raises(TypeError):
        database.replace_bank_offer_snapshot({**offer_snapshot, "offers": {"invalid"}})
    assert database.get_bank_offer_snapshot("privatbank") == offer_snapshot
