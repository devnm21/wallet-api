# Wallet API

A small INR wallet API for Cloudflare Workers and D1. It creates accounts, credits deposits, transfers funds, and reads balances. Money is represented in whole paise, so `1025` is ₹10.25.

[Live API playground](https://wallet-api.devu-nm21.workers.dev/docs) · [OpenAPI JSON](https://wallet-api.devu-nm21.workers.dev/openapi.json)

## Run locally

On macOS or Linux, run:

```sh
./scripts/dev
```

The script checks for Node.js 22.12+ with npm and uv 0.13.4+. If Node.js or npm is missing or outdated, it shows the download and asks before installing a pinned copy in `.wallet-tools/`. It bootstraps uv in the same directory when needed. If curl is missing, it offers the appropriate Homebrew, APT, or DNF install command when available.

For unattended setup, use `WALLET_INSTALL_PREREQS=1 ./scripts/dev` to approve the install steps. Once the tools are ready, the script installs the locked project dependencies, applies local D1 migrations, and starts the Worker. Subsequent runs reuse the tooling and environment.

Open [the local API playground](http://127.0.0.1:8787/docs) to try the four endpoints. The [local OpenAPI document](http://127.0.0.1:8787/openapi.json) includes request and response schemas.

```sh
./scripts/test
```

The tests run HTTP requests against the Worker and an isolated local D1 database. Run `STRESS=1 ./scripts/test` for the fault-injection and reconciliation checks.

## Example

Create two accounts using this command. Copy the returned IDs into `sender` and `recipient` for the next commands.

```sh
api=http://127.0.0.1:8787
curl -sS "$api/accounts" -H 'Content-Type: application/json' -d '{"currency":"INR"}'
```

```sh
curl -sS "$api/accounts/$sender/deposits" \
  -H 'Content-Type: application/json' -d '{"amount_minor":1000}'
curl -sS "$api/transfers" -H 'Content-Type: application/json' \
  -d "{\"from_account_id\":\"$sender\",\"to_account_id\":\"$recipient\",\"amount_minor\":300}"
curl -sS "$api/accounts/$sender"
curl -sS "$api/accounts/$recipient"
```

The balances should be 700 and 300 paise. A transfer of 701 paise from the same sender returns `409 insufficient_funds`.

See the [design](docs/superpowers/specs/2026-12-02-wallet-api-design.md) and [implementation plan](docs/superpowers/plans/2026-12-02-wallet-api.md) for the transaction and deployment details.

## Non-goals and trade-offs

- The public playground uses sample balances and accepts deposits without authentication. In a production wallet, a trusted payment-provider event would credit the account, and a unique provider event ID would stop a redelivered event from crediting it twice.
- Insufficient funds returns HTTP `409` because the current balance conflicts with the requested transfer. SQL checks the balance in the same transaction that moves the money. This keeps the decision and balance updates atomic.
- Deposits and transfers accept an optional `Idempotency-Key`. If a response is lost, retry with the original key and request to recover the receipt without moving the money twice.
- Concurrent tests submit requests together and verify the resulting balances. D1 may serialize their execution. A single D1 database has one writer, and a transfer spanning databases would require explicit coordination.
- One follow-up would be an account history endpoint so clients can reconcile balances against recorded deposits and transfers.
