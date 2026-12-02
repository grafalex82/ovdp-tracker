"""Exercise manual and automatic bank quotations through the public storage API."""

from copy import deepcopy

import pytest

from ovdp_tracker.db import Database, DatabaseError, DataIntegrityError


@pytest.fixture
def manual_offer():
    return {
        "bank_name": "  Банк А  ", "isin": " ua4000238976 ", "currency": "UAH",
        "quote_date": "2026-11-16", "purchase_price": "1031.38", "maturity_date": "2027-03-24",
        "nominal_rate": "15.68", "calendar": [
            {"kind": "coupon", "payment_date": "2027-03-24", "amount": "78.40"},
            {"kind": "redemption", "payment_date": "2027-03-24", "amount": "1000.00"},
        ],
    }


@pytest.fixture
def bank_snapshot(manual_offer):
    return {
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T15:30:00Z",
        "nbu_warning": None, "offers": [{**manual_offer, "isin": "UA4000238976", "bank_name": "ПриватБанк"}],
    }


def test_manual_offer_crud_and_restart(database, database_path, manual_offer):
    # Save normalized identity and preserve the complete calendar without mutating input.
    original = deepcopy(manual_offer)
    saved = database.add_manual_bank_offer(manual_offer)
    assert manual_offer == original
    assert saved["bank_name"] == "Банк А" and saved["isin"] == "UA4000238976"
    assert saved["provider_key"] == "manual" and saved["calendar"] == original["calendar"]
    assert database.get_manual_bank_offer(saved["id"]) == saved

    # Replace a record, reopen the database and remove only the selected record.
    updated = database.update_manual_bank_offer(saved["id"], {**saved, "purchase_price": "1000.01"})
    assert updated["id"] == saved["id"] and updated["purchase_price"] == "1000.01"
    database.close()
    with Database(database_path) as reopened:
        assert reopened.list_bank_offers() == [updated]
        assert reopened.delete_manual_bank_offer(saved["id"])
        assert not reopened.delete_manual_bank_offer(saved["id"])
        assert reopened.get_manual_bank_offer(saved["id"]) is None
        assert reopened.update_manual_bank_offer(saved["id"], manual_offer) is None


def test_manual_duplicate_check_and_automatic_source_isolation(database, manual_offer, bank_snapshot):
    # Allow the same ISIN at different banks and independently in an automatic source.
    database.replace_bank_offer_snapshot(bank_snapshot)
    first = database.add_manual_bank_offer(manual_offer)
    second = database.add_manual_bank_offer({**manual_offer, "bank_name": "Банк Б"})
    same_bank = database.add_manual_bank_offer({**manual_offer, "bank_name": "ПриватБанк"})
    assert len(database.list_bank_offers()) == 4

    # Reject normalized duplicates on both creation and update while preserving existing rows.
    before = database.list_bank_offers()
    with pytest.raises(DataIntegrityError, match="already exists"):
        database.add_manual_bank_offer({**manual_offer, "bank_name": " бАнК а ", "isin": "UA4000238976"})
    with pytest.raises(DataIntegrityError, match="already exists"):
        database.update_manual_bank_offer(second["id"], {**manual_offer, "bank_name": "БАНК А"})
    assert database.list_bank_offers() == before
    assert database.get_manual_bank_offer(first["id"]) == first
    assert database.get_manual_bank_offer(same_bank["id"]) == same_bank

    # Prevent manual CRUD and snapshot replacement from modifying the other kind of source.
    automatic = next(row for row in before if row["provider_key"] == "privatbank")
    assert database.get_manual_bank_offer(automatic["id"]) is None
    assert database.update_manual_bank_offer(automatic["id"], manual_offer) is None
    assert not database.delete_manual_bank_offer(automatic["id"])
    with pytest.raises(ValueError, match="manual offer source"):
        database.replace_bank_offer_snapshot({**bank_snapshot, "provider_key": "manual"})
    assert database.list_bank_offers() == before


def test_refresh_and_clear_preserve_portfolio(database, lot, manual_offer, bank_snapshot):
    # Save manual and automatic offers alongside an existing portfolio position.
    original_lot = database.get_lot(lot["id"])
    manual = database.add_manual_bank_offer({**manual_offer, "bank_name": "ПриватБанк"})
    database.replace_bank_offer_snapshot(bank_snapshot)
    updated = {**bank_snapshot, "offers": [], "fetched_at": "2026-11-14T15:30:00Z"}
    database.replace_bank_offer_snapshot(updated)

    # A successful empty update removes automatic rows only, retaining metadata and the manual offer.
    assert database.list_bank_offers() == [manual]
    assert database.get_bank_offer_snapshot("privatbank") == updated
    assert database.get_lot(lot["id"]) == original_lot

    # Clear multiple currencies and sources, including metadata for an empty snapshot.
    dollar = database.add_manual_bank_offer({**manual_offer, "bank_name": "Другой банк", "currency": "USD"})
    other = {**bank_snapshot, "provider_key": "other", "offers": bank_snapshot["offers"]}
    database.replace_bank_offer_snapshot(other)
    assert dollar in database.list_bank_offers()
    database.clear_bank_offers()
    assert database.list_bank_offers() == []
    assert database.get_bank_offer_snapshot("privatbank") is None
    assert database.get_bank_offer_snapshot("other") is None
    assert database.get_lot(lot["id"]) == original_lot


@pytest.mark.parametrize("operation, failing_sql", [
    ("refresh", "DELETE FROM bank_offers"), ("refresh", "INSERT INTO bank_offers"),
    ("clear", "DELETE FROM bank_offers"), ("clear", "DELETE FROM bank_offer_snapshots"),
])
def test_failed_catalogue_writes_roll_back_all_sources(
    database, manual_offer, bank_snapshot, monkeypatch, operation, failing_sql,
):
    # Establish records across multiple sources and save the exact visible state.
    manual = database.add_manual_bank_offer(manual_offer)
    database.replace_bank_offer_snapshot(bank_snapshot)
    database.replace_bank_offer_snapshot({**bank_snapshot, "provider_key": "other", "offers": []})
    before = database.list_bank_offers()
    original_execute = database._execute

    # Raise after a real write so the public write scope must undo any partial mutation.
    def fail_after_delete(sql, parameters=()):
        result = original_execute(sql, parameters)
        if sql.startswith(failing_sql):
            raise DatabaseError("Injected catalogue write failure.")
        return result

    monkeypatch.setattr(database, "_execute", fail_after_delete)
    with pytest.raises(DatabaseError, match="Injected catalogue write failure"):
        if operation == "refresh":
            database.replace_bank_offer_snapshot(bank_snapshot)
        else:
            database.clear_bank_offers()

    # Both quotations and source metadata remain readable after rollback.
    assert database.list_bank_offers() == before
    assert database.get_manual_bank_offer(manual["id"]) == manual
    assert database.get_bank_offer_snapshot("privatbank") == bank_snapshot
    assert database.get_bank_offer_snapshot("other")["offers"] == []


def test_manual_and_clear_join_explicit_transaction(database, manual_offer, bank_snapshot):
    # Group a manual insertion and catalogue clear with an unrelated failing operation.
    database.replace_bank_offer_snapshot(bank_snapshot)
    before = database.list_bank_offers()
    with pytest.raises(DatabaseError, match="Related operation failed"):
        with database.transaction():
            database.add_manual_bank_offer(manual_offer)
            database.clear_bank_offers()
            raise DatabaseError("Related operation failed.")

    # Rolling back restores the original automatic rows and metadata.
    assert database.list_bank_offers() == before
    assert database.get_bank_offer_snapshot("privatbank") == bank_snapshot
