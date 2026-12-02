"""High-level storage API with SQLite details kept inside this module."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from ovdp_tracker.money import parse_money

DEFAULT_DATABASE = Path(__file__).resolve().parent.parent / "instance" / "portfolio.sqlite3"
SCHEMA_VERSION = 5
_MANUAL_OFFER_SOURCE = "manual"

_SNAPSHOT_SCHEMA_STATEMENT = """
    CREATE TABLE bank_offer_snapshots (
        provider_key TEXT PRIMARY KEY NOT NULL CHECK (length(trim(provider_key)) > 0),
        fetched_at TEXT NOT NULL,
        payload TEXT NOT NULL
    )
"""

_OFFER_SCHEMA_STATEMENT = """
    CREATE TABLE bank_offers (
        id INTEGER PRIMARY KEY,
        provider_key TEXT NOT NULL,
        bank_name TEXT NOT NULL,
        isin TEXT NOT NULL,
        currency TEXT NOT NULL,
        quote_date TEXT NOT NULL,
        purchase_price TEXT NOT NULL,
        position INTEGER NOT NULL,
        payload TEXT NOT NULL
    )
"""

# Execute individual SQL statements to create the schema in one transaction.
# In Python 3.11, executescript() commits any pending transaction first.
_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE banks (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        normalized_name TEXT NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE bond_issues (
        id INTEGER PRIMARY KEY,
        isin TEXT NOT NULL UNIQUE CHECK (length(trim(isin)) > 0),
        nominal TEXT NOT NULL,
        currency TEXT NOT NULL CHECK (currency IN ('UAH', 'USD', 'EUR')),
        maturity_date TEXT NOT NULL,
        issue_date TEXT NOT NULL DEFAULT '',
        nominal_rate TEXT NOT NULL DEFAULT '',
        coupon_period INTEGER,
        bond_type TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE bond_lots (
        id INTEGER PRIMARY KEY,
        issue_id INTEGER NOT NULL REFERENCES bond_issues(id) ON DELETE RESTRICT,
        purchase_date TEXT NOT NULL,
        purchase_price TEXT NOT NULL,
        quantity INTEGER NOT NULL
            CHECK (typeof(quantity) = 'integer' AND quantity > 0),
        bank_id INTEGER NOT NULL REFERENCES banks(id) ON DELETE RESTRICT,
        UNIQUE (id, issue_id)
    )
    """,
    """
    CREATE TABLE scheduled_payments (
        id INTEGER PRIMARY KEY,
        issue_id INTEGER NOT NULL REFERENCES bond_issues(id) ON DELETE RESTRICT,
        kind TEXT NOT NULL CHECK (kind IN ('coupon', 'redemption')),
        planned_date TEXT NOT NULL,
        amount TEXT NOT NULL,
        UNIQUE (issue_id, kind, planned_date),
        UNIQUE (id, issue_id)
    )
    """,
    """
    CREATE UNIQUE INDEX one_redemption_per_issue
        ON scheduled_payments(issue_id) WHERE kind = 'redemption'
    """,
    """
    CREATE TABLE actual_payments (
        id INTEGER PRIMARY KEY,
        lot_id INTEGER NOT NULL,
        issue_id INTEGER NOT NULL,
        scheduled_payment_id INTEGER NOT NULL,
        actual_date TEXT NOT NULL,
        amount TEXT NOT NULL,
        UNIQUE (lot_id, scheduled_payment_id),
        FOREIGN KEY (lot_id, issue_id) REFERENCES bond_lots(id, issue_id) ON DELETE CASCADE,
        FOREIGN KEY (scheduled_payment_id, issue_id) REFERENCES scheduled_payments(id, issue_id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE sales (
        id INTEGER PRIMARY KEY,
        lot_id INTEGER NOT NULL REFERENCES bond_lots(id) ON DELETE CASCADE,
        sale_date TEXT NOT NULL,
        sale_price TEXT NOT NULL,
        quantity INTEGER NOT NULL
            CHECK (typeof(quantity) = 'integer' AND quantity > 0)
    )
    """,
)

