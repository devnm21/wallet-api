# Wallet API Implementation Plan

> For agentic workers, use the executing-plans skill for inline execution or the subagent-driven-development skill when delegation is requested.

**Goal** Build, test, and publish a small wallet with an interactive API reference and a Cloudflare Workers deployment.

**Architecture** Flask exposes four JSON endpoints through a Python Worker. D1 enforces the balance invariants and commits each transfer in one transaction. Wrangler runs the same service against local D1 for development and HTTP tests.

**Tech stack** Python 3.12 or later, Flask, uv, Pywrangler, Cloudflare D1, standard-library unittest, OpenAPI, and Scalar.

**Spec** [Wallet API design](../specs/2026-12-02-wallet-api-design.md).

## Global constraints

- The supported currency is INR, so a minor unit is one paisa.
- All amounts are exact integers in the currency's minor unit. The API uses a maximum of 9,007,199,254,740,991 minor units for amounts and balances.
- Each account starts at zero and has one immutable currency.
- Apply the debit, credit, and transfer record together. Return success after the database commits.
- Run core tests against an isolated local D1 database through HTTP.

## Task 1. Deliver the wallet and its two core tests

**Files** pyproject.toml and uv.lock for dependencies, wrangler.toml for bindings and assets configuration, migrations/0001_wallet.sql for the schema, src/worker.py for Flask routes, scripts/dev for local startup, scripts/test for local test orchestration, and tests/test_wallet.py for HTTP tests.

**Interfaces** The Worker exports the Flask app using the Cloudflare WSGI adapter. The binding is named DB and is accessed through the WSGI request environment. Route fields and statuses are defined in the design. Development and test scripts invoke the same Worker, with the test script supplying a temporary storage directory.

- [ ] Define the four routes with stub responses and add the HTTP tests. Use unittest with urllib.request for JSON requests. Decode JSON error bodies from urllib.error.HTTPError and assert response status alongside the body. Use these two methods with helpers that create and fund two unique INR accounts, submit a transfer, and read current balances.

~~~python
def test_successful_transfer(self):
    sender, recipient = self.fund_accounts(1000, 200)
    status, result = self.transfer(sender, recipient, 300)
    self.assertEqual(status, 200)
    self.assertEqual(result, {
        "currency": "INR", "from_balance_minor": 700, "to_balance_minor": 500,
    })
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

- [ ] Configure the local Worker with main set to src/worker.py, the python_workers compatibility flag, and a local D1 binding with a fixed local identifier. Declare Flask as an application dependency and workers-py and workers-runtime-sdk as development dependencies. The startup command applies migrations before serving. Both Pywrangler invocations take the same persistence path when the test script supplies one.

~~~sh
uv run pywrangler d1 migrations apply DB --local
uv run pywrangler dev
~~~

- [ ] Implement scripts/test with a temporary persistence directory and a loopback port. Apply the local migration to that directory, start the Worker with the same path, poll for an HTTP response with a bounded timeout, then run the suite. On exit, stop the Worker and remove the temporary directory. Run ./scripts/test and expect the wallet assertions to fail against the stub responses.

~~~sh
uv run python -m unittest discover -s tests -v
~~~

- [ ] Create the migration. Use SQL constraints for bounds and distinct source and destination IDs. Prefix known trigger error messages so the Flask route can recognize them while keeping raw database errors out of HTTP responses.

~~~sql
CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY NOT NULL,
    currency TEXT NOT NULL CHECK (currency = 'INR'),
    balance_minor INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(balance_minor) = 'integer'
               AND balance_minor BETWEEN 0 AND 9007199254740991)
);

CREATE TABLE transfers (
    transfer_id TEXT PRIMARY KEY NOT NULL,
    from_account_id TEXT NOT NULL REFERENCES accounts(account_id),
    to_account_id TEXT NOT NULL REFERENCES accounts(account_id),
    amount_minor INTEGER NOT NULL
        CHECK (typeof(amount_minor) = 'integer'
               AND amount_minor BETWEEN 1 AND 9007199254740991),
    CHECK (from_account_id <> to_account_id)
);

CREATE TRIGGER apply_transfer AFTER INSERT ON transfers
BEGIN
    SELECT RAISE(ABORT, 'wallet:account_not_found')
    WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE account_id = NEW.from_account_id)
       OR NOT EXISTS (SELECT 1 FROM accounts WHERE account_id = NEW.to_account_id);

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
END;
~~~

