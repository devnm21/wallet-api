"""HTTP tests for the wallet Worker.

Run them with ./scripts/test, which starts the Worker against an isolated local D1
database and sets WALLET_TEST_URL and WALLET_D1_STATE. STRESS=1 adds the D1 fault,
seeded reference model, and reconciliation checks.
"""

import concurrent.futures
import functools
import json
import os
import random
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from email.message import Message
from typing import Any, NamedTuple

URL = os.environ.get("WALLET_TEST_URL", "")
if not URL:
    raise RuntimeError("Run the suite with ./scripts/test, which starts the Worker.")
STRESS = os.environ.get("STRESS") == "1"
M = 2**53 - 1  # The amount and balance limit.


class Response(NamedTuple):
    status: int
    body: Any
    headers: Message


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(
    path: str,
    raw: bytes | None = None,
    *,
    method: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Message, bytes]:
    """Send one request on a new connection, without following redirects."""
    req = urllib.request.Request(URL + path, data=raw, method=method, headers=headers or {})
    try:
        response = _opener.open(req, timeout=30)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        return response.status, response.headers, response.read()


def d1_sql(statement: str) -> list[dict[str, Any]]:
    """Run SQL against the suite's local D1 state through Wrangler."""
    command = ["uv", "run", "pywrangler", "d1", "execute", "DB", "--local"]
    command += ["--persist-to", os.environ["WALLET_D1_STATE"], "--json", "--command", statement]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)
    # Wrangler prints a banner before the JSON array.
    start = result.stdout.find("\n[")
    if start < 0:
        raise AssertionError(f"D1 did not return JSON: {result.stdout} {result.stderr}")
    return json.loads(result.stdout[start + 1 :])[0]["results"]


def tearDownModule() -> None:
    """With STRESS=1, recompute every balance from the durable deposit and transfer rows.

    This runs after all tests, so it covers the rows written by the whole suite.
    """
    if not STRESS:
        return
    rows = d1_sql(
        "SELECT 'account' AS kind, account_id AS a, NULL AS b, balance_minor AS amount"
        " FROM accounts"
        " UNION ALL SELECT 'deposit', account_id, NULL, amount_minor FROM deposits"
        " UNION ALL SELECT 'transfer', from_account_id, to_account_id, amount_minor"
        " FROM transfers"
    )
    balances = {row["a"]: row["amount"] for row in rows if row["kind"] == "account"}
    expected = dict.fromkeys(balances, 0)
    for row in rows:
        if row["kind"] == "deposit":
            expected[row["a"]] += row["amount"]
        elif row["kind"] == "transfer":
            expected[row["a"]] -= row["amount"]
            expected[row["b"]] += row["amount"]
    wrong = {a: (balances[a], expected[a]) for a in balances if balances[a] != expected[a]}
    if wrong:
        raise AssertionError(f"Stored and recomputed balances differ: {wrong}")
    if not all(type(amount) is int and 0 <= amount <= M for amount in balances.values()):
        raise AssertionError("A stored balance is outside [0, M] or not an integer")


class WalletClient(unittest.TestCase):
    """Request helpers shared by the test classes. It defines no tests itself."""

    def request(
        self,
        path: str,
        data: Any = None,
        *,
        method: str | None = None,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> Response:
        headers = dict(headers or {})
        if data is not None:
            raw = json.dumps(data).encode()
            headers.setdefault("Content-Type", "application/json")
        status, response_headers, content = http(path, raw, method=method, headers=headers)
        return Response(status, json.loads(content), response_headers)

    def create_account(self) -> str:
        response = self.request("/accounts", {"currency": "INR"})
        self.assertEqual(response.status, 201, response.body)
        self.assertEqual(response.body["balance_minor"], 0)
        return response.body["account_id"]

    def deposit(self, account: str, amount: Any, key: str | None = None) -> Response:
        return self.request(
            f"/accounts/{account}/deposits", {"amount_minor": amount}, headers=key_header(key)
        )

    def transfer(self, source: str, target: str, amount: Any, key: str | None = None) -> Response:
        data = {"from_account_id": source, "to_account_id": target, "amount_minor": amount}
        return self.request("/transfers", data, headers=key_header(key))

    def balance(self, account: str) -> int:
        response = self.request(f"/accounts/{account}")
        self.assertEqual(response.status, 200, response.body)
        self.assertIs(type(response.body["balance_minor"]), int)
        return response.body["balance_minor"]

    def fund_accounts(self, *amounts: int) -> list[str]:
        accounts = [self.create_account() for _ in amounts]
        for account, amount in zip(accounts, amounts, strict=True):
            if amount:
                response = self.deposit(account, amount)
                self.assertEqual(response.status, 201, response.body)
        return accounts

    def assert_error(
        self, response: Response, status: int, code: str, field: str | None = None
    ) -> None:
        self.assertEqual(response.status, status, response.body)
        self.assertEqual(response.body["error"]["code"], code)
        self.assertTrue(response.body["error"]["message"])
        if field:
            self.assertEqual(response.body["error"]["details"]["field"], field)

    def assert_replay(self, replay: Response, original: Response) -> None:
        self.assertEqual(original.status, 201, original.body)
        self.assertEqual((replay.status, replay.body), (original.status, original.body))
        self.assertEqual(replay.headers.get("Idempotent-Replayed"), "true")

    def run_together(self, calls: list[Callable[[], Response]]) -> list[Response]:
        """Release every call at once, each on its own thread and connection."""
        barrier = threading.Barrier(len(calls), timeout=30)

        def run(call: Callable[[], Response]) -> Response:
            barrier.wait()
            return call()

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(calls)) as pool:
            futures = [pool.submit(run, call) for call in calls]
            return [future.result(timeout=60) for future in futures]


