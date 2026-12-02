import concurrent.futures
import json
import os
import threading
import unittest
import urllib.error
import urllib.request
import uuid

URL = os.environ['WALLET_TEST_URL']
M = 9007199254740991


class WalletTests(unittest.TestCase):
    def request(self, path, data=None, *, method=None, headers=None, raw=None):
        headers = dict(headers or {})
        if data is not None:
            raw = json.dumps(data).encode()
            headers.setdefault('Content-Type', 'application/json')
        req = urllib.request.Request(URL + path, data=raw, method=method, headers=headers)
        try:
            response = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.loads(response.read()), response.headers

    def account(self):
        status, body, _ = self.request('/accounts', {'currency': 'INR'})
        self.assertEqual(status, 201, body)
        self.assertEqual(body['balance_minor'], 0)
        return body['account_id']

    def deposit(self, account, amount, key=None):
        return self.request(f'/accounts/{account}/deposits', {'amount_minor': amount}, headers={'Idempotency-Key': key} if key is not None else {})

    def transfer(self, source, target, amount, key=None):
        return self.request('/transfers', {'from_account_id': source, 'to_account_id': target, 'amount_minor': amount}, headers={'Idempotency-Key': key} if key is not None else {})

    def balance(self, account):
        status, body, _ = self.request(f'/accounts/{account}')
        self.assertEqual(status, 200, body)
        self.assertIs(type(body['balance_minor']), int)
        return body['balance_minor']

    def fund_accounts(self, *amounts):
        ids = [self.account() for _ in amounts]
        for account, amount in zip(ids, amounts):
            if amount:
                status, body, _ = self.deposit(account, amount)
                self.assertEqual(status, 201, body)
        return ids

    def error(self, response, status, code, field=None):
        actual, body, _ = response
        self.assertEqual(actual, status, body)
        self.assertEqual(body['error']['code'], code)
        self.assertTrue(body['error']['message'])
        if field:
            self.assertEqual(body['error']['details']['field'], field)

    def concurrent(self, calls):
        barrier = threading.Barrier(len(calls), timeout=30)
        def run(call):
            barrier.wait()
            return call()
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(calls)) as pool:
            futures = [pool.submit(run, call) for call in calls]
            return [f.result(timeout=60) for f in futures]

    def test_01_successful_transfer(self):
        a, b = self.fund_accounts(1000, 200)
        status, body, _ = self.transfer(a, b, 300)
        self.assertEqual(status, 201, body)
        self.assertTrue(body['transfer_id'])
        self.assertEqual(body['currency'], 'INR')
        self.assertEqual(body['from_balance_minor'], 700)
        self.assertNotIn('to_balance_minor', body)
        self.assertEqual((self.balance(a), self.balance(b)), (700, 500))

    def test_02_refused_transfer(self):
        a, b = self.fund_accounts(1000, 200)
        self.error(self.transfer(a, b, 1001), 409, 'insufficient_funds')
        self.assertEqual((self.balance(a), self.balance(b)), (1000, 200))

    def test_validation_and_routing(self):
        a, b = self.fund_accounts(10, 0)
        for value in [0, -1, 1.5, 1.0, '1', True, None, M + 1]:
            with self.subTest(value=value):
                self.error(self.deposit(a, value), 400, 'invalid_amount')
        self.error(self.request(f'/accounts/{a}/deposits', {}), 400, 'invalid_amount')
        for raw, content_type in [(b'{', 'application/json'), (b'{"amount_minor":1,"amount_minor":2}', 'application/json'), (b'[]', 'application/json'), (b'{"amount_minor":1}', 'text/plain')]:
            with self.subTest(raw=raw, content_type=content_type):
                self.error(self.request(f'/accounts/{a}/deposits', raw=raw, headers={'Content-Type': content_type}), 400, 'invalid_request')
        self.error(self.request(f'/accounts/{a}/deposits', {'amount_minor': 1, 'extra': 1}), 400, 'invalid_request')
        self.error(self.request('/accounts', {}), 400, 'invalid_request')
        self.error(self.request('/accounts', {'currency': 'inr'}), 400, 'unsupported_currency')
        self.error(self.transfer(a, a, 1), 400, 'same_account')
        self.error(self.request('/unknown-wallet-route'), 404, 'not_found')
        result = self.request(f'/accounts/{a}', method='DELETE')
        self.error(result, 405, 'method_not_allowed')
        self.assertIn('GET', result[2]['Allow'])
        self.assertEqual((self.balance(a), self.balance(b)), (10, 0))

    def test_missing_account_priority(self):
        a, b = self.fund_accounts(0, 0)
        missing, missing2 = uuid.uuid4().hex, uuid.uuid4().hex
        self.error(self.transfer(missing, b, 1), 404, 'account_not_found', 'from_account_id')
        self.error(self.transfer(a, missing, 1), 404, 'account_not_found', 'to_account_id')
        self.error(self.transfer(missing, missing2, 1), 404, 'account_not_found', 'from_account_id')
        self.error(self.deposit(missing, 1), 404, 'account_not_found', 'account_id')

    def test_boundaries(self):
        a, b, c = self.fund_accounts(1, 0, 0)
        self.assertEqual(self.transfer(a, b, 1)[0], 201)
        self.assertEqual((self.balance(a), self.balance(b)), (0, 1))
        self.assertEqual(self.deposit(c, M - 1)[0], 201)
        self.assertEqual(self.balance(c), M - 1)
        self.assertEqual(self.deposit(c, 1)[0], 201)
        self.assertEqual(self.balance(c), M)
        self.error(self.deposit(c, 1), 409, 'balance_limit_exceeded')
        self.assertEqual(self.balance(c), M)

    def test_competing_withdrawals_and_fanout(self):
        for count, amount, successes in [(2, 700, 1), (20, 100, 10)]:
            with self.subTest(count=count):
                a, *recipients = self.fund_accounts(1000, *([0] * count))
                results = self.concurrent([lambda b=b: self.transfer(a, b, amount) for b in recipients])
                self.assertEqual(sum(r[0] == 201 for r in results), successes, results)
                for result in results:
                    if result[0] != 201: self.error(result, 409, 'insufficient_funds')
                balances = [self.balance(b) for b in recipients]
                self.assertEqual(sum(balances), amount * successes)
                self.assertEqual(sorted(balances), sorted([amount] * successes + [0] * (count-successes)))
                self.assertEqual(self.balance(a), 1000 - amount * successes)
                self.assertEqual(len({r[1]['transfer_id'] for r in results if r[0] == 201}), successes)

    def test_concurrent_cap(self):
        c, a, b = self.fund_accounts(M - 5, 5, 5)
        results = self.concurrent([lambda: self.transfer(a, c, 5), lambda: self.transfer(b, c, 5)])
        self.assertEqual(sum(r[0] == 201 for r in results), 1, results)
        for result in results:
            if result[0] != 201: self.error(result, 409, 'balance_limit_exceeded')
        self.assertEqual(self.balance(c), M)
        self.assertEqual(sorted([self.balance(a), self.balance(b)]), [0, 5])

    def test_replays_and_conflicts(self):
        a, b, c = self.fund_accounts(1000, 200, 0)
        key = uuid.uuid4().hex
        original = self.transfer(a, b, 300, key)
        self.assertEqual(original[0], 201, original)
        self.assertEqual(self.deposit(a, 50)[0], 201)
        replay = self.request('/transfers', {'amount_minor': 300, 'to_account_id': b, 'from_account_id': a}, headers={'Idempotency-Key': key})
        self.assertEqual(replay[:2], original[:2])
        self.assertEqual(replay[2].get('Idempotent-Replayed'), 'true')
        self.error(self.transfer(a, b, 301, key), 409, 'idempotency_conflict')
        self.error(self.transfer(a, c, 300, key), 409, 'idempotency_conflict')
        self.assertEqual((self.balance(a), self.balance(b), self.balance(c)), (750, 500, 0))
        key = uuid.uuid4().hex
        original = self.deposit(c, 100, key)
        replay = self.deposit(c, 100, key)
        self.assertEqual(original[0], 201, original)
        self.assertEqual(replay[:2], original[:2])
        self.assertEqual(replay[2].get('Idempotent-Replayed'), 'true')
        self.error(self.deposit(b, 100, key), 409, 'idempotency_conflict')
        self.assertEqual(self.balance(c), 100)
        for invalid in ['', 'x' * 256, 'x\ty']:
            with self.subTest(key=invalid):
                self.error(self.deposit(c, 1, invalid), 400, 'invalid_idempotency_key')
                self.error(self.transfer(a, b, 1, invalid), 400, 'invalid_idempotency_key')

    def test_concurrent_duplicate_retries(self):
        a, b = self.fund_accounts(800, 0)
        for operation in ('transfer', 'deposit'):
            key = uuid.uuid4().hex
            call = (lambda: self.transfer(a, b, 100, key)) if operation == 'transfer' else (lambda: self.deposit(b, 100, key))
            results = self.concurrent([call] * 8)
            for result in results:
                self.assertEqual(result[:2], results[0][:2])
                self.assertEqual(result[0], 201, result)
            self.assertEqual(sum(r[2].get('Idempotent-Replayed') == 'true' for r in results), 7)
        self.assertEqual((self.balance(a), self.balance(b)), (700, 200))

    def test_refusal_does_not_reserve_key(self):
        a, b = self.fund_accounts(200, 0)
        key = uuid.uuid4().hex
        self.error(self.transfer(a, b, 300, key), 409, 'insufficient_funds')
        self.assertEqual(self.deposit(a, 100)[0], 201)
        first = self.transfer(a, b, 300, key)
        replay = self.transfer(a, b, 300, key)
        self.assertEqual(first[0], 201, first)
        self.assertEqual(first[:2], replay[:2])
        self.assertEqual(replay[2].get('Idempotent-Replayed'), 'true')
        self.assertEqual((self.balance(a), self.balance(b)), (0, 300))


