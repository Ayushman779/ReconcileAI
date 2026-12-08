"""Exact-reference reconciliation. No model, database, network or external action."""

from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
import hashlib
import json

from reconcile_ai import __version__
from reconcile_ai.reconciliation.models import InputValidationError, money, parse_input


ZERO = Decimal("0")
TOTAL_FIELDS = (
    "invoiced", "gross_received", "allocated_payments", "unallocated_payments",
    "refunded", "allocated_refunds", "unallocated_refunds", "net_received",
    "net_allocated", "net_unallocated", "outstanding", "excess",
)


def _issue(code, record_type, record_ids, details, severity="REVIEW"):
    return {"code": code, "record_type": record_type, "record_ids": sorted(record_ids),
            "severity": severity, "details": details}


def _deduplicate(records, id_field, record_type, issues):
    unique, counts = {}, Counter()
    for record in records:
        identifier = getattr(record, id_field)
        if identifier in unique and unique[identifier] != record:
            raise InputValidationError(f"{record_type}: conflicting records share the same {id_field}")
        unique[identifier] = record
        counts[identifier] += 1
    for identifier, count in sorted(counts.items()):
        if count > 1:
            issues.append(_issue("DUPLICATE_RECORD_REPLAY", record_type, [identifier],
                                 f"{count} identical normalized records received; counted once.", "INFO"))
    return [unique[key] for key in sorted(unique)]