def key_header(key: str | None) -> dict[str, str]:
    return {} if key is None else {"Idempotency-Key": key}


class WalletTests(WalletClient):
    def test_successful_transfer(self) -> None:
        a, b = self.fund_accounts(1000, 200)
        response = self.transfer(a, b, 300)
        self.assertEqual(response.status, 201, response.body)
        self.assertTrue(response.body["transfer_id"])
        self.assertEqual(response.body["currency"], "INR")
        self.assertEqual(response.body["from_balance_minor"], 700)
        self.assertNotIn("to_balance_minor", response.body)
        self.assertEqual((self.balance(a), self.balance(b)), (700, 500))

    def test_refused_transfer(self) -> None:
        a, b = self.fund_accounts(1000, 200)
        self.assert_error(self.transfer(a, b, 1001), 409, "insufficient_funds")
        self.assertEqual((self.balance(a), self.balance(b)), (1000, 200))

    def test_invalid_amounts_are_rejected(self) -> None:
        (a,) = self.fund_accounts(10)
        for amount in [0, -1, 1.5, 1.0, "1", True, None, M + 1]:
            with self.subTest(amount=amount):
                self.assert_error(self.deposit(a, amount), 400, "invalid_amount")
        self.assert_error(self.request(f"/accounts/{a}/deposits", {}), 400, "invalid_amount")
        self.assertEqual(self.balance(a), 10)

    def test_malformed_bodies_are_rejected(self) -> None:
        (a,) = self.fund_accounts(10)
        cases = [
            (b"{", "application/json"),
            (b'{"amount_minor":1,"amount_minor":2}', "application/json"),
            (b'{"amount_minor":NaN}', "application/json"),
            (b"[]", "application/json"),
            (b'{"amount_minor":1}', "text/plain"),
        ]
        for raw, content_type in cases:
            with self.subTest(raw=raw[:40], content_type=content_type):
                response = self.request(
                    f"/accounts/{a}/deposits", raw=raw, headers={"Content-Type": content_type}
                )
                self.assert_error(response, 400, "invalid_request")
        response = self.request(f"/accounts/{a}/deposits", {"amount_minor": 1, "extra": 1})
        self.assert_error(response, 400, "invalid_request")
        self.assertEqual(self.balance(a), 10)

    def test_invalid_fields_are_rejected(self) -> None:
        (a,) = self.fund_accounts(10)
        self.assert_error(self.request("/accounts", {}), 400, "invalid_request")
        self.assert_error(self.request("/accounts", {"currency": 5}), 400, "invalid_request")
        response = self.request("/accounts", {"currency": "inr"})
        self.assert_error(response, 400, "unsupported_currency")
        self.assert_error(self.transfer(a, a, 1), 400, "same_account")
        self.assertEqual(self.balance(a), 10)

    def test_json_depth_is_limited_before_decoding(self) -> None:
        account = self.create_account()
        value = 0
        for _ in range(31):
            value = [value]
        self.assert_error(self.deposit(account, value), 400, "invalid_amount")
        self.assert_error(self.deposit(account, [value]), 400, "invalid_request")
        self.assert_error(
            self.request("/accounts", {"currency": 'quoted" \\' + "[{" * 40}),
            400,
            "unsupported_currency",
        )
        self.assertEqual(self.deposit(account, 1).status, 201)
        self.assertEqual(self.balance(account), 1)

    def test_json_body_size_limit(self) -> None:
        headers = {"Content-Type": "application/json"}
        body = b'{"currency":"INR"}'.ljust(16 * 1024)
        self.assertEqual(self.request("/accounts", raw=body, headers=headers).status, 201)
        self.assert_error(
            self.request("/accounts", raw=body + b" ", headers=headers), 413, "payload_too_large"
        )

    def test_routes_return_json_errors(self) -> None:
        (a,) = self.fund_accounts(0)
        self.assert_error(self.request("/unknown-wallet-route"), 404, "not_found")
        response = self.request(f"/accounts/{a}", method="DELETE")
        self.assert_error(response, 405, "method_not_allowed")
        self.assertIn("GET", response.headers["Allow"])
        response = self.request(f"/accounts/{uuid.uuid4().hex}")
        self.assert_error(response, 404, "account_not_found", "account_id")

    def test_docs_are_served(self) -> None:
        status, headers, _ = http("/")
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].endswith("/docs"))
        status, _, content = http("/docs")
        self.assertEqual(status, 200)
        self.assertIn(b"/openapi.json", content)
        status, _, content = http("/openapi.json")
        self.assertEqual(status, 200)
        self.assertIn("/transfers", json.loads(content)["paths"])

    def test_missing_accounts_report_the_field(self) -> None:
        a, b = self.fund_accounts(0, 0)
        missing, other_missing = uuid.uuid4().hex, uuid.uuid4().hex
        response = self.transfer(missing, b, 1)
        self.assert_error(response, 404, "account_not_found", "from_account_id")
        # The recipient check runs before the funds check.
        response = self.transfer(a, missing, 1)
        self.assert_error(response, 404, "account_not_found", "to_account_id")
        response = self.transfer(missing, other_missing, 1)
        self.assert_error(response, 404, "account_not_found", "from_account_id")
        response = self.deposit(missing, 1)
        self.assert_error(response, 404, "account_not_found", "account_id")

    def test_balance_boundaries(self) -> None:
        a, b, c = self.fund_accounts(1, 0, 0)
        self.assertEqual(self.transfer(a, b, 1).status, 201)
        self.assertEqual((self.balance(a), self.balance(b)), (0, 1))
        self.assertEqual(self.deposit(c, M - 1).status, 201)
        self.assertEqual(self.balance(c), M - 1)
        self.assertEqual(self.deposit(c, 1).status, 201)
        self.assertEqual(self.balance(c), M)
        self.assert_error(self.deposit(c, 1), 409, "balance_limit_exceeded")
        self.assertEqual(self.balance(c), M)

    def test_concurrent_overspend_is_refused(self) -> None:
        for count, amount, successes in [(2, 700, 1), (20, 100, 10)]:
            with self.subTest(count=count, amount=amount):
                a, *recipients = self.fund_accounts(1000, *([0] * count))
                calls = [functools.partial(self.transfer, a, b, amount) for b in recipients]
                results = self.run_together(calls)
                succeeded = [r for r in results if r.status == 201]
                self.assertEqual(len(succeeded), successes, results)
                for result in results:
                    if result.status != 201:
                        self.assert_error(result, 409, "insufficient_funds")
                self.assertEqual(len({r.body["transfer_id"] for r in succeeded}), successes)
                balances = sorted(self.balance(b) for b in recipients)
                self.assertEqual(balances, [0] * (count - successes) + [amount] * successes)
                self.assertEqual(self.balance(a), 1000 - amount * successes)

    def test_concurrent_credits_respect_the_cap(self) -> None:
        c, a, b = self.fund_accounts(M - 5, 5, 5)
        results = self.run_together(
            [lambda: self.transfer(a, c, 5), lambda: self.transfer(b, c, 5)]
        )
        self.assertEqual(sum(r.status == 201 for r in results), 1, results)
        for result in results:
            if result.status != 201:
                self.assert_error(result, 409, "balance_limit_exceeded")
        self.assertEqual(self.balance(c), M)
        self.assertEqual(sorted([self.balance(a), self.balance(b)]), [0, 5])

    def test_transfer_replay_and_conflict(self) -> None:
        a, b, c = self.fund_accounts(1000, 200, 0)
        key = uuid.uuid4().hex
        original = self.transfer(a, b, 300, key)
        self.assertEqual(self.deposit(a, 50).status, 201)
        # Different property order, same request: the receipt still shows 700.
        data = {"amount_minor": 300, "to_account_id": b, "from_account_id": a}
        replay = self.request("/transfers", data, headers=key_header(key))
        self.assert_replay(replay, original)
        self.assertEqual(replay.body["from_balance_minor"], 700)
        self.assert_error(self.transfer(a, b, 301, key), 409, "idempotency_conflict")
        self.assert_error(self.transfer(a, c, 300, key), 409, "idempotency_conflict")
        self.assertEqual((self.balance(a), self.balance(b), self.balance(c)), (750, 500, 0))

    def test_deposit_replay_and_conflict(self) -> None:
        a, b = self.fund_accounts(0, 0)
        key = uuid.uuid4().hex
        original = self.deposit(a, 100, key)
        self.assert_replay(self.deposit(a, 100, key), original)
        self.assert_error(self.deposit(b, 100, key), 409, "idempotency_conflict")
        self.assertEqual((self.balance(a), self.balance(b)), (100, 0))

    def test_invalid_idempotency_keys_are_rejected(self) -> None:
        a, b = self.fund_accounts(10, 0)
        for key in ["", "x" * 256, "x\ty"]:
            with self.subTest(key=key[:10]):
                self.assert_error(self.deposit(a, 1, key), 400, "invalid_idempotency_key")
                self.assert_error(self.transfer(a, b, 1, key), 400, "invalid_idempotency_key")
        self.assertEqual((self.balance(a), self.balance(b)), (10, 0))

    def test_concurrent_duplicates_apply_once(self) -> None:
        a, b = self.fund_accounts(800, 0)
        transfer_key, deposit_key = uuid.uuid4().hex, uuid.uuid4().hex
        for call in [
            lambda: self.transfer(a, b, 100, transfer_key),
            lambda: self.deposit(b, 100, deposit_key),
        ]:
            results = self.run_together([call] * 8)
            for result in results:
                self.assertEqual(result.status, 201, result.body)
                self.assertEqual(result.body, results[0].body)
            replays = sum(r.headers.get("Idempotent-Replayed") == "true" for r in results)
            self.assertEqual(replays, 7)
        self.assertEqual((self.balance(a), self.balance(b)), (700, 200))

    def test_refused_write_does_not_reserve_key(self) -> None:
        a, b = self.fund_accounts(200, 0)
        key = uuid.uuid4().hex
        self.assert_error(self.transfer(a, b, 300, key), 409, "insufficient_funds")
        self.assertEqual(self.deposit(a, 100).status, 201)
        first = self.transfer(a, b, 300, key)
        self.assert_replay(self.transfer(a, b, 300, key), first)
        self.assertEqual((self.balance(a), self.balance(b)), (0, 300))