@unittest.skipUnless(os.environ.get('STRESS') == '1', 'set STRESS=1 for D1 fault and reconciliation checks')
class D1StressTests(unittest.TestCase):
    request = WalletTests.request
    account = WalletTests.account
    deposit = WalletTests.deposit
    transfer = WalletTests.transfer
    balance = WalletTests.balance
    fund_accounts = WalletTests.fund_accounts
    error = WalletTests.error
    concurrent = WalletTests.concurrent

    def test_seeded_reference_model(self):
        import random
        seed = 20261202
        rng = random.Random(seed)
        accounts = self.fund_accounts(*([0] * 20))
        balances = dict.fromkeys(accounts, 0)
        saved = []
        for step in range(500):
            with self.subTest(seed=seed, step=step):
                action = rng.randrange(5)
                account = rng.choice(accounts)
                amount = rng.randint(1, 100)
                if action == 0:
                    key = uuid.uuid4().hex
                    result = self.deposit(account, amount, key)
                    self.assertEqual(result[0], 201, result)
                    balances[account] += amount
                    saved.append((account, amount, key, result[:2]))
                elif action == 1 and saved:
                    account, amount, key, receipt = rng.choice(saved)
                    result = self.deposit(account, amount, key)
                    self.assertEqual(result[:2], receipt)
                    self.assertEqual(result[2].get('Idempotent-Replayed'), 'true')
                elif action == 2 and saved:
                    account, amount, key, _ = rng.choice(saved)
                    self.error(self.deposit(account, amount + 1, key), 409, 'idempotency_conflict')
                elif action == 3:
                    target = rng.choice([a for a in accounts if a != account])
                    result = self.transfer(account, target, amount)
                    if balances[account] >= amount:
                        self.assertEqual(result[0], 201, result)
                        balances[account] -= amount
                        balances[target] += amount
                    else:
                        self.error(result, 409, 'insufficient_funds')
                else:
                    self.error(self.deposit(account, 0), 400, 'invalid_amount')
        self.assertEqual({a: self.balance(a) for a in accounts}, balances, f'seed={seed}')

    def sql(self, statement):
        import subprocess
        result = subprocess.run(
            ['uv', 'run', 'pywrangler', 'd1', 'execute', 'DB', '--local', '--persist-to', os.environ['WALLET_D1_STATE'], '--json', '--command', statement],
            capture_output=True, text=True, timeout=60, check=True,
        )
        start = result.stdout.find('\n[')
        if start < 0:
            self.fail(f'D1 did not return JSON: {result.stdout} {result.stderr}')
        return json.loads(result.stdout[start + 1:])[0]['results']

    def test_fault_rolls_back_balances_record_and_key(self):
        a, b = self.fund_accounts(300, 0)
        self.assertRegex(b, r'^[0-9a-f]{32}$')
        key = uuid.uuid4().hex
        self.sql(f"CREATE TRIGGER stress_reject_credit BEFORE UPDATE OF balance_minor ON accounts WHEN OLD.account_id = '{b}' AND NEW.balance_minor > OLD.balance_minor BEGIN SELECT RAISE(ABORT, 'stress:credit_failure'); END;")
        try:
            self.error(self.transfer(a, b, 100, key), 500, 'internal_error')
            self.assertEqual((self.balance(a), self.balance(b)), (300, 0))
            self.assertEqual(self.sql(f"SELECT transfer_id FROM transfers WHERE idempotency_key = '{key}'"), [])
        finally:
            self.sql('DROP TRIGGER stress_reject_credit')
        first = self.transfer(a, b, 100, key)
        replay = self.transfer(a, b, 100, key)
        self.assertEqual(first[0], 201, first)
        self.assertEqual(first[:2], replay[:2])
        self.assertEqual(replay[2].get('Idempotent-Replayed'), 'true')
        self.assertEqual((self.balance(a), self.balance(b)), (200, 100))
        self.assertEqual(len(self.sql(f"SELECT transfer_id FROM transfers WHERE idempotency_key = '{key}'")), 1)

    def test_z_reconcile_durable_rows(self):
        rows = self.sql("SELECT 'account' AS kind, account_id AS a, NULL AS b, balance_minor AS amount FROM accounts UNION ALL SELECT 'deposit', account_id, NULL, amount_minor FROM deposits UNION ALL SELECT 'transfer', from_account_id, to_account_id, amount_minor FROM transfers")
        balances = {row['a']: row['amount'] for row in rows if row['kind'] == 'account'}
        totals = dict.fromkeys(balances, 0)
        for row in rows:
            if row['kind'] == 'deposit': totals[row['a']] += row['amount']
            if row['kind'] == 'transfer':
                totals[row['a']] -= row['amount']
                totals[row['b']] += row['amount']
        self.assertEqual(balances, totals)
        self.assertTrue(all(type(amount) is int and 0 <= amount <= M for amount in balances.values()))
