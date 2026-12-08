"""Application-owned cases and receipts for optional agent tool adapters.

This module has no SDK dependency. Tool arguments identify registered cases or
receipts; financial records and filesystem paths never come from the model.
"""

from collections import Counter
from copy import deepcopy
from pathlib import Path
import re

from reconcile_ai.__main__ import read_json
from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reconciliation.models import InputValidationError


_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_RUN_ID = re.compile(r"run-[0-9a-f]{64}")


class CaseSession:
    """One in-memory conversation's registered cases and calculated receipts.

    ``cases`` is trusted application configuration, copied at construction.
    Receipt lookup is limited to successful runs in this session. When aliases
    contain the same snapshot, lookup identifies the first alias run here.
    """

    def __init__(self, data_root: Path, cases: dict[str, str]):
        try:
            root = Path(data_root).resolve(strict=True)
        except (OSError, RuntimeError, ValueError, TypeError) as error:
            raise ValueError("Case data directory is unavailable") from error
        if not root.is_dir():
            raise ValueError("Case data directory is unavailable")
        if not isinstance(cases, dict) or any(
            not self._valid_case_id(key) or not isinstance(value, str) or not value
            for key, value in cases.items()
        ):
            raise ValueError("Case registry must map valid case identifiers to relative filenames")
        self._data_root = root
        self._cases = dict(cases)
        self._receipts: dict[str, dict] = {}
        self._receipt_cases: dict[str, str] = {}
        self._case_runs: dict[str, str] = {}
        self._receipt_handles: dict[str, str] = {}
        self._runs_by_handle: dict[str, str] = {}
        self._events: list[dict] = []

    @staticmethod
    def _valid_case_id(value) -> bool:
        return isinstance(value, str) and _CASE_ID.fullmatch(value) is not None

    @staticmethod
    def _valid_run_id(value) -> bool:
        return isinstance(value, str) and _RUN_ID.fullmatch(value) is not None

    @property
    def events(self) -> list[dict]:
        """Return a copy of the tool-event ledger, including failed calls."""
        return deepcopy(self._events)

    def _error(self, tool_name, error_code, **identifiers):
        result = {"status": "ERROR", **identifiers, "error_code": error_code}
        self._events.append({"tool_name": tool_name, **result})
        return deepcopy(result)

    def _case_path(self, case_id: str) -> Path:
        relative = Path(self._cases[case_id])
        # On Windows a rooted or drive-relative path need not be absolute.
        if relative.is_absolute() or relative.drive or relative.root:
            raise OSError("Unavailable case")
        candidate = (self._data_root / relative).resolve(strict=True)
        if not candidate.is_relative_to(self._data_root) or not candidate.is_file():
            raise OSError("Unavailable case")
        return candidate

    @staticmethod
    def _summary(report: dict, case_id: str, status: str) -> dict:
        """Return fixed-size aggregates, without transaction rows or paths."""
        return {
            "status": status,
            "case_id": case_id,
            "run_id": report["run_id"],
            "as_of_date": report["as_of_date"],
            "review_required": report["review_required"],
            "currency_totals": deepcopy(report["currency_totals"]),
            "invoice_count": len(report["invoices"]),
            "payment_count": len(report["payments"]),
            "refund_count": len(report["refunds"]),
            "issue_codes": sorted({issue["code"] for issue in report["issues"]}),
            "invoice_flag_codes": sorted({flag for row in report["invoices"] for flag in row["flags"]}),
            "classification_counts": dict(sorted(Counter(
                row["classification"] for row in report["invoices"]
            ).items())),
            "policy_check_status": report["policy_check_status"],
            "external_actions_executed": deepcopy(report["external_actions_executed"]),
        }

    def run_case(self, case_id: str) -> dict:
        """Calculate a registered case and return a bounded tool receipt."""
        tool_name = "run_reconciliation"
        if not self._valid_case_id(case_id):
            return self._error(tool_name, "INVALID_CASE_ID")
        if case_id not in self._cases:
            return self._error(tool_name, "UNKNOWN_CASE", case_id=case_id)
        try:
            path = self._case_path(case_id)
            report = reconcile(read_json(path))
        except (InputValidationError, UnicodeError):
            return self._error(tool_name, "INVALID_INPUT", case_id=case_id)
        except (OSError, RuntimeError, ValueError):
            return self._error(tool_name, "CASE_UNAVAILABLE", case_id=case_id)
        run_id = report["run_id"]
        # Only the engine creates receipt IDs/content. No returned dictionary
        # shares mutable containers with the session's stored report.
        self._receipts.setdefault(run_id, deepcopy(report))
        self._receipt_cases.setdefault(run_id, case_id)
        self._case_runs[case_id] = run_id
        if run_id not in self._receipt_handles:
            handle = f"receipt-{len(self._receipt_handles) + 1}"
            self._receipt_handles[run_id] = handle
            self._runs_by_handle[handle] = run_id
        result = self._summary(self._receipts[run_id], case_id, "RECONCILED")
        self._events.append({"tool_name": tool_name, "status": "RECONCILED",
                             "case_id": case_id, "run_id": run_id})
        return result

    def receipt_handle(self, run_id: str) -> str:
        """Return the short tool reference for a successfully calculated run."""
        return self._receipt_handles[run_id]

    def resolve_run_reference(self, reference: str) -> str:
        """Resolve a session handle and leave canonical IDs for normal validation."""
        if not isinstance(reference, str):
            return reference
        return self._runs_by_handle.get(reference, reference)

    def lookup_receipt(self, run_id: str) -> dict:
        """Look up a session-owned receipt through the second agent tool."""
        tool_name = "get_reconciliation_receipt"
        if not self._valid_run_id(run_id):
            return self._error(tool_name, "UNKNOWN_RUN")
        if run_id not in self._receipts:
            return self._error(tool_name, "UNKNOWN_RUN", run_id=run_id)
        case_id = self._receipt_cases[run_id]
        result = self._summary(self._receipts[run_id], case_id, "FOUND")
        self._events.append({"tool_name": tool_name, "status": "FOUND",
                             "case_id": case_id, "run_id": run_id})
        return result

    def get_receipt(self, run_id: str) -> dict:
        """Get a full copy for application display/export, not model context.

        This application-only accessor does not represent another tool call.
        """
        if not self._valid_run_id(run_id) or run_id not in self._receipts:
            raise KeyError("UNKNOWN_RUN")
        return deepcopy(self._receipts[run_id])
