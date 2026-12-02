"""Exercise additive schema migration against a frozen schema 3 using low-level SQLite checks."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from ovdp_tracker import create_app, db
from ovdp_tracker.db import Database

PORTFOLIO_TABLES = ("banks", "bond_issues", "bond_lots", "scheduled_payments", "actual_payments", "sales")


@pytest.fixture
def legacy_path(tmp_path):
    # Build the previous schema independently of the current schema definitions.
    path = tmp_path / "schema-three.sqlite3"
    schema = (Path(__file__).parent / "fixtures" / "schema_v3.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(schema)

        # Seed every portfolio entity with explicit, nonconsecutive identifiers and exact amounts.
        with connection:
            connection.execute("INSERT INTO banks VALUES (7, 'Bank A', 'bank a')")
            connection.execute("INSERT INTO banks VALUES (19, 'Bank B', 'bank b')")
            connection.execute(
                "INSERT INTO bond_issues VALUES "
                "(13, 'UA4000000001', '1000.00', 'UAH', '2027-06-01', '2024-01-01', '17.1234', 182, 'ОВДП')"
            )
            connection.execute("INSERT INTO bond_lots VALUES (21, 13, '2024-02-15', '950.01', 10, 7)")
            connection.execute("INSERT INTO bond_lots VALUES (29, 13, '2024-07-01', '1024.15', 5, 19)")
            connection.execute("INSERT INTO scheduled_payments VALUES (34, 13, 'coupon', '2024-08-15', '80.12')")
            connection.execute("INSERT INTO scheduled_payments VALUES (35, 13, 'coupon', '2027-06-01', '0.00')")
            connection.execute("INSERT INTO scheduled_payments VALUES (55, 13, 'redemption', '2027-06-01', '1000.00')")
            connection.execute("INSERT INTO actual_payments VALUES (89, 21, 13, 34, '2024-08-16', '795.01')")
            connection.execute("INSERT INTO actual_payments VALUES (97, 29, 13, 34, '2024-08-17', '400.60')")
            connection.execute("INSERT INTO sales VALUES (144, 21, '2025-01-01', '1050.10', 3)")
    return path


def read_portfolio_storage(path):
    # Capture rows, object definitions and root pages to detect table recreation as well as data loss.
    with closing(sqlite3.connect(path)) as connection:
        objects = connection.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master "
            "WHERE tbl_name NOT IN ('bank_offer_snapshots', 'bank_offers') ORDER BY name"
        ).fetchall()
        rows = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() for table in PORTFOLIO_TABLES
        }
    return objects, rows


@pytest.mark.parametrize("startup", ["database", "application"])
def test_schema_three_upgrade_preserves_every_entity_and_reopens(legacy_path, startup):
    # Record the original portfolio before opening it with the new application.
    original = read_portfolio_storage(legacy_path)
    if startup == "application":
        create_app({"TESTING": True, "DATABASE": str(legacy_path)})

    # Read all entity relationships through the public API after the additive upgrade.
    with Database(legacy_path) as database:
        assert database.get_schema_version() == 5
        assert [bank["id"] for bank in database.list_banks()] == [7, 19]
        issue = database.get_issue_by_isin("UA4000000001")
        assert issue["id"] == 13 and issue["nominal_rate"] == "17.1234"
        assert issue["issue_date"] == "2024-01-01" and issue["coupon_period"] == 182
        assert issue["bond_type"] == "ОВДП" and issue["nominal"] == "1000.00"
        first = database.get_lot(21)
        assert first["issue_id"] == 13 and first["bank_id"] == 7 and first["purchase_price"] == "950.01"
        assert database.get_lot(29)["issue_id"] == first["issue_id"]
        assert [event["id"] for event in database.list_scheduled_payments(13)] == [34, 35, 55]
        assert database.list_actual_payments(21)[0]["scheduled_payment_id"] == 34
        assert database.list_actual_payments(29)[0]["scheduled_payment_id"] == 34
        assert database.list_sales(21)[0]["id"] == 144
    assert read_portfolio_storage(legacy_path) == original

    # Reopen the current schema without any further DDL and verify the independent catalog starts empty.
    upgraded = legacy_path.read_bytes()
    with Database(legacy_path) as reopened:
        assert reopened.get_schema_version() == 5
    assert legacy_path.read_bytes() == upgraded
    with closing(sqlite3.connect(legacy_path)) as connection:
        assert connection.execute("SELECT * FROM bank_offer_snapshots").fetchall() == []
        assert connection.execute("PRAGMA foreign_key_list(bank_offer_snapshots)").fetchall() == []
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("failure", ["ddl", "version", "commit"])
def test_failed_upgrade_rolls_back_schema_version_and_all_history(legacy_path, monkeypatch, failure):
    # Inject failures after DDL or version mutation, or immediately before committing the migration.
    original = read_portfolio_storage(legacy_path)
    original_execute = Database._execute

    # Interrupt real SQLite operations so rollback must undo already executed changes.
    def fail_upgrade(self, sql, parameters=()):
        if failure == "commit" and sql == "COMMIT":
            raise db.DatabaseError("Injected migration failure.")
        result = original_execute(self, sql, parameters)
        if (failure == "ddl" and "CREATE TABLE bank_offer_snapshots" in sql
                or failure == "version" and sql == "PRAGMA user_version = 5"):
            original_execute(self, "SELECT * FROM nonexistent_migration_table")
        return result

    monkeypatch.setattr(Database, "_execute", fail_upgrade)
    with pytest.raises(db.DatabaseError):
        Database(legacy_path)

    # Verify that the previous application can still use its original schema and data.
    assert read_portfolio_storage(legacy_path) == original
    with closing(sqlite3.connect(legacy_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'bank_offer_snapshots'").fetchall() == []
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    # Allow a clean retry to finish the same upgrade after the failure is removed.
    monkeypatch.setattr(Database, "_execute", original_execute)
    with Database(legacy_path) as database:
        assert database.get_schema_version() == 5
        assert database.get_lot(21)["purchase_price"] == "950.01"


@pytest.fixture
def schema_four_path(legacy_path):
    # Add the independently specified schema 4 snapshot table to the frozen portfolio schema.
    with closing(sqlite3.connect(legacy_path)) as connection:
        with connection:
            connection.execute(
                "CREATE TABLE bank_offer_snapshots (provider_key TEXT PRIMARY KEY NOT NULL, "
                "fetched_at TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            connection.execute("PRAGMA user_version = 4")
    return legacy_path


@pytest.fixture
def legacy_snapshot():
    return {
        "provider_key": "privatbank", "bank_name": "ПриватБанк", "fetched_at": "2026-11-13T15:30:00Z",
        "nbu_warning": "NBU unavailable.",
        "offers": [
            {
                "isin": "UA4000238976", "currency": "UAH", "quote_date": "2026-11-16",
                "purchase_price": "1031.38", "maturity_date": "2027-03-24", "nominal_rate": None,
                "calendar": [{"kind": "redemption", "payment_date": "2027-03-24", "amount": "1000.00"}],
                "calendar_error": None, "nominal_rate_error": "NBU unavailable.",
            },
            {
                "isin": "UA4000000002", "currency": "USD", "quote_date": "2026-11-17",
                "purchase_price": "1000.01", "maturity_date": "2027-06-23", "nominal_rate": "4.1234",
                "calendar": [], "calendar_error": "Missing calendar.", "nominal_rate_error": None,
            },
        ],
    }


def save_schema_four_snapshot(path, snapshot):
    # Save the exact legacy JSON representation without using the current storage implementation.
    payload = {key: value for key, value in snapshot.items() if key not in ("provider_key", "fetched_at")}
    with closing(sqlite3.connect(path)) as connection:
        with connection:
            connection.execute(
                "INSERT INTO bank_offer_snapshots VALUES (?, ?, ?)",
                (snapshot["provider_key"], snapshot["fetched_at"], json.dumps(payload, ensure_ascii=False)),
            )


@pytest.mark.parametrize("snapshot_state", ["populated", "empty", "absent"])
def test_schema_four_migration_preserves_snapshot_and_portfolio(schema_four_path, legacy_snapshot, snapshot_state):
    # Prepare each possible source state and capture the complete original portfolio.
    snapshot = {**legacy_snapshot, "offers": []} if snapshot_state == "empty" else legacy_snapshot
    if snapshot_state != "absent":
        save_schema_four_snapshot(schema_four_path, snapshot)
    original = read_portfolio_storage(schema_four_path)

    # Verify the existing public API reconstructs exactly the previous snapshot, including an empty result.
    with Database(schema_four_path) as database:
        assert database.get_schema_version() == 5
        assert database.get_bank_offer_snapshot("privatbank") == (None if snapshot_state == "absent" else snapshot)
        assert database.get_lot(21)["purchase_price"] == "950.01"
    assert read_portfolio_storage(schema_four_path) == original

    # Check individual migrated records and metadata without depending on the future public offers API.
    with closing(sqlite3.connect(schema_four_path)) as connection:
        rows = connection.execute("SELECT payload FROM bank_offers ORDER BY position").fetchall()
        assert [json.loads(row[0]) for row in rows] == ([] if snapshot_state == "absent" else snapshot["offers"])
        metadata = connection.execute("SELECT fetched_at, payload FROM bank_offer_snapshots").fetchall()
        if snapshot_state == "absent":
            assert metadata == []
        else:
            assert metadata[0][0] == snapshot["fetched_at"]
            assert json.loads(metadata[0][1])["nbu_warning"] == snapshot["nbu_warning"]
            assert "offers" not in json.loads(metadata[0][1])


@pytest.mark.parametrize("failure", ["insert", "metadata", "version", "commit"])
def test_schema_four_migration_failure_rolls_back_everything(schema_four_path, legacy_snapshot, monkeypatch, failure):
    # Preserve the legacy snapshot and portfolio before injecting a failure after a real write.
    save_schema_four_snapshot(schema_four_path, legacy_snapshot)
    original = read_portfolio_storage(schema_four_path)
    original_execute = Database._execute

    # Fail after moving a row, changing metadata or the version, or just before committing.
    def fail_migration(self, sql, parameters=()):
        if failure == "commit" and sql == "COMMIT":
            raise db.DatabaseError("Injected migration failure.")
        result = original_execute(self, sql, parameters)
        if (failure == "insert" and sql.startswith("INSERT INTO bank_offers ")
                or failure == "metadata" and sql.startswith("UPDATE bank_offer_snapshots ")
                or failure == "version" and sql == "PRAGMA user_version = 5"):
            raise db.DatabaseError("Injected migration failure.")
        return result

    monkeypatch.setattr(Database, "_execute", fail_migration)
    with pytest.raises(db.DatabaseError, match="Injected migration failure"):
        Database(schema_four_path)

    # Confirm schema 4 and its exact saved snapshot remain available for a clean retry.
    assert read_portfolio_storage(schema_four_path) == original
    with closing(sqlite3.connect(schema_four_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'bank_offers'").fetchall() == []
        payload = json.loads(connection.execute("SELECT payload FROM bank_offer_snapshots").fetchone()[0])
        assert payload["offers"] == legacy_snapshot["offers"]
        assert payload["nbu_warning"] == legacy_snapshot["nbu_warning"]
    monkeypatch.setattr(Database, "_execute", original_execute)
    with Database(schema_four_path) as database:
        assert database.get_bank_offer_snapshot("privatbank") == legacy_snapshot
