# Wallet API Implementation Plan

> For agentic workers, use the executing-plans skill for inline execution or the subagent-driven-development skill when delegation is requested.

**Goal** Build, test, and publish an INR wallet with an interactive API reference and a Cloudflare Workers deployment.

**Architecture** Flask serves the HTTP API inside a Python Worker. D1 triggers enforce the money rules, and every successful deposit or transfer has a durable record. Local tests run the same Worker and migrations against isolated local D1.

**Tech stack** Python 3.12 or later, Flask, uv, Pywrangler, Cloudflare D1, standard-library unittest, OpenAPI, and Scalar.

**Spec** [Wallet API design](../specs/2026-12-02-wallet-api-design.md)

## Task 1. Verify the migration and implement the core

**Files** pyproject.toml, uv.lock, wrangler.toml, migrations/0001_wallet.sql, src/worker.py, scripts/dev, scripts/test, and tests/test_wallet.py.

- [ ] Configure wrangler.toml with main set to src/worker.py, the python_workers compatibility flag, D1 binding DB, and a fixed UUID for local development until the real database is provisioned. Enable [observability] with enabled = true. Keep the default asset not-found behavior so API misses reach Flask. Declare Flask as an application dependency and workers-py and workers-runtime-sdk as development dependencies.
- [ ] Put the schema below in migrations/0001_wallet.sql. Apply it to a temporary local D1 directory before writing routes. This checks that Wrangler can apply multi-statement trigger bodies through its migration loader. Query sqlite_schema and expect both triggers to exist. If loading fails, diagnose the migration path before proceeding.

~~~sh
export WALLET_D1_STATE="$(mktemp -d)"
uv run pywrangler d1 migrations apply DB --local --persist-to "$WALLET_D1_STATE"
uv run pywrangler d1 execute DB --local --persist-to "$WALLET_D1_STATE" --json \
  --command "SELECT name FROM sqlite_schema WHERE type = 'trigger' ORDER BY name"
~~~

~~~sql
CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY NOT NULL,
    currency TEXT NOT NULL CHECK (currency = 'INR'),
    balance_minor INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(balance_minor) = 'integer'
               AND balance_minor BETWEEN 0 AND 9007199254740991)
);

CREATE TABLE deposits (
    deposit_id TEXT PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(account_id),
    amount_minor INTEGER NOT NULL
        CHECK (typeof(amount_minor) = 'integer'
               AND amount_minor BETWEEN 1 AND 9007199254740991),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    idempotency_key TEXT UNIQUE,
    balance_after INTEGER
);

CREATE TABLE transfers (
    transfer_id TEXT PRIMARY KEY NOT NULL,
    from_account_id TEXT NOT NULL REFERENCES accounts(account_id),
    to_account_id TEXT NOT NULL REFERENCES accounts(account_id),
    amount_minor INTEGER NOT NULL
        CHECK (typeof(amount_minor) = 'integer'
               AND amount_minor BETWEEN 1 AND 9007199254740991),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    idempotency_key TEXT UNIQUE,
    from_balance_after INTEGER,
    to_balance_after INTEGER,
    CHECK (from_account_id <> to_account_id)
);

CREATE INDEX deposits_by_account ON deposits (account_id);
CREATE INDEX transfers_by_source ON transfers (from_account_id);
CREATE INDEX transfers_by_recipient ON transfers (to_account_id);

CREATE TRIGGER apply_deposit AFTER INSERT ON deposits
BEGIN
    SELECT RAISE(ABORT, 'wallet:missing_account')
    WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE account_id = NEW.account_id);

    SELECT RAISE(ABORT, 'wallet:balance_limit_exceeded')
    WHERE (SELECT balance_minor FROM accounts WHERE account_id = NEW.account_id)
        > 9007199254740991 - NEW.amount_minor;

    UPDATE accounts SET balance_minor = balance_minor + NEW.amount_minor
    WHERE account_id = NEW.account_id;

    UPDATE deposits SET balance_after =
        (SELECT balance_minor FROM accounts WHERE account_id = NEW.account_id)
    WHERE deposit_id = NEW.deposit_id;
END;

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
        from_balance_after = (SELECT balance_minor FROM accounts
                              WHERE account_id = NEW.from_account_id),
        to_balance_after = (SELECT balance_minor FROM accounts
                            WHERE account_id = NEW.to_account_id)
    WHERE transfer_id = NEW.transfer_id;
END;
~~~

