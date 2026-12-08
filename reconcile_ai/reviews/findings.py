"""Build factual findings from the calculation receipt."""


def format_finding_paragraph(finding, records):
    observation = finding.get("observation")
    action = f"Suggested next step for {records}. {finding['suggested_action']}"
    return f"{observation} {action}" if observation else action


def build_review_report(receipt):
    """Identify receipt findings without deciding their priority or policy."""
    findings = []

    def add(code, kind, identifiers, currency):
        findings.append({
            "finding_id": f"F{len(findings) + 1}", "code": code, "record_type": kind,
            "record_ids": identifiers, "currency": currency,
            "policy_coverage": "INSUFFICIENT_EVIDENCE", "policy_references": [],
        })

    payments = {row["payment_id"]: row for row in receipt["payments"]}
    for issue in receipt["issues"]:
        if issue["code"] == "POTENTIAL_DUPLICATE_PAYMENT":
            identifiers = issue["record_ids"]
            currency = payments[identifiers[0]]["currency"]
            add(issue["code"], "payment", identifiers, currency)

    for row in receipt["invoices"]:
        currency, identifier = row["currency"], [row["invoice_id"]]
        state = row["classification"]
        if state in {"UNPAID", "PARTIALLY_PAID", "OVERPAID"}:
            add(state, "invoice", identifier, currency)
        if row["days_overdue"]:
            add("OVERDUE_BALANCE", "invoice", identifier, currency)
        if row["max_payment_days_late"]:
            add("LATE_PAYMENT", "invoice", identifier, currency)

    for row in receipt["payments"]:
        if row["review_reason"]:
            add(row["review_reason"], "payment", [row["payment_id"]], row["currency"])

    for row in receipt["refunds"]:
        add("REFUND_REVIEW", "refund", [row["refund_id"]], row["currency"])

    return {
        "run_id": receipt["run_id"], "demo_only": True, "policy_catalog_status": "NOT_CHECKED",
        "findings": findings, "policy_sections": [],
    }
