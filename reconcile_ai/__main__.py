"""Local command line for synthetic or explicitly supplied settled snapshots."""

import argparse
import json
from pathlib import Path
import sys

from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reconciliation.models import InputValidationError


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputValidationError("input JSON contains a repeated object field")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise InputValidationError("input JSON contains a nonfinite numeric constant")


def read_json(path):
    path = Path(path)
    if path.stat().st_size > 10 * 1024 * 1024:
        raise InputValidationError("input file exceeds the 10 MiB limit")
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
    except InputValidationError:
        raise
    except (ValueError, RecursionError) as error:
        raise InputValidationError("input file must contain valid JSON within parsing limits") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description="Reconcile settled invoice, payment and refund records locally.")
    parser.add_argument("--input", required=True, type=Path, help="Input JSON snapshot")
    parser.add_argument("--output", type=Path, help="Save the structured JSON receipt")
    parser.add_argument("--review-report", action="store_true", help="Include findings, next steps and demo policy citations")
    args = parser.parse_args(argv)
    try:
        if args.output and args.output.resolve() == args.input.resolve():
            raise InputValidationError("output must be different from input")
        report = reconcile(read_json(args.input))
        if args.review_report:
            from reconcile_ai.reviews.findings import build_review_report
            report["review_report"] = build_review_report(report)
        encoded = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded, encoding="utf-8")
            print("Reconciliation completed. " + ("Review required." if report["review_required"] else "No exceptions found."))
            for currency, totals in report["currency_totals"].items():
                print(f"{currency}: invoices {totals['invoiced']}; received {totals['gross_received']}; "
                      f"refunded {totals['refunded']}; outstanding {totals['outstanding']}; excess {totals['excess']}")
            print(f"Report: {args.output}")
        else:
            print(json.dumps(report, indent=2) + "\n", end="")
        return 0
    except (InputValidationError, OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"Reconciliation failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