- [ ] Implement scripts/dev to apply the migration and start the Worker with one command. For scripts/test, allocate a temporary D1 persistence directory and a loopback port. Pass the same directory to local migration and dev commands. Poll GET /accounts/00000000000000000000000000000000 until it returns 404 with account_not_found. This exercises both Flask and D1. Allow up to 60 seconds for startup and print the Worker log if readiness fails. On exit, stop the Worker and clean up the isolated directory. Run the suite with the local origin in WALLET_TEST_URL and its persistence directory in WALLET_D1_STATE.

~~~sh
uv run python -m unittest discover -s tests -v
~~~

- [ ] Write the two core HTTP tests. Use unittest and urllib.request, and parse non-2xx bodies from HTTPError. Each case starts with fresh accounts within the isolated suite database. Before adding write routes, run the suite against a Worker with the account lookup needed for readiness and confirm the first missing write route fails the suite.

~~~python
def test_successful_transfer(self):
    sender, recipient = self.fund_accounts(1000, 200)
    status, result = self.transfer(sender, recipient, 300)
    self.assertEqual(status, 201)
    self.assertTrue(result["transfer_id"])
    self.assertEqual(result["currency"], "INR")
    self.assertEqual(result["from_balance_minor"], 700)
    self.assertNotIn("to_balance_minor", result)
    self.assertEqual(self.balance(sender), 700)
    self.assertEqual(self.balance(recipient), 500)

def test_refused_transfer(self):
    sender, recipient = self.fund_accounts(1000, 200)
    status, result = self.transfer(sender, recipient, 1001)
    self.assertEqual(status, 409)
    self.assertEqual(result["error"]["code"], "insufficient_funds")
    self.assertEqual(self.balance(sender), 1000)
    self.assertEqual(self.balance(recipient), 200)
~~~