@unittest.skipUnless(STRESS, "set STRESS=1 for D1 fault and reconciliation checks")
class D1StressTests(WalletClient):
    def test_seeded_reference_model(self) -> None:
        seed = 20261202
        rng = random.Random(seed)
        accounts = self.fund_accounts(*([0] * 20))
        balances = dict.fromkeys(accounts, 0)
        saved: list[tuple[str, int, str, Response]] = []
        for step in range(500):
            with self.subTest(seed=seed, step=step):
                action = rng.randrange(5)
                account = rng.choice(accounts)
                amount = rng.randint(1, 100)
                if action == 0:
                    key = uuid.uuid4().hex
                    result = self.deposit(account, amount, key)
                    self.assertEqual(result.status, 201, result.body)
                    balances[account] += amount
                    saved.append((account, amount, key, result))
                elif action == 1 and saved:
                    account, amount, key, original = rng.choice(saved)
                    self.assert_replay(self.deposit(account, amount, key), original)
                elif action == 2 and saved:
                    account, amount, key, _ = rng.choice(saved)
                    result = self.deposit(account, amount + 1, key)
                    self.assert_error(result, 409, "idempotency_conflict")
                elif action == 3:
                    target = rng.choice([other for other in accounts if other != account])
                    result = self.transfer(account, target, amount)
                    if balances[account] >= amount:
                        self.assertEqual(result.status, 201, result.body)
                        balances[account] -= amount
                        balances[target] += amount
                    else:
                        self.assert_error(result, 409, "insufficient_funds")
                else:
                    self.assert_error(self.deposit(account, 0), 400, "invalid_amount")
        actual = {account: self.balance(account) for account in accounts}
        self.assertEqual(actual, balances, f"seed={seed}")

    def test_fault_rolls_back_balances_record_and_key(self) -> None:
        a, b = self.fund_accounts(300, 0)
        self.assertRegex(b, r"^[0-9a-f]{32}$")  # Safe to interpolate into fixture SQL.
        key = uuid.uuid4().hex
        d1_sql(
            "CREATE TRIGGER stress_reject_credit BEFORE UPDATE OF balance_minor ON accounts"
            f" WHEN OLD.account_id = '{b}' AND NEW.balance_minor > OLD.balance_minor"
            " BEGIN SELECT RAISE(ABORT, 'stress:credit_failure'); END;"
        )
        try:
            self.assert_error(self.transfer(a, b, 100, key), 500, "internal_error")
            self.assertEqual((self.balance(a), self.balance(b)), (300, 0))
            stored = d1_sql(f"SELECT transfer_id FROM transfers WHERE idempotency_key = '{key}'")
            self.assertEqual(stored, [])
        finally:
            d1_sql("DROP TRIGGER stress_reject_credit")
        first = self.transfer(a, b, 100, key)
        self.assert_replay(self.transfer(a, b, 100, key), first)
        self.assertEqual((self.balance(a), self.balance(b)), (200, 100))
        stored = d1_sql(f"SELECT transfer_id FROM transfers WHERE idempotency_key = '{key}'")
        self.assertEqual(len(stored), 1)
