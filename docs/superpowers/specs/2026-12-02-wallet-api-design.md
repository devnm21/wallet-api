# Wallet API design

## Scope

The wallet creates accounts, credits deposits, transfers funds, and reads balances. Each account starts at zero and has one immutable currency. The supported currency is INR, so a minor unit is one paisa. Currency conversion is deferred. Deposits credit demo balances, and transfers move equal amounts between two accounts of the same currency.

Persistence is part of the deployment design. The first optional feature after the core is safe retries for deposits and transfers. The concurrent-transfer test is also a stretch.

## Money and account identifiers

All amounts are exact integers in the currency's minor unit. The API uses a maximum of 9,007,199,254,740,991 minor units for amounts and balances, so JSON clients using standard JavaScript numbers can represent them exactly. An amount to move must be positive. A stored balance must be between zero and the maximum, inclusive. Account IDs are opaque, server-generated strings.

## HTTP API

| Method and path | JSON request fields | Success |
| --- | --- | --- |
| `POST /accounts` | `currency`, required and set to `INR` | `201` with `account_id`, `currency`, and `balance_minor` set to zero |
| `POST /accounts/{account_id}/deposits` | `amount_minor` | `200` with `account_id`, `currency`, and the resulting `balance_minor` |
| `POST /transfers` | `from_account_id`, `to_account_id`, `amount_minor` | `200` with `currency`, `from_balance_minor`, and `to_balance_minor` as of this transfer |
| `GET /accounts/{account_id}` | No body | `200` with `account_id`, `currency`, and the current `balance_minor` |

For example, a balance of `1025` with currency `INR` is ₹10.25. A transfer that spends the full source balance succeeds and brings that balance to zero.

Errors use a JSON envelope with `error.code` for callers and `error.message` for people.

| Status | Error codes |
| --- | --- |
| `400` | `invalid_request` for malformed requests, `invalid_amount` for invalid amounts, `unsupported_currency` for unsupported account currencies, and `same_account` for self-transfers |
| `404` | `account_not_found` when a required account is missing |
| `409` | `insufficient_funds` when a transfer would overdraw the sender and `balance_limit_exceeded` when a credit would exceed the maximum |
| `500` | `internal_error` for unexpected server failures |

## Application and storage

Flask handles HTTP requests within a Cloudflare Python Worker. Cloudflare D1 provides persistent SQLite-based storage. Local development uses the same Worker and a local D1 database through Wrangler. Local tests use an isolated database.

The `accounts` table stores the ID, currency, and integer balance. A database constraint enforces the balance range. The `transfers` table records each completed transfer with the source account, destination account, and amount.

A transfer inserts one record. A SQLite trigger validates account existence, currency equality, source funds, and the destination limit. The trigger then debits the source and credits the destination. If a check fails, the database rejects the insert and rolls back the statement. The Worker uses a D1 batch to insert the transfer and read both resulting balances in one transaction. Only a committed batch returns success. Deposits use a guarded balance update and check the account and balance limit in the same batch.

The concurrency guarantee belongs to the database transaction. Independent requests can arrive at the same time, and the balance checks execute against the state within each write transaction.

If safe retries are implemented, deposits and transfers accept an `Idempotency-Key` header. Store the normalized request and original success result in the same transaction as the balance updates. A matching replay returns that original result. A key reused for different request data returns `409` with `idempotency_conflict`.

[Flask on Cloudflare Workers](https://developers.cloudflare.com/workers/languages/python/packages/flask/) · [D1 batch transactions](https://developers.cloudflare.com/d1/worker-api/d1-database/#batch) · [Local D1 development](https://developers.cloudflare.com/d1/best-practices/local-development/)

## API reference and playground

Serve the OpenAPI contract at `/openapi.json` and Scalar at `/docs`. Document the request and response schemas, status codes, currency minor units, and error examples. Include a walkthrough that creates two demo accounts, deposits into one, makes a transfer, and reads both balances. Scalar sends try-it requests to the same origin as the docs. The live demo uses its own D1 database for sample balances.

[Scalar API Reference](https://scalar.com/products/api-references/getting-started)

## Verification and submission

Provide one documented command that applies local migrations and runs the Worker, and a separate documented test command. Run the required tests through HTTP against the local Worker. Each test creates and funds its own accounts.

1. Start balances at `1000` and `200`, transfer `300`, and verify success and final balances of `700` and `500`.
2. Start with the same balances, attempt to transfer `1001`, and verify `409 insufficient_funds` and final balances of `1000` and `200`.

For the concurrent-transfer test, submit two transfers of `700` from an account funded with `1000` to different recipients. Expect exactly one success, a source balance of `300`, and a combined balance of `1000`. For the retry stretch, check that a replay moves money once and a changed request with the same key is refused.

After local verification, provision the demo database, apply its migrations, and deploy the Worker on the configured Cloudflare account. Verify the live API and playground before documenting the live URL. Use the default Workers hostname unless a custom hostname is specified. Publish the repository publicly with the run and test commands, a short example, and one thing to improve. Keep local database state and credentials out of the repository.
