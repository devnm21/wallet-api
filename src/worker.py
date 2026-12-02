import json
import logging
import re
import uuid

from flask import Flask, jsonify, redirect, request
from pyodide.ffi import run_sync
from werkzeug.exceptions import HTTPException
from workers import wsgi

app = Flask(__name__)
MAX_AMOUNT = 9007199254740991


ERROR_MESSAGES = {
    'invalid_request': 'The request is invalid.', 'invalid_amount': 'The amount must be a positive integer within the supported range.',
    'unsupported_currency': 'The currency is not supported.', 'same_account': 'Source and recipient must be different accounts.',
    'invalid_idempotency_key': 'The idempotency key must contain 1–255 printable ASCII characters.',
    'account_not_found': 'The account was not found.', 'currency_mismatch': 'Account currencies do not match.',
    'insufficient_funds': 'The account has insufficient funds.', 'balance_limit_exceeded': 'The balance limit would be exceeded.',
    'idempotency_conflict': 'The idempotency key was used for a different request.',
    'internal_error': 'An internal error occurred.', 'not_found': 'The route was not found.', 'method_not_allowed': 'The method is not allowed.',
}

STORAGE_ERRORS = {'missing_account': ('account_not_found', 404, 'account_id'),
         'missing_source': ('account_not_found', 404, 'from_account_id'),
         'missing_recipient': ('account_not_found', 404, 'to_account_id'),
         'currency_mismatch': ('currency_mismatch', 409, None),
         'insufficient_funds': ('insufficient_funds', 409, None),
         'balance_limit_exceeded': ('balance_limit_exceeded', 409, None)}

def error(code, status, field=None):
    body = {'code': code, 'message': ERROR_MESSAGES[code]}
    if field:
        body['details'] = {'field': field}
    return jsonify(error=body), status


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate property')
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError('invalid constant')


def body(fields, money=False):
    if not request.is_json:
        return None, error('invalid_request', 400)
    try:
        value = json.loads(request.get_data(), object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, UnicodeDecodeError):
        return None, error('invalid_request', 400)
    if not isinstance(value, dict) or set(value) - set(fields):
        return None, error('invalid_request', 400)
    for field in fields:
        if field != 'amount_minor' and (not isinstance(value.get(field), str) or not value[field]):
            return None, error('invalid_request', 400)
    if money and (type(value.get('amount_minor')) is not int or not 1 <= value['amount_minor'] <= MAX_AMOUNT):
        return None, error('invalid_amount', 400)
    return value, None


def key_from_request():
    key = request.headers.get('Idempotency-Key')
    if key is None:
        return '', None
    if not 1 <= len(key) <= 255 or any(not 32 <= ord(c) <= 126 for c in key):
        return None, error('invalid_idempotency_key', 400)
    return key, None


def db():
    return request.environ['workers.env'].DB


def query(sql, *params):
    result = run_sync(db().prepare(sql).bind(*params).all())
    return [{key: int(value) if key == 'balance_minor' else value
             for key, value in row.items()} for row in result.results]


def batch(insert_sql, insert_params, select_sql, select_params):
    # D1 accepts JavaScript Numbers, not BigInt; all validated amounts are exact.
    insert_params = tuple(float(value) if type(value) is int else value for value in insert_params)
    statements = [db().prepare(insert_sql).bind(*insert_params), db().prepare(select_sql).bind(*select_params)]
    results = run_sync(db().batch(statements))
    row = results[1].results[0]
    for key in ('amount_minor', 'balance_after', 'from_balance_after'):
        if key in row:
            row[key] = int(row[key])
    return row


def storage_error(exc, identifiers):
    match = re.search(r'(?<![A-Za-z0-9_])wallet:([a-z_]+)\b', str(exc))
    if match and match.group(1) in STORAGE_ERRORS:
        return error(*STORAGE_ERRORS[match.group(1)])
    if 'FOREIGN KEY constraint failed' in str(exc):
        for field, identifier in identifiers:
            if not query('SELECT account_id FROM accounts WHERE account_id = ?', identifier):
                return error('account_not_found', 404, field)
    logging.exception('D1 operation failed')
    return error('internal_error', 500)