# Check shared maturity boundaries when inserting or updating calendar events.
_CALENDAR_CONFLICT = """
    SELECT 1 FROM bond_issues
    WHERE id = NEW.issue_id AND (
        (NEW.kind = 'redemption' AND NEW.planned_date != maturity_date)
        OR (NEW.kind = 'coupon' AND NEW.planned_date > maturity_date)
    )
"""
_SCHEMA_STATEMENTS += tuple(
    f"""
    CREATE TRIGGER validate_event_{operation.lower()} BEFORE {operation} ON scheduled_payments
    WHEN EXISTS ({_CALENDAR_CONFLICT})
    BEGIN
        SELECT RAISE(ABORT, 'Event date conflicts with issue maturity.');
    END
    """
    for operation in ("INSERT", "UPDATE")
)
_SCHEMA_STATEMENTS += (_SNAPSHOT_SCHEMA_STATEMENT, _OFFER_SCHEMA_STATEMENT)

_LOT_SELECT = """
    SELECT l.*, i.isin, i.nominal, i.currency, i.maturity_date,
           i.issue_date, i.nominal_rate, i.coupon_period, i.bond_type
    FROM bond_lots l JOIN bond_issues i ON i.id = l.issue_id
"""


class DatabaseError(RuntimeError):
    """A storage operation could not be completed."""


class DataIntegrityError(DatabaseError):
    """The supplied data conflicts with a database constraint."""


class SchemaVersionError(DatabaseError):
    """The database has an unsupported schema version and must not be changed."""


