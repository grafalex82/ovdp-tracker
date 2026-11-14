"""Exercise additive schema migration against a frozen schema 3 using low-level SQLite checks."""

from contextlib import closing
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
            "WHERE tbl_name != 'bank_offer_snapshots' ORDER BY name"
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
        assert database.get_schema_version() == 4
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

    # Reopen schema 4 without any further DDL and verify the independent catalog starts empty.
    upgraded = legacy_path.read_bytes()
    with Database(legacy_path) as reopened:
        assert reopened.get_schema_version() == 4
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
                or failure == "version" and sql == "PRAGMA user_version = 4"):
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
        assert database.get_schema_version() == 4
        assert database.get_lot(21)["purchase_price"] == "950.01"
