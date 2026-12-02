"""HTTP API for the INR wallet, served by Flask in a Cloudflare Python Worker.

The money rules live in the SQL triggers in migrations/0001_wallet.sql. Each deposit or
transfer is one D1 batch: inserting the record fires a trigger that checks the accounts,
moves the money, and stores the receipt balances, and the batch then reads that receipt.
This module validates requests, runs those batches, and maps failures to JSON errors.
"""

import json
import logging
import re
import uuid
from typing import Any

from flask import Flask, Response, jsonify, redirect, request
from flask.typing import ResponseReturnValue
from pyodide.ffi import run_sync
from werkzeug.exceptions import HTTPException
from workers import wsgi

app = Flask(__name__)
logger = logging.getLogger(__name__)

# The largest integer that stays exact in JavaScript clients and at the D1 binding.
MAX_AMOUNT = 2**53 - 1

# Bound decoding and nesting before entering Pyodide's recursive JSON parser.
MAX_JSON_DEPTH = 32
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

ERROR_MESSAGES = {
    "invalid_request": "The request is invalid.",
    "payload_too_large": "JSON request bodies must be at most 16 KiB.",
    "invalid_amount": "The amount must be a positive integer within the supported range.",
    "unsupported_currency": "The currency is not supported.",
    "same_account": "Source and recipient must be different accounts.",
    "invalid_idempotency_key": "The idempotency key must contain 1–255 printable ASCII characters.",
    "account_not_found": "The account was not found.",
    "currency_mismatch": "Account currencies do not match.",
    "insufficient_funds": "The account has insufficient funds.",
    "balance_limit_exceeded": "The balance limit would be exceeded.",
    "idempotency_conflict": "The idempotency key was used for a different request.",
    "not_found": "The route was not found.",
    "method_not_allowed": "The method is not allowed.",
    "internal_error": "An internal error occurred.",
}

# Trigger code raised as 'wallet:<code>' -> (API error code, HTTP status, request field).
STORAGE_ERRORS = {
    "missing_account": ("account_not_found", 404, "account_id"),
    "missing_source": ("account_not_found", 404, "from_account_id"),
    "missing_recipient": ("account_not_found", 404, "to_account_id"),
    "currency_mismatch": ("currency_mismatch", 409, None),
    "insufficient_funds": ("insufficient_funds", 409, None),
    "balance_limit_exceeded": ("balance_limit_exceeded", 409, None),
}
STORAGE_ERROR_PATTERN = re.compile(r"(?<![A-Za-z0-9_])wallet:([a-z_]+)\b")

HTTP_ERROR_CODES = {404: "not_found", 405: "method_not_allowed", 413: "payload_too_large"}

# A key conflict inserts nothing, so the trigger does not run and the receipt lookup
# returns the earlier write with that key. An absent key is bound as '' and stored as NULL.
INSERT_DEPOSIT = """
    INSERT INTO deposits (deposit_id, account_id, amount_minor, idempotency_key)
    VALUES (?, ?, ?, NULLIF(?, ''))
    ON CONFLICT (idempotency_key) DO NOTHING
"""
DEPOSIT_RECEIPT = """
    SELECT d.deposit_id, d.account_id, d.amount_minor, d.balance_after, a.currency
    FROM deposits AS d JOIN accounts AS a ON a.account_id = d.account_id
    WHERE d.deposit_id = ?1 OR d.idempotency_key = NULLIF(?2, '')
"""
INSERT_TRANSFER = """
    INSERT INTO transfers
        (transfer_id, from_account_id, to_account_id, amount_minor, idempotency_key)
    VALUES (?, ?, ?, ?, NULLIF(?, ''))
    ON CONFLICT (idempotency_key) DO NOTHING
"""
TRANSFER_RECEIPT = """
    SELECT t.transfer_id, t.from_account_id, t.to_account_id, t.amount_minor,
           t.from_balance_after, a.currency
    FROM transfers AS t JOIN accounts AS a ON a.account_id = t.from_account_id
    WHERE t.transfer_id = ?1 OR t.idempotency_key = NULLIF(?2, '')
"""


