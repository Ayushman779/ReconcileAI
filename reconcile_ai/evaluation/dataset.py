"""Local golden-case checks. This module does not use the IAT Evaluation SDK."""

import argparse
import json
from pathlib import Path
import sys

from reconcile_ai.__main__ import read_json
from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reconciliation.models import InputValidationError


def _compare(actual, expected, label, failures):
    if not isinstance(expected, dict) or not expected:
        failures.append(f"{label}: expected checks must be a nonempty object")
        return
    for key, value in expected.items():
        if key not in actual or type(actual[key]) is not type(value) or actual[key] != value:
            failures.append(f"{label}.{key}: expected {value!r}; got {actual.get(key)!r}")


def evaluate_cases(document):
    cases = document.get("cases") if isinstance(document, dict) else None
    if not isinstance(cases, list) or not cases:
        raise InputValidationError("golden dataset must contain a nonempty cases list")
    results, identifiers = [], set()
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("case_id"), str) or not case["case_id"]:
            raise InputValidationError("each golden case needs a case_id")
        identifier = case["case_id"]
        if identifier in identifiers:
            raise InputValidationError("golden case IDs must be unique")
        identifiers.add(identifier)
        expected = case.get("expected")
        if not isinstance(expected, dict) or not expected or expected.keys() - {"invoices", "currency_totals", "issue_codes"}:
            raise InputValidationError("golden case expected must contain supported nonempty checks")
        failures = []
        try:
            report = reconcile(case.get("input"))
            invoice_rows = {row["invoice_id"]: row for row in report["invoices"]}
            if "invoices" in expected:
                rows = expected["invoices"]
                if not isinstance(rows, dict) or not rows:
                    failures.append("invoices: expected checks must be a nonempty object")
                else:
                    for invoice_id, fields in rows.items():
                        _compare(invoice_rows.get(invoice_id, {}), fields, f"invoice.{invoice_id}", failures)
            if "currency_totals" in expected:
                rows = expected["currency_totals"]
                if not isinstance(rows, dict) or not rows:
                    failures.append("currency_totals: expected checks must be a nonempty object")
                else:
                    for currency, fields in rows.items():
                        _compare(report["currency_totals"].get(currency, {}), fields, f"currency.{currency}", failures)
            if "issue_codes" in expected:
                expected_codes = expected["issue_codes"]
                if not isinstance(expected_codes, list) or not all(isinstance(code, str) for code in expected_codes):
                    failures.append("issue_codes: expected a list of text codes")
                else:
                    actual_codes = sorted({issue["code"] for issue in report["issues"]})
                    if actual_codes != sorted(expected_codes):
                        failures.append(f"issue_codes: expected {sorted(expected_codes)!r}; got {actual_codes!r}")
        except InputValidationError as error:
            failures.append(f"input rejected: {error}")
        results.append({"case_id": identifier, "passed": not failures, "failures": failures})
    passed = sum(result["passed"] for result in results)
    return {"check_type": "LOCAL_GOLDEN_CASES", "evaluation_sdk_status": "NOT_USED",
            "total": len(results), "passed": passed, "failed": len(results) - passed, "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.output and args.output.resolve() == args.dataset.resolve():
            raise InputValidationError("output must be different from dataset")
        result = evaluate_cases(read_json(args.dataset))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"Local golden cases: {result['passed']}/{result['total']} passed.")
        for case in result["results"]:
            if not case["passed"]:
                print(case["case_id"] + ": " + "; ".join(case["failures"]))
        return 1 if result["failed"] else 0
    except (InputValidationError, OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"Golden-case checks failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
