# Wallet API

A small INR wallet API designed to run on Cloudflare Workers with D1. See the [design](docs/superpowers/specs/2026-12-02-wallet-api-design.md) and [implementation plan](docs/superpowers/plans/2026-12-02-wallet-api.md).

## Non-goals and trade-offs

- The public playground uses sample balances and accepts deposits without authentication. In a production wallet, a trusted payment-provider event would credit the account.
- Insufficient funds returns HTTP `409` because the current balance conflicts with the requested transfer. SQL checks the balance in the same transaction that moves the money. This keeps the decision and balance updates atomic.
- A replay with the original idempotency key models a retry after a response was lost. The expected result is the original receipt and a single balance change.
- Concurrent tests submit requests together and verify the resulting balances. D1 may serialize their execution. A single D1 database has one writer, and a transfer spanning databases would require explicit coordination.
- One follow-up would be an account history endpoint so clients can reconcile balances against recorded deposits and transfers.