class ApiError(Exception):
    """An error sent to the client in the JSON error envelope."""

    def __init__(self, code: str, status: int, field: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.field = field

    def to_json(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": ERROR_MESSAGES[self.code]}
        if self.field:
            error["details"] = {"field": self.field}
        return {"error": error}


@app.errorhandler(ApiError)
def api_error(exc: ApiError) -> ResponseReturnValue:
    return jsonify(exc.to_json()), exc.status


@app.errorhandler(HTTPException)
def http_error(exc: HTTPException) -> Response:
    status = exc.code or 500
    code = "internal_error" if status >= 500 else HTTP_ERROR_CODES.get(status, "invalid_request")
    # Reuse Werkzeug's response to keep headers such as Allow on a 405.
    response = exc.get_response()
    response.set_data(jsonify(ApiError(code, status).to_json()).get_data())
    response.content_type = "application/json"
    return response


@app.errorhandler(Exception)
def unexpected_error(exc: Exception) -> ResponseReturnValue:
    logger.exception("Unexpected request failure")
    return api_error(ApiError("internal_error", 500))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate property {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid constant {value}")


def _check_json_depth(text: str) -> None:
    """Count nested containers outside strings without recursing."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ApiError("invalid_request", 400)
        elif char in "]}":
            depth -= 1
            if depth < 0:
                raise ApiError("invalid_request", 400)


def json_body(fields: tuple[str, ...]) -> dict[str, Any]:
    """Parse a JSON object that has exactly the given fields, all required.

    Reject deep nesting, duplicate properties, NaN and Infinity, and amounts that are not exact
    integers in range. JSON booleans and floats such as 1.0 are not amounts.
    """
    if not request.is_json:
        raise ApiError("invalid_request", 400)
    try:
        text = request.get_data(cache=False).decode("utf-8-sig")
        _check_json_depth(text)
        data = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except ValueError:
        raise ApiError("invalid_request", 400) from None
    if not isinstance(data, dict) or not data.keys() <= set(fields):
        raise ApiError("invalid_request", 400)
    for field in fields:
        if field != "amount_minor" and not (isinstance(data.get(field), str) and data[field]):
            raise ApiError("invalid_request", 400)
    if "amount_minor" in fields:
        amount = data.get("amount_minor")
        if type(amount) is not int or not 1 <= amount <= MAX_AMOUNT:
            raise ApiError("invalid_amount", 400)
    return data


def idempotency_key() -> str:
    """Return the Idempotency-Key header, or '' when the request has none."""
    key = request.headers.get("Idempotency-Key")
    if key is None:
        return ""
    if not 1 <= len(key) <= 255 or not all(32 <= ord(char) <= 126 for char in key):
        raise ApiError("invalid_idempotency_key", 400)
    return key


def db() -> Any:
    return request.environ["workers.env"].DB


def query(sql: str, *params: Any) -> list[dict[str, Any]]:
    rows = run_sync(db().prepare(sql).bind(*params).all()).results
    for row in rows:
        if "balance_minor" in row:
            row["balance_minor"] = int(row["balance_minor"])
    return rows


def write_with_receipt(
    insert_sql: str,
    insert_params: tuple[Any, ...],
    receipt_sql: str,
    attempt: str,
    key: str,
    accounts: list[tuple[str, str]],
) -> dict[str, Any]:
    """Insert a deposit or transfer and read its receipt in one D1 transaction.

    `attempt` is the ID generated for this request. The returned row carries a
    different ID when an earlier write with the same key was found instead.
    `accounts` lists (request field, account ID) in the order the trigger checks them.
    """
    # D1 binds JavaScript Numbers. Validated amounts fit exactly in that range.
    binding_values = tuple(float(value) if type(value) is int else value for value in insert_params)
    statements = [
        db().prepare(insert_sql).bind(*binding_values),
        db().prepare(receipt_sql).bind(attempt, key),
    ]
    try:
        results = run_sync(db().batch(statements))
    except Exception as exc:
        raise storage_error(exc, accounts) from exc
    row = results[1].results[0]
    for field in ("amount_minor", "balance_after", "from_balance_after"):
        if field in row:
            row[field] = int(row[field])
    return row


def storage_error(exc: Exception, accounts: list[tuple[str, str]]) -> ApiError:
    """Map a failed D1 batch to an API error without exposing the database message."""
    message = str(exc)
    match = STORAGE_ERROR_PATTERN.search(message)
    if match and match.group(1) in STORAGE_ERRORS:
        return ApiError(*STORAGE_ERRORS[match.group(1)])
    if "FOREIGN KEY constraint failed" in message:
        for field, account_id in accounts:
            if not query("SELECT 1 FROM accounts WHERE account_id = ?", account_id):
                return ApiError("account_not_found", 404, field)
    logger.error("D1 write failed", exc_info=exc)
    return ApiError("internal_error", 500)


def receipt(body: dict[str, Any], replayed: bool) -> ResponseReturnValue:
    response = jsonify(body)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return response, 201


@app.get("/")
def index() -> ResponseReturnValue:
    return redirect("/docs")


@app.post("/accounts")
def create_account() -> ResponseReturnValue:
    if json_body(("currency",))["currency"] != "INR":
        raise ApiError("unsupported_currency", 400)
    account_id = uuid.uuid4().hex
    insert = db().prepare("INSERT INTO accounts (account_id, currency) VALUES (?, ?)")
    run_sync(insert.bind(account_id, "INR").run())
    return jsonify(account_id=account_id, currency="INR", balance_minor=0), 201


@app.get("/accounts/<account_id>")
def get_account(account_id: str) -> ResponseReturnValue:
    rows = query(
        "SELECT account_id, currency, balance_minor FROM accounts WHERE account_id = ?",
        account_id,
    )
    if not rows:
        raise ApiError("account_not_found", 404, "account_id")
    return jsonify(rows[0])


@app.post("/accounts/<account_id>/deposits")
def deposit(account_id: str) -> ResponseReturnValue:
    amount = json_body(("amount_minor",))["amount_minor"]
    key = idempotency_key()
    attempt = uuid.uuid4().hex
    row = write_with_receipt(
        INSERT_DEPOSIT,
        (attempt, account_id, amount, key),
        DEPOSIT_RECEIPT,
        attempt,
        key,
        [("account_id", account_id)],
    )
    if (row["account_id"], row["amount_minor"]) != (account_id, amount):
        raise ApiError("idempotency_conflict", 409)
    return receipt(
        {
            "deposit_id": row["deposit_id"],
            "account_id": row["account_id"],
            "currency": row["currency"],
            "balance_minor": row["balance_after"],
        },
        replayed=row["deposit_id"] != attempt,
    )


@app.post("/transfers")
def transfer() -> ResponseReturnValue:
    data = json_body(("from_account_id", "to_account_id", "amount_minor"))
    source, recipient, amount = data["from_account_id"], data["to_account_id"], data["amount_minor"]
    if source == recipient:
        raise ApiError("same_account", 400)
    key = idempotency_key()
    attempt = uuid.uuid4().hex
    row = write_with_receipt(
        INSERT_TRANSFER,
        (attempt, source, recipient, amount, key),
        TRANSFER_RECEIPT,
        attempt,
        key,
        [("from_account_id", source), ("to_account_id", recipient)],
    )
    stored = (row["from_account_id"], row["to_account_id"], row["amount_minor"])
    if stored != (source, recipient, amount):
        raise ApiError("idempotency_conflict", 409)
    return receipt(
        {
            "transfer_id": row["transfer_id"],
            "currency": row["currency"],
            "from_balance_minor": row["from_balance_after"],
        },
        replayed=row["transfer_id"] != attempt,
    )


Default = wsgi.entrypoint(app)