@app.errorhandler(HTTPException)
def http_error(exc):
    response = exc.get_response()
    code = 'not_found' if exc.code == 404 else 'method_not_allowed' if exc.code == 405 else 'invalid_request'
    payload, _ = error(code, exc.code)
    response.set_data(payload.get_data())
    response.content_type = 'application/json'
    return response


@app.errorhandler(Exception)
def unexpected_error(exc):
    logging.exception('Unexpected request failure')
    return error('internal_error', 500)


@app.get('/')
def index():
    return redirect('/docs')


@app.post('/accounts')
def create_account():
    data, failure = body(['currency'])
    if failure:
        return failure
    if data['currency'] != 'INR':
        return error('unsupported_currency', 400)
    account_id = uuid.uuid4().hex
    run_sync(db().prepare('INSERT INTO accounts (account_id, currency) VALUES (?, ?)').bind(account_id, 'INR').run())
    return jsonify(account_id=account_id, currency='INR', balance_minor=0), 201


@app.get('/accounts/<account_id>')
def get_account(account_id):
    rows = query('SELECT account_id, currency, balance_minor FROM accounts WHERE account_id = ?', account_id)
    if not rows:
        return error('account_not_found', 404, 'account_id')
    return jsonify(rows[0])


@app.post('/accounts/<account_id>/deposits')
def deposit(account_id):
    data, failure = body(['amount_minor'], money=True)
    if failure:
        return failure
    key, failure = key_from_request()
    if failure:
        return failure
    attempt = uuid.uuid4().hex
    try:
        row = batch("""
            INSERT INTO deposits (deposit_id, account_id, amount_minor, idempotency_key)
            VALUES (?, ?, ?, NULLIF(?, ''))
            ON CONFLICT(idempotency_key) DO NOTHING
            """,
                    (attempt, account_id, data['amount_minor'], key),
                    """SELECT d.deposit_id, d.account_id, d.amount_minor, d.balance_after, a.currency
                    FROM deposits d JOIN accounts a ON a.account_id = d.account_id
                    WHERE d.deposit_id = ?1 OR d.idempotency_key = NULLIF(?2, '')""", (attempt, key))
    except Exception as exc:
        return storage_error(exc, [('account_id', account_id)])
    if row['account_id'] != account_id or row['amount_minor'] != data['amount_minor']:
        return error('idempotency_conflict', 409)
    response = jsonify(deposit_id=row['deposit_id'], account_id=row['account_id'], currency=row['currency'], balance_minor=row['balance_after'])
    if row['deposit_id'] != attempt:
        response.headers['Idempotent-Replayed'] = 'true'
    return response, 201


@app.post('/transfers')
def transfer():
    data, failure = body(['from_account_id', 'to_account_id', 'amount_minor'], money=True)
    if failure:
        return failure
    source, recipient, amount = data['from_account_id'], data['to_account_id'], data['amount_minor']
    if source == recipient:
        return error('same_account', 400)
    key, failure = key_from_request()
    if failure:
        return failure
    attempt = uuid.uuid4().hex
    try:
        row = batch("""
            INSERT INTO transfers (transfer_id, from_account_id, to_account_id, amount_minor, idempotency_key)
            VALUES (?, ?, ?, ?, NULLIF(?, ''))
            ON CONFLICT(idempotency_key) DO NOTHING
            """,
                    (attempt, source, recipient, amount, key),
                    """SELECT t.transfer_id, t.from_account_id, t.to_account_id, t.amount_minor,
                           t.from_balance_after, a.currency
                    FROM transfers t JOIN accounts a ON a.account_id = t.from_account_id
                    WHERE t.transfer_id = ?1 OR t.idempotency_key = NULLIF(?2, '')""", (attempt, key))
    except Exception as exc:
        return storage_error(exc, [('from_account_id', source), ('to_account_id', recipient)])
    if (row['from_account_id'], row['to_account_id'], row['amount_minor']) != (source, recipient, amount):
        return error('idempotency_conflict', 409)
    response = jsonify(transfer_id=row['transfer_id'], currency=row['currency'], from_balance_minor=row['from_balance_after'])
    if row['transfer_id'] != attempt:
        response.headers['Idempotent-Replayed'] = 'true'
    return response, 201


Default = wsgi.entrypoint(app)
