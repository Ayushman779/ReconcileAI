"""Validated input models. JSON money uses strings, never binary floats."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re


CURRENCY_PRECISION = {"INR": 2, "USD": 2, "EUR": 2, "GBP": 2, "JPY": 0, "KWD": 3}
MAX_RECORDS_PER_TYPE = 10_000


class InputValidationError(ValueError):
    """An input cannot be reconciled under the supported rules."""


def money(value: Decimal, currency: str) -> str:
    return format(value, f".{CURRENCY_PRECISION[currency]}f")


def _object(value, required, optional, path):
    if not isinstance(value, dict):
        raise InputValidationError(f"{path}: expected an object")
    if not all(isinstance(key, str) for key in value):
        raise InputValidationError(f"{path}: field names must be text")
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    if missing:
        raise InputValidationError(f"{path}: missing fields {', '.join(sorted(missing))}")
    if extra:
        raise InputValidationError(f"{path}: unsupported fields {', '.join(sorted(extra))}")
    return value


def _text(value, path):
    if not isinstance(value, str):
        raise InputValidationError(f"{path}: expected text")
    value = value.strip()
    if not value or len(value) > 128 or not value.isprintable():
        raise InputValidationError(f"{path}: expected 1–128 printable characters")
    return value


def _reference(value, path):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _text(value, path)


def _currency(value, path):
    currency = _text(value, path)
    if currency not in CURRENCY_PRECISION:
        raise InputValidationError(f"{path}: unsupported currency")
    return currency


def _amount(value, currency, path):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,3})?", value):
        raise InputValidationError(f"{path}: use a positive decimal string with at most 12 integer digits")
    decimals = len(value.split(".")[1]) if "." in value else 0
    if decimals > CURRENCY_PRECISION[currency]:
        raise InputValidationError(f"{path}: too many decimal places for currency")
    amount = Decimal(value)
    if amount <= 0:
        raise InputValidationError(f"{path}: amount must be greater than zero")
    return amount


def _date(value, path):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise InputValidationError(f"{path}: expected YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise InputValidationError(f"{path}: invalid calendar date") from error


def _not_future(value, as_of, path):
    if value > as_of:
        raise InputValidationError(f"{path}: date is after as_of_date")


def _settled(value, path):
    if value != "SETTLED":
        raise InputValidationError(f"{path}: Step 1 accepts SETTLED records only")


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    invoice_reference: str
    customer_id: str
    currency: str
    amount: Decimal
    issued_on: date
    due_on: date


@dataclass(frozen=True)
class Payment:
    payment_id: str
    invoice_reference: str | None
    customer_id: str
    currency: str
    amount: Decimal
    paid_on: date
    status: str


@dataclass(frozen=True)
class Refund:
    refund_id: str
    payment_id: str
    currency: str
    amount: Decimal
    refunded_on: date
    status: str


@dataclass(frozen=True)
class ReconciliationInput:
    as_of_date: date
    invoices: tuple[Invoice, ...]
    payments: tuple[Payment, ...]
    refunds: tuple[Refund, ...]


def _invoice(raw, as_of, path):
    _object(raw, {"invoice_id", "invoice_reference", "customer_id", "currency", "amount", "issued_on", "due_on"}, set(), path)
    currency = _currency(raw["currency"], f"{path}.currency")
    issued = _date(raw["issued_on"], f"{path}.issued_on")
    due = _date(raw["due_on"], f"{path}.due_on")
    _not_future(issued, as_of, f"{path}.issued_on")
    if due < issued:
        raise InputValidationError(f"{path}.due_on: precedes issued_on")
    return Invoice(
        _text(raw["invoice_id"], f"{path}.invoice_id"),
        _text(raw["invoice_reference"], f"{path}.invoice_reference"),
        _text(raw["customer_id"], f"{path}.customer_id"), currency,
        _amount(raw["amount"], currency, f"{path}.amount"), issued, due,
    )


def _payment(raw, as_of, path):
    _object(raw, {"payment_id", "customer_id", "currency", "amount", "paid_on", "status"}, {"invoice_reference"}, path)
    currency = _currency(raw["currency"], f"{path}.currency")
    paid = _date(raw["paid_on"], f"{path}.paid_on")
    _not_future(paid, as_of, f"{path}.paid_on")
    _settled(raw["status"], f"{path}.status")
    return Payment(
        _text(raw["payment_id"], f"{path}.payment_id"),
        _reference(raw.get("invoice_reference"), f"{path}.invoice_reference"),
        _text(raw["customer_id"], f"{path}.customer_id"), currency,
        _amount(raw["amount"], currency, f"{path}.amount"), paid, "SETTLED",
    )


def _refund(raw, as_of, path):
    _object(raw, {"refund_id", "payment_id", "currency", "amount", "refunded_on", "status"}, set(), path)
    currency = _currency(raw["currency"], f"{path}.currency")
    refunded = _date(raw["refunded_on"], f"{path}.refunded_on")
    _not_future(refunded, as_of, f"{path}.refunded_on")
    _settled(raw["status"], f"{path}.status")
    return Refund(
        _text(raw["refund_id"], f"{path}.refund_id"),
        _text(raw["payment_id"], f"{path}.payment_id"), currency,
        _amount(raw["amount"], currency, f"{path}.amount"), refunded, "SETTLED",
    )


def parse_input(payload) -> ReconciliationInput:
    _object(payload, {"as_of_date", "invoices", "payments"}, {"refunds"}, "input")
    as_of = _date(payload["as_of_date"], "input.as_of_date")
    parsed = {}
    for name, parser in (("invoices", _invoice), ("payments", _payment), ("refunds", _refund)):
        records = payload.get(name, [])
        if not isinstance(records, list) or len(records) > MAX_RECORDS_PER_TYPE:
            raise InputValidationError(f"input.{name}: expected a list of at most {MAX_RECORDS_PER_TYPE} records")
        parsed[name] = tuple(parser(record, as_of, f"input.{name}[{index}]") for index, record in enumerate(records))
    return ReconciliationInput(as_of, **parsed)