def _json_value(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("Unsupported snapshot value")


def _canonical_input(parsed):
    # Sort record arrays so a file's record order cannot change its run identity.
    payload = {"as_of_date": parsed.as_of_date.isoformat()}
    for name in ("invoices", "payments", "refunds"):
        serialized = [json.dumps(asdict(record), default=_json_value, sort_keys=True,
                                 separators=(",", ":"), ensure_ascii=False)
                      for record in getattr(parsed, name)]
        payload[name] = [json.loads(record) for record in sorted(serialized)]
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def reconcile(payload: dict) -> dict:
    """Return a reproducible receipt for a validated, settled-record snapshot.

    Distinct payment IDs always remain in cash totals, including possible
    duplicate payments. Ambiguous payments stay unallocated for manual review.
    A refund inherits its original payment's allocation. Invalid refund links
    or amounts reject the snapshot rather than producing partial totals.
    """
    # The supported 10,000-record, 12-integer-digit input bounds fit comfortably
    # in 40 digits. Do not inherit a caller's mutable Decimal context.
    context = Context(prec=40, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                      clamp=0, flags=[], traps=[InvalidOperation, DivisionByZero, Overflow])
    with localcontext(context):
        return _reconcile(payload)


def _reconcile(payload: dict) -> dict:
    parsed = parse_input(payload)
    issues = []
    invoices = _deduplicate(parsed.invoices, "invoice_id", "invoice", issues)
    payments = _deduplicate(parsed.payments, "payment_id", "payment", issues)
    refunds = _deduplicate(parsed.refunds, "refund_id", "refund", issues)
    payment_by_id = {payment.payment_id: payment for payment in payments}
    refund_totals = defaultdict(lambda: ZERO)
    refunds_by_payment = defaultdict(list)
    for refund in refunds:
        payment = payment_by_id.get(refund.payment_id)
        if payment is None:
            raise InputValidationError("refund: payment_id does not identify a supplied payment")
        if refund.currency != payment.currency:
            raise InputValidationError("refund: currency differs from original payment")
        if refund.refunded_on < payment.paid_on:
            raise InputValidationError("refund: refunded_on precedes original payment")
        refund_totals[payment.payment_id] += refund.amount
        if refund_totals[payment.payment_id] > payment.amount:
            raise InputValidationError("refund: cumulative refunds exceed original payment amount")
        refunds_by_payment[payment.payment_id].append(refund)

    currencies = {record.currency for records in (invoices, payments, refunds) for record in records}
    totals = {currency: {field: ZERO for field in TOTAL_FIELDS} for currency in sorted(currencies)}
    by_reference = defaultdict(list)
    for invoice in invoices:
        by_reference[invoice.invoice_reference].append(invoice)
        totals[invoice.currency]["invoiced"] += invoice.amount

    duplicate_groups = defaultdict(list)
    for payment in payments:
        signature = (payment.customer_id, payment.invoice_reference, payment.currency,
                     payment.amount, payment.paid_on)
        duplicate_groups[signature].append(payment.payment_id)
    duplicate_ids = set()
    for ids in sorted(duplicate_groups.values(), key=lambda values: tuple(values)):
        if len(ids) > 1:
            duplicate_ids.update(ids)
            issues.append(_issue("POTENTIAL_DUPLICATE_PAYMENT", "payment", ids,
                                 "Distinct IDs share customer, invoice reference, currency, amount and date; all remain counted."))

    matched = defaultdict(list)
    payment_rows, refund_rows = [], []
    for payment in payments:
        bucket = totals[payment.currency]
        bucket["gross_received"] += payment.amount
        bucket["refunded"] += refund_totals[payment.payment_id]
        candidates = by_reference.get(payment.invoice_reference, [])
        eligible = [invoice for invoice in candidates
                    if invoice.customer_id == payment.customer_id and invoice.currency == payment.currency]
        invoice, reason = None, None
        if payment.invoice_reference is None:
            reason = "MISSING_INVOICE_REFERENCE"
        elif not candidates:
            reason = "UNKNOWN_INVOICE_REFERENCE"
        elif not any(item.customer_id == payment.customer_id for item in candidates):
            reason = "CUSTOMER_MISMATCH"
        elif not eligible:
            reason = "CURRENCY_MISMATCH"
        elif len(eligible) > 1:
            reason = "AMBIGUOUS_INVOICE_REFERENCE"
        else:
            invoice = eligible[0]
        if invoice and payment.paid_on < invoice.issued_on:
            raise InputValidationError("payment: paid_on precedes matched invoice issued_on; prepayments are outside Step 1")
        if reason:
            issues.append(_issue(reason, "payment", [payment.payment_id],
                                 "No automatic allocation was made; review the original records."))
        if invoice:
            matched[invoice.invoice_id].append(payment)
        allocation = "allocated" if invoice else "unallocated"
        bucket[f"{allocation}_payments"] += payment.amount
        bucket[f"{allocation}_refunds"] += refund_totals[payment.payment_id]
        invoice_id = invoice.invoice_id if invoice else None
        payment_rows.append({
            "payment_id": payment.payment_id, "invoice_reference": payment.invoice_reference,
            "customer_id": payment.customer_id, "currency": payment.currency,
            "amount": money(payment.amount, payment.currency), "paid_on": payment.paid_on.isoformat(),
            "invoice_id": invoice_id, "allocation_status": "ALLOCATED" if invoice else "REVIEW_REQUIRED",
            "review_reason": reason, "potential_duplicate": payment.payment_id in duplicate_ids,
            "refunded": money(refund_totals[payment.payment_id], payment.currency),
            "days_late": max((payment.paid_on - invoice.due_on).days, 0) if invoice else None,
        })
        for refund in refunds_by_payment[payment.payment_id]:
            refund_rows.append({
                "refund_id": refund.refund_id, "payment_id": payment.payment_id,
                "invoice_id": invoice_id, "currency": refund.currency,
                "amount": money(refund.amount, refund.currency), "refunded_on": refund.refunded_on.isoformat(),
            })

    invoice_rows = []
    for invoice in invoices:
        linked = matched[invoice.invoice_id]
        gross = sum((payment.amount for payment in linked), ZERO)
        refunded = sum((refund_totals[payment.payment_id] for payment in linked), ZERO)
        net = gross - refunded
        outstanding = max(invoice.amount - net, ZERO)
        excess = max(net - invoice.amount, ZERO)
        classification = ("UNPAID" if net == 0 else "PARTIALLY_PAID" if outstanding > 0
                          else "OVERPAID" if excess > 0 else "PAID")
        max_late = max((max((payment.paid_on - invoice.due_on).days, 0) for payment in linked), default=0)
        flags = []
        if any(payment.payment_id in duplicate_ids for payment in linked):
            flags.append("POTENTIAL_DUPLICATE_PAYMENT")
        if max_late:
            flags.append("LATE_PAYMENT")
        if outstanding and parsed.as_of_date > invoice.due_on:
            flags.append("OVERDUE_BALANCE")
        totals[invoice.currency]["outstanding"] += outstanding
        totals[invoice.currency]["excess"] += excess
        invoice_rows.append({
            "invoice_id": invoice.invoice_id, "invoice_reference": invoice.invoice_reference,
            "customer_id": invoice.customer_id, "currency": invoice.currency,
            "amount": money(invoice.amount, invoice.currency), "due_on": invoice.due_on.isoformat(),
            "payment_ids": [payment.payment_id for payment in linked],
            "refund_ids": sorted(refund.refund_id for payment in linked for refund in refunds_by_payment[payment.payment_id]),
            "gross_paid": money(gross, invoice.currency), "refunded": money(refunded, invoice.currency),
            "net_paid": money(net, invoice.currency), "outstanding": money(outstanding, invoice.currency),
            "excess": money(excess, invoice.currency), "classification": classification,
            "days_overdue": max((parsed.as_of_date - invoice.due_on).days, 0) if outstanding else 0,
            "max_payment_days_late": max_late, "flags": sorted(flags),
        })
    for currency, bucket in totals.items():
        bucket["net_received"] = bucket["gross_received"] - bucket["refunded"]
        bucket["net_allocated"] = bucket["allocated_payments"] - bucket["allocated_refunds"]
        bucket["net_unallocated"] = bucket["unallocated_payments"] - bucket["unallocated_refunds"]
        totals[currency] = {field: money(value, currency) for field, value in bucket.items()}

    input_hash = hashlib.sha256(_canonical_input(parsed)).hexdigest()
    run_hash = hashlib.sha256((__version__ + ":" + input_hash).encode()).hexdigest()
    return {
        "schema_version": "1.0", "engine_version": __version__,
        "run_id": "run-" + run_hash, "input_sha256": input_hash,
        "as_of_date": parsed.as_of_date.isoformat(), "execution_status": "COMPLETE",
        "review_required": any(item["severity"] == "REVIEW" for item in issues)
            or any(row["classification"] != "PAID" or row["flags"] for row in invoice_rows),
        "currency_totals": totals, "invoices": invoice_rows, "payments": payment_rows,
        "refunds": sorted(refund_rows, key=lambda row: row["refund_id"]),
        "issues": sorted(issues, key=lambda item: (item["code"], item["record_type"], item["record_ids"])),
        "policy_check_status": "NOT_PERFORMED", "external_actions_executed": [],
    }
