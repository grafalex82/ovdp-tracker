-- Frozen schema 3 for low-level migration tests; independent of the current application schema.
CREATE TABLE banks (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        normalized_name TEXT NOT NULL UNIQUE
    );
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
    );
CREATE TABLE bond_lots (
        id INTEGER PRIMARY KEY,
        issue_id INTEGER NOT NULL REFERENCES bond_issues(id) ON DELETE RESTRICT,
        purchase_date TEXT NOT NULL,
        purchase_price TEXT NOT NULL,
        quantity INTEGER NOT NULL
            CHECK (typeof(quantity) = 'integer' AND quantity > 0),
        bank_id INTEGER NOT NULL REFERENCES banks(id) ON DELETE RESTRICT,
        UNIQUE (id, issue_id)
    );
CREATE TABLE scheduled_payments (
        id INTEGER PRIMARY KEY,
        issue_id INTEGER NOT NULL REFERENCES bond_issues(id) ON DELETE RESTRICT,
        kind TEXT NOT NULL CHECK (kind IN ('coupon', 'redemption')),
        planned_date TEXT NOT NULL,
        amount TEXT NOT NULL,
        UNIQUE (issue_id, kind, planned_date),
        UNIQUE (id, issue_id)
    );
CREATE UNIQUE INDEX one_redemption_per_issue
        ON scheduled_payments(issue_id) WHERE kind = 'redemption';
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
    );
CREATE TABLE sales (
        id INTEGER PRIMARY KEY,
        lot_id INTEGER NOT NULL REFERENCES bond_lots(id) ON DELETE CASCADE,
        sale_date TEXT NOT NULL,
        sale_price TEXT NOT NULL,
        quantity INTEGER NOT NULL
            CHECK (typeof(quantity) = 'integer' AND quantity > 0)
    );
CREATE TRIGGER validate_event_insert BEFORE INSERT ON scheduled_payments
    WHEN EXISTS (
    SELECT 1 FROM bond_issues
    WHERE id = NEW.issue_id AND (
        (NEW.kind = 'redemption' AND NEW.planned_date != maturity_date)
        OR (NEW.kind = 'coupon' AND NEW.planned_date > maturity_date)
    )
)
    BEGIN
        SELECT RAISE(ABORT, 'Event date conflicts with issue maturity.');
    END;
CREATE TRIGGER validate_event_update BEFORE UPDATE ON scheduled_payments
    WHEN EXISTS (
    SELECT 1 FROM bond_issues
    WHERE id = NEW.issue_id AND (
        (NEW.kind = 'redemption' AND NEW.planned_date != maturity_date)
        OR (NEW.kind = 'coupon' AND NEW.planned_date > maturity_date)
    )
)
    BEGIN
        SELECT RAISE(ABORT, 'Event date conflicts with issue maturity.');
    END;
PRAGMA user_version = 3;