- [ ] Implement request parsing, the Flask routes, and error responses. Require a JSON object for writes. Validate required string fields and accept amounts only when type(amount) is int and the amount is within bounds. Generate IDs with uuid.uuid4().hex. For account creation, insert zero and return the created account. For a read, select by ID and return 404 if absent. Use the official Flask Worker example to bind D1 and bridge async database calls with run_sync. [Cloudflare Flask and D1 example](https://github.com/cloudflare/python-workers-examples/tree/main/flask-todo)

~~~python
from pyodide.ffi import run_sync
from workers import wsgi

def wallet_db():
    return request.environ["workers.env"].DB

Default = wsgi.entrypoint(app)
~~~

- [ ] Implement the deposit batch using the statements below in order. Use the updated row for the response. If the update returns zero rows, an empty first result means 404 and an existing account means 409 balance_limit_exceeded. Bind all parameters through the D1 API.

~~~sql
SELECT account_id FROM accounts WHERE account_id = ?;

UPDATE accounts
SET balance_minor = balance_minor + ?1
WHERE account_id = ?2 AND balance_minor <= 9007199254740991 - ?1
RETURNING account_id, currency, balance_minor;
~~~

- [ ] Implement the transfer batch using the statements below in order. Reject self-transfers during request validation. Build the success response by indexing the returned rows by account ID. Translate the known trigger errors to the paired status and code from the design. The currency guard is unreachable for supported INR accounts. Treat unexpected errors as 500 with a generic message and log the cause for diagnosis. If D1 reports a missing-account foreign-key constraint before the trigger runs, map it to account_not_found.

~~~sql
INSERT INTO transfers (transfer_id, from_account_id, to_account_id, amount_minor)
VALUES (?, ?, ?, ?);

SELECT account_id, currency, balance_minor FROM accounts WHERE account_id IN (?, ?);
~~~

- [ ] Run ./scripts/test until both tests pass. Smoke-check a missing account, a transfer of the full balance, an invalid or oversized amount, and the restart behavior. Commit the service, migration, commands, tests, and ignore rules for local state.

## Task 2. Deliver the interactive reference

**Files** public/docs.html, public/openapi.json, and wrangler.toml.

**Interfaces** The assets expose /docs and /openapi.json on the wallet origin. API examples and schemas use the contract implemented in Task 1.

- [ ] Serve public/ as Workers Static Assets. Declare the API paths with OpenAPI 3.1, examples for INR and exact integer minor units, and the shared error schema. Include the status and response examples from the design. Use a relative server URL of /.
- [ ] Render the spec with Scalar. Pin the reference bundle version when adding the page. Include the create, fund, transfer, and read workflow in the OpenAPI description so it appears with the endpoint reference.

~~~html
<div id="wallet-reference"></div>
<script>
  Scalar.createApiReference("#wallet-reference", { url: "/openapi.json" });
</script>
~~~

- [ ] Run ./scripts/dev, verify the OpenAPI JSON loads, and use the browser's interactive client to run the walkthrough and observe the insufficient funds response. Run ./scripts/test again and commit the reference.

## Task 3. Verify and publish

**Files** README.md, .gitignore, and Wrangler deployment configuration.

- [ ] Finish the core and playground before attempting the safe-retry stretch. For safe retries, use a scope keyed by operation and the client-supplied key, with a normalized payload and original response. Insert the key and perform the associated mutation in one D1 transaction. Test that replay after a later balance change still returns the first response and that a changed payload with the same key returns 409. Only document the idempotency header if the feature ships.
- [ ] Add the concurrency stretch if time permits. From the same balance of 1000, submit two transfers of 700 to different recipients using separate HTTP connections and verify one success, one refusal, and a combined balance of 1000.
- [ ] Use Wrangler to identify the configured Cloudflare account. Provision a dedicated D1 database for the demo and bind it in the deployment configuration. Apply the same migration used by the local Worker and deploy after tests pass.

~~~sh
uv run pywrangler whoami
uv run pywrangler d1 create wallet-api-demo
uv run pywrangler d1 migrations apply DB --remote
uv run pywrangler deploy
~~~

- [ ] Smoke-test all four operations and /docs at the returned Workers URL. Verify both balances after a refused transfer. Document the actual setup and run command, test command, sample requests, live docs link, and one improvement. If safe retries were deferred, describe them as the improvement. Otherwise describe what a per-account transaction history endpoint would add.
- [ ] Review tracked files and Git history for credentials, local or deployed data, and unrelated code. Publish the approved project as a public Git repository and verify that its README renders and the Workers URL is reachable.
