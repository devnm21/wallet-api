-- Wallet schema. Amounts and balances are integer paise, capped at 2^53 - 1
-- (9007199254740991), the largest integer that stays exact in JavaScript and at the D1 binding.
-- The triggers hold the money rules, so every balance change happens inside the insert
-- that records it.

CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY NOT NULL,
    currency TEXT NOT NULL CHECK (currency = 'INR'),
    balance_minor INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(balance_minor) = 'integer' AND balance_minor BETWEEN 0 AND 9007199254740991)
);

CREATE TABLE deposits (
    deposit_id TEXT PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(account_id),
    amount_minor INTEGER NOT NULL
        CHECK (typeof(amount_minor) = 'integer' AND amount_minor BETWEEN 1 AND 9007199254740991),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    idempotency_key TEXT UNIQUE,
    balance_after INTEGER
);

CREATE TABLE transfers (
    transfer_id TEXT PRIMARY KEY NOT NULL,
    from_account_id TEXT NOT NULL REFERENCES accounts(account_id),
    to_account_id TEXT NOT NULL REFERENCES accounts(account_id),
    amount_minor INTEGER NOT NULL
        CHECK (typeof(amount_minor) = 'integer' AND amount_minor BETWEEN 1 AND 9007199254740991),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    idempotency_key TEXT UNIQUE,
    from_balance_after INTEGER,
    to_balance_after INTEGER,
    CHECK (from_account_id <> to_account_id)
);

CREATE INDEX deposits_by_account ON deposits (account_id);
CREATE INDEX transfers_by_source ON transfers (from_account_id);
CREATE INDEX transfers_by_recipient ON transfers (to_account_id);

-- Credit the account and store the resulting balance on the deposit as its receipt.
CREATE TRIGGER apply_deposit AFTER INSERT ON deposits
BEGIN
    SELECT RAISE(ABORT, 'wallet:missing_account')
    WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE account_id = NEW.account_id);

    -- Written as a subtraction so the check itself cannot overflow.
    SELECT RAISE(ABORT, 'wallet:balance_limit_exceeded')
    WHERE (SELECT balance_minor FROM accounts WHERE account_id = NEW.account_id)
        > 9007199254740991 - NEW.amount_minor;

    UPDATE accounts SET balance_minor = balance_minor + NEW.amount_minor
    WHERE account_id = NEW.account_id;

    UPDATE deposits SET balance_after =
        (SELECT balance_minor FROM accounts WHERE account_id = NEW.account_id)
    WHERE deposit_id = NEW.deposit_id;
END;

-- The order of the checks below is the API's error precedence.
CREATE TRIGGER apply_transfer AFTER INSERT ON transfers
BEGIN
    SELECT RAISE(ABORT, 'wallet:missing_source')
    WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE account_id = NEW.from_account_id);

    SELECT RAISE(ABORT, 'wallet:missing_recipient')
    WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE account_id = NEW.to_account_id);

    SELECT RAISE(ABORT, 'wallet:currency_mismatch')
    WHERE (SELECT currency FROM accounts WHERE account_id = NEW.from_account_id)
       <> (SELECT currency FROM accounts WHERE account_id = NEW.to_account_id);

    SELECT RAISE(ABORT, 'wallet:insufficient_funds')
    WHERE (SELECT balance_minor FROM accounts WHERE account_id = NEW.from_account_id)
        < NEW.amount_minor;

    SELECT RAISE(ABORT, 'wallet:balance_limit_exceeded')
    WHERE (SELECT balance_minor FROM accounts WHERE account_id = NEW.to_account_id)
        > 9007199254740991 - NEW.amount_minor;

    UPDATE accounts SET balance_minor = balance_minor - NEW.amount_minor
    WHERE account_id = NEW.from_account_id;

    UPDATE accounts SET balance_minor = balance_minor + NEW.amount_minor
    WHERE account_id = NEW.to_account_id;

    UPDATE transfers SET
        from_balance_after =
            (SELECT balance_minor FROM accounts WHERE account_id = NEW.from_account_id),
        to_balance_after =
            (SELECT balance_minor FROM accounts WHERE account_id = NEW.to_account_id)
    WHERE transfer_id = NEW.transfer_id;
END;
