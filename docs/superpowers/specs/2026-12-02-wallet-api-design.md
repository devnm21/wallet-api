# Wallet API design

## Scope

The wallet creates accounts, credits deposits, transfers funds, and reads balances. Each account starts at zero and has one immutable currency. The supported currency is INR, so one minor unit is one paisa. Deposits credit sample balances. Transfers move equal amounts between two distinct accounts of the same currency. Currency conversion is deferred.

D1 provides persistence. Safe retries for deposits and transfers are the first optional feature. The additional test cases cover concurrent submissions, recovery, and reconciliation.

## Money and identifiers

Amounts and balances use integer minor units. The maximum is 2^53−1 (9,007,199,254,740,991). This is the largest integer that stays exact both in JavaScript JSON clients and at the D1 Worker binding, which passes SQLite integers through JavaScript numbers. Require a positive integer for an amount to move. In Python, use `type(amount) is int` so JSON booleans and floats such as `1.0` are rejected. A stored balance is between zero and the maximum, inclusive. Account, deposit, and transfer IDs are opaque and generated per request. [D1 type conversion](https://developers.cloudflare.com/d1/worker-api/#type-conversion)

## HTTP API

| Method and path | JSON request fields | Success |
| --- | --- | --- |
| `POST /accounts` | `currency` set to `INR` | `201` with `account_id`, `currency`, and `balance_minor` set to zero |
| `POST /accounts/{account_id}/deposits` | `amount_minor` | `201` with `deposit_id`, `account_id`, `currency`, and the resulting `balance_minor` |
| `POST /transfers` | `from_account_id`, `to_account_id`, `amount_minor` | `201` with `transfer_id`, `currency`, and the resulting `from_balance_minor` |
| `GET /accounts/{account_id}` | Empty | `200` with `account_id`, `currency`, and the current `balance_minor` |

Transfer receipts omit the recipient's balance. Tests read it through the account endpoint. In this unauthenticated demo, an account ID works as a bearer capability for reading its balance, and a production service would authorize reads by owner. An INR balance of `1025` is ₹10.25. A transfer can spend the sender's full balance.

Write requests require a UTF-8 JSON object with the listed fields. Bodies can be at most 16 KiB and nest up to 32 levels. A malformed or overly nested body, an unsuitable content type, duplicate properties, a missing or invalid non-money field, or an unexpected field returns `400 invalid_request`. Missing or invalid `amount_minor` returns `400 invalid_amount`.

| Status | Error codes |
| --- | --- |
| `400` | `invalid_request`, `invalid_amount`, `unsupported_currency`, `same_account`, and, with safe retries, `invalid_idempotency_key` |
| `404` | `not_found` for an unknown route, `account_not_found` for a missing account |
| `405` | `method_not_allowed` |
| `409` | `currency_mismatch`, `insufficient_funds`, `balance_limit_exceeded`, and, with safe retries, `idempotency_conflict` |
| `413` | `payload_too_large` |
| `500` | `internal_error` |

All errors use `error.code` and `error.message` in a JSON envelope. For `account_not_found`, include `error.details.field` with `account_id`, `from_account_id`, or `to_account_id`. Validate the request first. For a new transfer, check the source exists, then the recipient exists, currencies match, the source can cover the transfer, and the recipient can accept the credit. Insufficient funds and the balance limit are conflicts with current account state. The currency check protects the invariant if additional currencies are added later.

## Application and storage

Flask handles HTTP requests in a Cloudflare Python Worker. Wrangler runs the same Worker and D1 schema locally. Production reads use the primary D1 database, with read replication disabled, so a balance read after a successful write sees that write or a later committed update. [Flask on Workers](https://developers.cloudflare.com/workers/languages/python/packages/flask/) · [Local D1 development](https://developers.cloudflare.com/d1/best-practices/local-development/) · [D1 read replication](https://developers.cloudflare.com/d1/best-practices/read-replication/#primary-database-instance-vs-read-replicas)

Accounts hold the materialized balance. Each deposit and transfer writes a durable record with its ID, account IDs, amount, UTC creation time from SQLite, and the balance snapshots needed for receipts. For any account, its stored balance must equal its deposits plus incoming transfers minus outgoing transfers.

D1 accepts a fixed batch of SQL statements, so the balance checks run in SQL. A deposit trigger checks the account and credits it. A transfer trigger checks both accounts, debits the sender, and credits the recipient. For a credit, test `balance > max_amount - amount` before adding. An integer and range constraint backs up the checks. The insert, balance updates, and receipt snapshots commit together. A follow-up `SELECT` in the same batch reads the stored receipt after the trigger runs. If a statement fails, D1 rolls back the batch. [D1 transactions](https://developers.cloudflare.com/d1/worker-api/d1-database/#batch) · [SQLite RETURNING](https://www.sqlite.org/lang_returning.html#limitations_and_caveats)

## Safe retries

A timeout or dropped connection can hide a committed write. D1 can retry read-only queries, and the Worker leaves write retries to the client. If the optional retry feature ships, a client can safely resend a deposit or transfer with the same `Idempotency-Key` and the same request fields. Use a random UUID as the key. A supplied key must contain 1–255 printable ASCII characters. [D1 retry guidance](https://developers.cloudflare.com/d1/best-practices/retry-queries/#timeouts-aborts-and-idempotent-writes)

Each operation table has a unique nullable key. Insert with `ON CONFLICT(idempotency_key) DO NOTHING`, then read the stored row in the same batch. A matching row returns the same `201` and receipt fields, reconstructed from the durable row using the current response schema, with `Idempotent-Replayed: true`. Compare typed request fields, including the account IDs, so whitespace and JSON field order are irrelevant. A key reuse with a different request returns `409 idempotency_conflict`. Identical writes with distinct keys, or with the header omitted, are independent.

A key is reserved only by a successful write. An insufficient-funds refusal can therefore be retried with the same key after the account is funded. The key and money movement commit together, so there is no separate pending key state or lock expiry to manage. The public demo scopes keys by operation type. A production service would scope them to the authenticated caller and set a retention policy.

## API reference and playground

`GET /` redirects to `/docs`. Serve Scalar at `/docs` and the OpenAPI contract at `/openapi.json`. Include request and error examples and a walkthrough that creates two accounts, deposits funds, makes a transfer, and reads both balances. Requests from the playground use the same origin. The public demo uses its own D1 database and accepts sample deposits without authentication. [Scalar API Reference](https://scalar.com/products/api-references/getting-started)

## Verification and submission

Provide one documented command to migrate and start the local Worker and another to run the HTTP tests against isolated D1 state.

1. Start at A=1000 and B=200. Transfer 300, expect `201`, and read back A=700 and B=500.
2. Start with those same initial balances. Attempt 1001, expect `409 insufficient_funds`, and read back A=1000 and B=200.

Add table-driven validation, exact boundary, and reconciliation coverage. Concurrent submissions check the invariants regardless of execution order. With safe retries implemented, verify replay, conflict, concurrent duplicates, refusal and retry, and rollback of the money movement and key together.

After local verification, provision the demo D1 database and deploy the Worker on the configured Cloudflare account. Verify the live API and playground before documenting the Workers URL. Publish the repository with the run and test commands, examples, design trade-offs, and one improvement. The Wrangler binding UUID is configuration. Keep credentials and local database state out of Git.

## Trade-offs

This is an unauthenticated demo. A production deposit would come from a trusted payment-provider event, with the provider's event ID in a unique column. Providers deliver events at least once, so that constraint keeps a redelivered event from crediting twice. D1 uses one writer for this database, which keeps checks and writes in one transaction. Splitting accounts across databases would require explicit coordination for transfers spanning databases. An account history endpoint is a follow-up that can build on the recorded deposits and transfers.