class Database:
    """Own a SQLite connection and expose storage operations without Flask.

    Monetary writes raise ValueError for invalid strings or more than two decimal places.
    """

    def __init__(self, path: str | Path | None = None):
        """Open storage at path or the default location for None and initialize its schema."""

        # Resolve the storage path and prepare an unopened instance.
        self._connection = None
        database_path = Path(path) if path is not None else DEFAULT_DATABASE

        # Open the file and enable connection-level integrity checks.
        try:
            database_path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(database_path)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
        except (OSError, sqlite3.Error) as error:
            self.close()
            raise DatabaseError("Could not open the database.") from error

        # Initialize the schema and release the connection if initialization fails.
        try:
            self._initialize_schema()
        except BaseException:
            self.close()
            raise


    def _get_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise DatabaseError("The database is closed.")
        return self._connection


    def close(self) -> None:
        """Close storage and roll back unfinished writes. Repeated calls are safe."""
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()


    def __enter__(self):
        """Enter the database context and return this open Database instance."""
        self._get_connection()
        return self


    def __exit__(self, exception_type, exception, traceback):
        """Close storage when the context exits and let any supplied exception propagate."""
        self.close()


    @contextmanager
    def transaction(self):
        """Group storage operations atomically, committing on success and rolling back on error."""

        # Reject nested transactions before starting another unit of work.
        connection = self._get_connection()
        if connection.in_transaction:
            raise DatabaseError("Nested transactions are not supported.")

        # Acquire the write lock before the caller performs checks or changes.
        self._execute("BEGIN IMMEDIATE")

        # Commit completed work and roll back any failure from the caller or commit.
        try:
            yield
            self._execute("COMMIT")
        except BaseException:
            connection.rollback()
            raise


    def _execute(self, sql, parameters=()):
        try:
            return self._get_connection().execute(sql, parameters)
        except sqlite3.IntegrityError as error:
            raise DataIntegrityError("The data violates a database constraint.") from error
        except sqlite3.Error as error:
            raise DatabaseError("The database operation failed.") from error


    def _fetch_one(self, sql, parameters=()):
        row = self._execute(sql, parameters).fetchone()
        return dict(row) if row is not None else None


    def _fetch_all(self, sql, parameters=()):
        return [dict(row) for row in self._execute(sql, parameters).fetchall()]


    @contextmanager
    def _write_scope(self):
        # Writes join an explicit transaction, or commit independently otherwise.
        if self._get_connection().in_transaction:
            yield
        else:
            with self.transaction():
                yield


    def _insert_record(self, table, values):
        # Prepare identifiers supplied by the API and placeholders for bound values.
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)

        # Insert and read back the new record within the same write scope.
        with self._write_scope():
            cursor = self._execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))
            return self._fetch_one(f"SELECT * FROM {table} WHERE id = ?", (cursor.lastrowid,))


    def get_schema_version(self) -> int:
        """Read the storage schema version and return it as an integer."""
        return self._execute("PRAGMA user_version").fetchone()[0]


    def _initialize_schema(self) -> None:
        """Create empty storage or migrate supported schemas without recreating portfolio tables."""

        # Keep version checks and schema creation in a single atomic transaction.
        with self.transaction():
            # Reuse the current schema without recreating any database objects.
            version = self.get_schema_version()
            if version == SCHEMA_VERSION:
                return

            # Add snapshot storage to schema 3 before migrating either supported legacy schema.
            if version == 3:
                self._execute(_SNAPSHOT_SCHEMA_STATEMENT)
                version = 4

            # Split saved source snapshots into metadata and individual quotations atomically.
            if version == 4:
                self._execute(_OFFER_SCHEMA_STATEMENT)
                snapshots = self._fetch_all("SELECT * FROM bank_offer_snapshots")
                for snapshot in snapshots:
                    payload = json.loads(snapshot["payload"])
                    offers = payload.pop("offers")
                    self._save_snapshot_offers(snapshot["provider_key"], payload["bank_name"], offers)
                    self._execute(
                        "UPDATE bank_offer_snapshots SET payload = ? WHERE provider_key = ?",
                        (json.dumps(payload, ensure_ascii=False, allow_nan=False), snapshot["provider_key"]),
                    )
                self._execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                return

            # Reject versions that this application cannot safely interpret.
            if version != 0:
                raise SchemaVersionError(
                    f"Unsupported SQLite schema version: {version} "
                    f"(supported version: {SCHEMA_VERSION}). The database has not been changed. "
                    "To discard development data, stop the application and delete the database file before restarting."
                )

            # Refuse to adopt an existing schema that has no version marker.
            if self._execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise SchemaVersionError(
                    "The existing database has an unversioned schema. "
                    "The database has not been changed."
                )

            # Create the empty schema and assign its version only after all statements succeed.
            for statement in _SCHEMA_STATEMENTS:
                self._execute(statement)
            self._execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


    def _save_snapshot_offers(self, provider_key: str, bank_name: str, offers: list) -> None:
        for position, offer in enumerate(offers):
            self._execute(
                "INSERT INTO bank_offers "
                "(provider_key, bank_name, isin, currency, quote_date, purchase_price, position, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (provider_key, offer.get("bank_name", bank_name), offer["isin"], offer["currency"],
                 offer["quote_date"], offer["purchase_price"], position,
                 json.dumps(offer, ensure_ascii=False, allow_nan=False)),
            )


    def get_bank_offer_snapshot(self, provider_key: str) -> dict | None:
        """Return provider_key's normalized snapshot with its UTC fetched_at string, or None if not loaded."""

        # Find the source's last successful snapshot without touching portfolio data.
        record = self._fetch_one("SELECT * FROM bank_offer_snapshots WHERE provider_key = ?", (provider_key,))
        if record is None:
            return None

        # Reconstruct the existing snapshot API from source metadata and its ordered quotations.
        payload = json.loads(record["payload"])
        rows = self._fetch_all(
            "SELECT payload FROM bank_offers WHERE provider_key = ? ORDER BY position", (provider_key,)
        )
        payload["offers"] = [json.loads(row["payload"]) for row in rows]
        return {**payload, "provider_key": record["provider_key"], "fetched_at": record["fetched_at"]}


    def replace_bank_offer_snapshot(self, snapshot: dict) -> None:
        """Replace a source's complete normalized snapshot, including all currencies and its UTC fetched_at.

        The dictionary contains provider_key, fetched_at, bank_name, offers and NBU diagnostics.
        Monetary values and rates must already be normalized decimal strings; no values are rounded or coerced.
        """

        # Serialize domain data before acquiring the write lock, preserving exact decimal strings.
        payload = snapshot.copy()
        provider_key = payload.pop("provider_key")
        if provider_key == _MANUAL_OFFER_SOURCE:
            raise ValueError("The manual offer source cannot be replaced by a bank snapshot.")
        fetched_at = payload.pop("fetched_at")
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
        offers = payload.pop("offers")
        serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)

        # Replace the full source snapshot and its loading time in the same atomic write.
        with self._write_scope():
            self._execute("DELETE FROM bank_offers WHERE provider_key = ?", (provider_key,))
            self._save_snapshot_offers(provider_key, payload["bank_name"], offers)
            self._execute(
                "INSERT INTO bank_offer_snapshots (provider_key, fetched_at, payload) VALUES (?, ?, ?) "
                "ON CONFLICT(provider_key) DO UPDATE SET fetched_at = excluded.fetched_at, payload = excluded.payload",
                (provider_key, fetched_at, serialized),
            )


    def list_bank_offers(self) -> list[dict]:
        """Return all saved bank quotations with their storage ID and provider key as dictionaries."""

        # Read both automatic and manual quotations without depending on source metadata.
        rows = self._fetch_all("SELECT id, provider_key, bank_name, isin, payload FROM bank_offers ORDER BY id")

        # Expose authoritative identifiers and normalized fields alongside the saved quotation data.
        return [
            {**json.loads(row["payload"]), "id": row["id"], "provider_key": row["provider_key"],
             "bank_name": row["bank_name"], "isin": row["isin"]}
            for row in rows
        ]


    def get_manual_bank_offer(self, offer_id: int) -> dict | None:
        """Return the manual quotation with offer_id as a dictionary, or None if it does not exist."""

        # Select only manual rows so automatic quotations cannot be edited through this API.
        row = self._fetch_one(
            "SELECT id, provider_key, bank_name, isin, payload FROM bank_offers WHERE id = ? AND provider_key = ?",
            (offer_id, _MANUAL_OFFER_SOURCE),
        )
        if row is None:
            return None

        # Return the normalized identity together with the complete saved payload.
        return {**json.loads(row["payload"]), "id": row["id"], "provider_key": row["provider_key"],
                "bank_name": row["bank_name"], "isin": row["isin"]}


    def _prepare_manual_offer(self, offer: dict) -> tuple[dict, str]:
        # Normalize the identity and exact price before acquiring a database write lock.
        data = {**offer, "bank_name": offer["bank_name"].strip(), "isin": offer["isin"].strip().upper()}
        if not data["bank_name"] or not data["isin"]:
            raise ValueError("Bank name and ISIN must not be empty.")
        data["purchase_price"] = str(parse_money(data["purchase_price"]))
        data.pop("id", None)
        data["provider_key"] = _MANUAL_OFFER_SOURCE

        # Preserve the remaining source fields exactly in a JSON-serializable payload.
        return data, json.dumps(data, ensure_ascii=False, allow_nan=False)


    def _check_manual_offer_unique(self, bank_name: str, isin: str, excluded_id: int | None = None) -> None:
        # Compare case-folded bank names inside the same write transaction as insertion or update.
        rows = self._fetch_all("SELECT id, bank_name, isin FROM bank_offers WHERE provider_key = ?",
                               (_MANUAL_OFFER_SOURCE,))
        if any(row["id"] != excluded_id and row["bank_name"].strip().casefold() == bank_name.casefold()
               and row["isin"].strip().upper() == isin for row in rows):
            raise DataIntegrityError("A manual offer already exists for this bank and ISIN.")


    def add_manual_bank_offer(self, offer: dict) -> dict:
        """Store a manual offer dictionary and return it with its ID; reject duplicate bank and ISIN pairs."""

        # Normalize and serialize the quotation before starting the write.
        data, serialized = self._prepare_manual_offer(offer)

        # Check identity and insert the quotation under one write lock.
        with self._write_scope():
            self._check_manual_offer_unique(data["bank_name"], data["isin"])
            row = self._insert_record("bank_offers", {
                "provider_key": _MANUAL_OFFER_SOURCE, "bank_name": data["bank_name"], "isin": data["isin"],
                "currency": data["currency"], "quote_date": data["quote_date"],
                "purchase_price": data["purchase_price"], "position": 0, "payload": serialized,
            })
            return self.get_manual_bank_offer(row["id"])


    def update_manual_bank_offer(self, offer_id: int, offer: dict) -> dict | None:
        """Replace manual offer_id with offer and return it, or None when no manual quotation exists."""

        # Prepare a complete replacement before locking storage.
        data, serialized = self._prepare_manual_offer(offer)

        # Check existence and uniqueness under the same write lock as the update.
        with self._write_scope():
            if self.get_manual_bank_offer(offer_id) is None:
                return None
            self._check_manual_offer_unique(data["bank_name"], data["isin"], offer_id)
            self._execute(
                "UPDATE bank_offers SET bank_name = ?, isin = ?, currency = ?, quote_date = ?, "
                "purchase_price = ?, payload = ? WHERE id = ? AND provider_key = ?",
                (data["bank_name"], data["isin"], data["currency"], data["quote_date"], data["purchase_price"],
                 serialized, offer_id, _MANUAL_OFFER_SOURCE),
            )
            return self.get_manual_bank_offer(offer_id)


    def delete_manual_bank_offer(self, offer_id: int) -> bool:
        """Delete the manual quotation with offer_id; return False if it is absent or automatic."""
        with self._write_scope():
            return self._execute("DELETE FROM bank_offers WHERE id = ? AND provider_key = ?",
                                 (offer_id, _MANUAL_OFFER_SOURCE)).rowcount > 0


    def clear_bank_offers(self) -> None:
        """Delete all saved quotations and source metadata together, leaving portfolio data unchanged."""

        # Remove every source and its metadata as one write, including successful empty snapshots.
        with self._write_scope():
            self._execute("DELETE FROM bank_offers")
            self._execute("DELETE FROM bank_offer_snapshots")


    def add_bank(self, name: str) -> dict:
        """Create or reuse a bank by its trimmed, case-insensitive name; return an id/name dictionary."""

        # Normalize the supplied name and reject empty input.
        name = name.strip()
        if not name:
            raise ValueError("Bank name must not be empty.")
        normalized_name = name.casefold()

        # Reuse a matching bank within the same write scope as any new insertion.
        with self._write_scope():
            existing = self._fetch_one("SELECT id, name FROM banks WHERE normalized_name = ?", (normalized_name,))
            if existing is not None:
                return existing

            # Persist the new bank and return its public representation.
            bank = self._insert_record("banks", {"name": name, "normalized_name": normalized_name})
            return self.get_bank(bank["id"])


    def get_bank(self, bank_id: int) -> dict | None:
        """Find a bank by ID and return its id/name dictionary, or None if no bank exists."""
        return self._fetch_one("SELECT id, name FROM banks WHERE id = ?", (bank_id,))


    def list_banks(self) -> list[dict]:
        """List all banks as id/name dictionaries ordered by ID."""
        return self._fetch_all("SELECT id, name FROM banks ORDER BY id")


    def delete_bank(self, bank_id: int) -> bool:
        """Delete an unreferenced bank by ID; return True if removed or False if absent."""
        with self._write_scope():
            return self._execute("DELETE FROM banks WHERE id = ?", (bank_id,)).rowcount > 0


    def add_issue(
        self, *, isin: str, nominal: str, currency: str, maturity_date: str, issue_date: str = "",
        nominal_rate: str = "", coupon_period: int | None = None, bond_type: str = "",
    ) -> dict:
        """Create an issue with exact nominal, ISO dates and optional source metadata; return its dictionary."""
        return self._insert_record("bond_issues", {
            "isin": isin.strip().upper(), "nominal": str(parse_money(nominal)), "currency": currency,
            "maturity_date": maturity_date, "issue_date": issue_date, "nominal_rate": nominal_rate,
            "coupon_period": coupon_period, "bond_type": bond_type,
        })


    def get_issue(self, issue_id: int) -> dict | None:
        """Find a shared issue by ID and return its dictionary, or None if absent."""
        return self._fetch_one("SELECT * FROM bond_issues WHERE id = ?", (issue_id,))


    def get_issue_by_isin(self, isin: str) -> dict | None:
        """Find a shared issue by trimmed ISIN and return its dictionary, or None if absent."""
        return self._fetch_one("SELECT * FROM bond_issues WHERE isin = ?", (isin.strip().upper(),))


    def list_issues(self) -> list[dict]:
        """List shared issue dictionaries ordered by ID, including issues without purchases."""
        return self._fetch_all("SELECT * FROM bond_issues ORDER BY id")


    def update_issue(
        self, issue_id: int, *, nominal: str, currency: str, maturity_date: str, issue_date: str,
        nominal_rate: str, coupon_period: int | None, bond_type: str, payments: list[dict],
    ) -> None:
        """Save metadata and the complete calendar for issue_id atomically, preserving its ISIN.

        Receive ISO dates and exact unit amounts in payments. Retain event IDs for matching
        kind/date pairs, update their amounts and remove omitted events. Referenced events
        cannot be removed. Purchase history validation belongs to the caller's transaction.
        """

        # Normalize exact amounts before changing any persisted fields.
        nominal = str(parse_money(nominal))
        payments = [{**event, "amount": str(parse_money(event["amount"]))} for event in payments]
        keys = {(event["kind"], event["planned_date"]) for event in payments}

        # Reconcile the calendar in place so existing confirmations keep their event identities.
        with self._write_scope():
            existing = {(event["kind"], event["planned_date"]): event
                        for event in self.list_scheduled_payments(issue_id)}
            self._execute(
                "UPDATE bond_issues SET nominal = ?, currency = ?, maturity_date = ?, issue_date = ?, "
                "nominal_rate = ?, coupon_period = ?, bond_type = ? WHERE id = ?",
                (nominal, currency, maturity_date, issue_date, nominal_rate, coupon_period, bond_type, issue_id),
            )
            for key, event in existing.items():
                if key not in keys:
                    self._execute("DELETE FROM scheduled_payments WHERE id = ?", (event["id"],))
            for event in payments:
                saved = existing.get((event["kind"], event["planned_date"]))
                if saved:
                    self._execute("UPDATE scheduled_payments SET amount = ? WHERE id = ?",
                                  (event["amount"], saved["id"]))
                else:
                    self.add_scheduled_payment(issue_id=issue_id, **event)


    def add_lot(self, *, issue_id: int, purchase_date: str, purchase_price: str, quantity: int, bank_id: int) -> dict:
        """Store issue ID, ISO purchase date, exact unit price, quantity and bank; return the lot with issue fields."""
        with self._write_scope():
            lot = self._insert_record("bond_lots", {
                "issue_id": issue_id, "purchase_date": purchase_date,
                "purchase_price": str(parse_money(purchase_price)), "quantity": quantity, "bank_id": bank_id,
            })
            return self.get_lot(lot["id"])


    def get_lot(self, lot_id: int) -> dict | None:
        """Find a purchase by lot ID and return its dictionary, or None if no lot exists."""
        return self._fetch_one(_LOT_SELECT + " WHERE l.id = ?", (lot_id,))


    def list_lots(self) -> list[dict]:
        """List all purchases as dictionaries ordered by lot ID."""
        return self._fetch_all(_LOT_SELECT + " ORDER BY l.id")


    def delete_lot(self, lot_id: int) -> bool:
        """Delete a lot's own history by ID, preserving its issue, calendar and bank; return whether it was removed."""
        with self._write_scope():
            return self._execute("DELETE FROM bond_lots WHERE id = ?", (lot_id,)).rowcount > 0


    def add_scheduled_payment(self, *, issue_id: int, kind: str, planned_date: str, amount: str) -> dict:
        """Schedule an ISO-dated event with its exact amount per bond; return the shared event dictionary."""

        # Validate the event's own amount before opening a write scope.
        parsed = parse_money(amount)
        if parsed < 0 or (kind == "redemption" and parsed == 0):
            raise ValueError("Event amount must be nonnegative and redemption must be positive.")

        # Keep unit amounts on calendar events rather than on the shared issue.
        return self._insert_record("scheduled_payments", {
            "issue_id": issue_id, "kind": kind, "planned_date": planned_date, "amount": str(parsed),
        })


    def list_scheduled_payments(self, issue_id: int | None = None) -> list[dict]:
        """List shared event dictionaries by ID, optionally restricted to issue_id; None selects all issues."""

        # Read the complete schedule when no issue filter is supplied.
        if issue_id is None:
            return self._fetch_all("SELECT * FROM scheduled_payments ORDER BY id")

        # Restrict the schedule to the requested shared issue.
        return self._fetch_all("SELECT * FROM scheduled_payments WHERE issue_id = ? ORDER BY id", (issue_id,))


    def add_actual_payment(self, *, lot_id: int, scheduled_payment_id: int, actual_date: str, amount: str) -> dict:
        """Confirm a lot/event pair with its ISO actual date and exact total amount; return the stored dictionary."""

        # Parse money before writing and resolve the purchase's shared issue.
        amount = str(parse_money(amount))
        with self._write_scope():
            lot = self.get_lot(lot_id)
            if lot is None:
                raise DataIntegrityError("The purchase does not exist.")

            # Composite foreign keys reject events belonging to another issue.
            return self._insert_record("actual_payments", {
                "lot_id": lot_id, "issue_id": lot["issue_id"], "scheduled_payment_id": scheduled_payment_id,
                "actual_date": actual_date, "amount": amount,
            })


    def list_actual_payments(self, lot_id: int | None = None) -> list[dict]:
        """List confirmations by ID, optionally filtered by lot_id; return dictionaries for all lots when None."""

        # Read all confirmations when no lot filter is supplied.
        if lot_id is None:
            return self._fetch_all("SELECT * FROM actual_payments ORDER BY id")

        # Restrict confirmations to the requested purchase without duplicating its shared calendar.
        return self._fetch_all("SELECT * FROM actual_payments WHERE lot_id = ? ORDER BY id", (lot_id,))


    def get_actual_payment(self, actual_id: int, *, lot_id: int) -> dict | None:
        """Return actual_id's receipt owned by lot_id, or None when absent or owned by another purchase."""
        return self._fetch_one("SELECT * FROM actual_payments WHERE id = ? AND lot_id = ?", (actual_id, lot_id))


    def update_actual_payment(self, actual_id: int, *, lot_id: int, actual_date: str, amount: str) -> dict | None:
        """Correct actual_id's ISO date and exact total within lot_id; return the receipt or None if not owned."""
        with self._write_scope():
            self._execute("UPDATE actual_payments SET actual_date = ?, amount = ? WHERE id = ? AND lot_id = ?",
                          (actual_date, str(parse_money(amount)), actual_id, lot_id))
            return self.get_actual_payment(actual_id, lot_id=lot_id)


    def delete_actual_payment(self, actual_id: int, *, lot_id: int) -> bool:
        """Delete actual_id only within lot_id; return False if the receipt is absent or belongs to another purchase."""
        with self._write_scope():
            cursor = self._execute("DELETE FROM actual_payments WHERE id = ? AND lot_id = ?", (actual_id, lot_id))
            return cursor.rowcount > 0


    def add_sale(self, *, lot_id: int, sale_date: str, sale_price: str, quantity: int) -> dict:
        """Record a lot's sale date, exact decimal unit price string, and quantity; return the sale dictionary."""
        return self._insert_record("sales", {
            "lot_id": lot_id, "sale_date": sale_date,
            "sale_price": str(parse_money(sale_price)), "quantity": quantity,
        })


    def list_sales(self, lot_id: int | None = None) -> list[dict]:
        """List sale dictionaries by ID, optionally filtered by lot_id; None selects all lots."""

        # Read every sale when no lot filter is supplied.
        if lot_id is None:
            return self._fetch_all("SELECT * FROM sales ORDER BY id")

        # Restrict the result to sales from the requested lot.
        return self._fetch_all("SELECT * FROM sales WHERE lot_id = ? ORDER BY id", (lot_id,))


    def delete_sale(self, sale_id: int, *, lot_id: int) -> bool:
        """Delete sale_id only when it belongs to lot_id; return True if removed or False if absent or foreign."""
        with self._write_scope():
            return self._execute("DELETE FROM sales WHERE id = ? AND lot_id = ?", (sale_id, lot_id)).rowcount > 0


    def update_lot(self, lot_id: int, *, purchase_date: str, purchase_price: str, quantity: int, bank_id: int) -> None:
        """Update the independent purchase fields for lot_id using an ISO date and exact unit price."""
        with self._write_scope():
            self._execute(
                "UPDATE bond_lots SET purchase_date = ?, purchase_price = ?, quantity = ?, bank_id = ? WHERE id = ?",
                (purchase_date, str(parse_money(purchase_price)), quantity, bank_id, lot_id),
            )


    def update_sale(self, sale_id: int, *, sale_date: str, sale_price: str, quantity: int) -> None:
        """Update sale_id with an ISO date, exact unit price and quantity."""
        with self._write_scope():
            self._execute("UPDATE sales SET sale_date = ?, sale_price = ?, quantity = ? WHERE id = ?",
                          (sale_date, str(parse_money(sale_price)), quantity, sale_id))