- [ ] Expose the Flask app with Default = wsgi.entrypoint(app). Access D1 through request.environ["workers.env"].DB and bridge D1 calls with pyodide.ffi.run_sync. Generate IDs with uuid.uuid4().hex and perform I/O inside request handlers because Python Workers snapshot top-level initialization. Serve account creation with 201 and account lookup with 200 or 404. Redirect GET / to /docs. [Flask Worker example](https://github.com/cloudflare/python-workers-examples/tree/main/flask-todo) · [Python Workers snapshots](https://developers.cloudflare.com/workers/languages/python/how-python-workers-work/)
- [ ] Require request.is_json and decode request.get_data() with json.loads and object_pairs_hook. Reject duplicate keys, nonstandard JSON constants, non-object bodies, and unexpected fields with 400 invalid_request. Check amount values with type(amount) is int and 1 <= amount <= 9007199254740991. Return 400 invalid_amount for a missing or invalid amount. Reject self-transfers before SQL. Register one Flask HTTPException handler for JSON route errors. Use the exception's response to preserve headers such as Allow for 405. [Flask error handlers](https://flask.palletsprojects.com/en/stable/errorhandling/)

~~~python
def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result

def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")
~~~

- [ ] For deposits and transfers, use a D1 batch containing the operation insert and a receipt lookup in that order. Pyodide passes Python None to JavaScript as undefined, and D1 rejects undefined with D1_TYPE_ERROR. Bind an absent key as an empty string and let NULLIF store SQL NULL. Valid keys are never empty. Use the stored balance snapshot to build the 201 receipt. Keep the follow-up SELECT because SQLite INSERT RETURNING emits values from before AFTER triggers. The transfer response includes the sender's snapshot. [SQLite RETURNING](https://www.sqlite.org/lang_returning.html#limitations_and_caveats)

~~~sql
INSERT INTO deposits (deposit_id, account_id, amount_minor, idempotency_key)
VALUES (?, ?, ?, NULLIF(?, ''))
ON CONFLICT(idempotency_key) DO NOTHING;

SELECT d.deposit_id, d.account_id, d.amount_minor, d.balance_after, a.currency
FROM deposits AS d JOIN accounts AS a ON a.account_id = d.account_id
WHERE d.deposit_id = ?1 OR d.idempotency_key = NULLIF(?2, '');
~~~

~~~sql
INSERT INTO transfers (transfer_id, from_account_id, to_account_id, amount_minor, idempotency_key)
VALUES (?, ?, ?, ?, NULLIF(?, ''))
ON CONFLICT(idempotency_key) DO NOTHING;

SELECT t.transfer_id, t.from_account_id, t.to_account_id, t.amount_minor,
       t.from_balance_after, a.currency
FROM transfers AS t JOIN accounts AS a ON a.account_id = t.from_account_id
WHERE t.transfer_id = ?1 OR t.idempotency_key = NULLIF(?2, '');
~~~

- [ ] Extract controlled storage codes with a bounded regex such as (?<![A-Za-z0-9_])wallet:([a-z_]+)\b and a strict whitelist. Map missing_account, missing_source, and missing_recipient to 404 account_not_found with error.details.field set to the respective request field. Map currency_mismatch, insufficient_funds, and balance_limit_exceeded to their 409 codes. If D1 reports a foreign-key violation first, check referenced IDs in one read and report the missing field in source-first order. Log unexpected failures and return 500 internal_error without sending raw database errors to clients.
- [ ] Run ./scripts/test. Add one table-driven subTest for invalid amounts (0, −1, 1.5, 1.0, numeric string, boolean, null, missing, and 2^53), malformed or duplicate-key JSON, a non-JSON content type, array bodies, missing or unsupported currency, unknown routes, and wrong methods. Check source and recipient misses, including missing recipient with insufficient funds, which returns 404 with field to_account_id. Verify a full-balance transfer ends at zero, a deposit above the cap returns 409, and exact near-cap balances decode as Python integers.
- [ ] Run the two-way overspend case, high fan-out, and the concurrent balance-cap case in the default suite. Release requests using a bounded threading.Barrier, give each request its own connection, and assert outcomes and final balances after both sets of writes finish. For the 20-way fan-out, start with 1000, send 100 to each empty recipient, and expect ten successes and ten insufficient-funds refusals. For the balance-cap race, send two concurrent credits of 5 to an account at the limit minus 5 and expect one success and one balance-limit refusal. Verify local D1 state survives a Worker restart. Commit the service and tests with a conventional commit.

## Task 2. Deliver the interactive reference

**Files** public/docs.html, public/openapi.json, and wrangler.toml.

- [ ] Serve public/ as Workers Static Assets with default not-found handling so unknown API routes reach Flask. Publish OpenAPI 3.1 at /openapi.json, using a relative server URL of /. Include write receipts, JSON errors, and a create, fund, transfer, and check-balances walkthrough. Document retry headers when the feature ships.
- [ ] Render Scalar at /docs, pin the reference bundle version, and use the same origin for interactive requests.

~~~html
<div id="wallet-reference"></div>
<script>
  Scalar.createApiReference("#wallet-reference", { url: "/openapi.json" });
</script>
~~~

- [ ] Start the Worker with ./scripts/dev. Confirm that / redirects to /docs, the OpenAPI document loads, and a browser user can execute the walkthrough and see an insufficient-funds response. Run ./scripts/test and commit the reference.

## Task 3. Add safe retries if time permits

**Files** src/worker.py, public/openapi.json, and tests/test_wallet.py.

- [ ] Accept an optional Idempotency-Key on deposits and transfers. Validate 1–255 printable ASCII characters and recommend random UUIDs. Pass the validated key to the existing batch. Use the generated attempt ID to distinguish an inserted row from a replay. On a replay, compare the relevant typed account IDs and amount with the stored data. For matching data, return the original 201 receipt from the row using the current schema and add Idempotent-Replayed: true. Otherwise return 409 idempotency_conflict. Failed writes roll back their key; the Worker sends each client write to D1 once.
- [ ] Add default tests for sequential replay and conflict, concurrent duplicates, and successful retry after a business refusal. Check that replay after another write still returns the original receipt. Confirm the successful request leaves one durable record and that a failed write leaves no key. Publish the documented behavior in the OpenAPI spec.

## Task 4. Verify and publish

**Files** README.md, .gitignore, and wrangler.toml.

- [ ] Verify local tests before deployment. Identify the configured Cloudflare account, provision a dedicated demo D1 database, and set its real UUID in the tracked Wrangler binding. Keep read replication disabled. Keep authentication tokens and local D1 data out of Git.

~~~sh
uv run pywrangler whoami
uv run pywrangler d1 create wallet-api-demo
uv run pywrangler d1 migrations apply DB --remote
uv run pywrangler deploy
~~~

- [ ] On the returned Workers URL, verify all four operations, the root redirect, the playground, and the refused transfer's JSON body and unaffected balances. Check that the remote trigger failure maps to the same API code as local D1. Use Workers observability to check request CPU time after deployment. Generate timestamps in SQL and use platform metrics for CPU measurement because Worker timers advance on I/O. [Workers timers](https://developers.cloudflare.com/workers/runtime-apis/performance/)
- [ ] Update the README with the actual run and test commands, examples, live URL, and follow-up improvement. Keep the explanation of sample deposits, 409, atomic SQL checks, response-loss retries, concurrency tests, and the single-writer design. Describe retries as a shipped feature only if implemented.
- [ ] Check tracked files and history for credentials, data, and unrelated code. Publish the feature branch to the public repository, open the PR against the README-only main branch, and verify the live docs URL.
