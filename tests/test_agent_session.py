"""Case/receipt boundaries independent of SDKs and model inference."""

from copy import deepcopy
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest

from reconcile_ai.agents.session import CaseSession
from reconcile_ai.reconciliation.engine import reconcile


def snapshot():
    return {
        "as_of_date": "2026-11-30",
        "invoices": [{"invoice_id": "I1", "invoice_reference": "INV-001",
                      "customer_id": "C1", "currency": "INR", "amount": "100.00",
                      "issued_on": "2026-11-01", "due_on": "2026-11-20"}],
        "payments": [{"payment_id": "P1", "invoice_reference": "INV-001",
                      "customer_id": "C1", "currency": "INR", "amount": "120.00",
                      "paid_on": "2026-11-20", "status": "SETTLED"}],
        "refunds": [{"refund_id": "R1", "payment_id": "P1", "currency": "INR",
                     "amount": "20.00", "refunded_on": "2026-11-25", "status": "SETTLED"}],
    }


class CaseSessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "data"
        self.root.mkdir()
        self.payload = snapshot()
        self.write_case("demo.json", self.payload)
        self.session = CaseSession(self.root, {"demo": "demo.json"})

    def write_case(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_run_uses_actual_core_receipt_and_preserves_money_invariants(self):
        result = self.session.run_case("demo")
        self.assertEqual("RECONCILED", result["status"])
        report = self.session.get_receipt(result["run_id"])
        self.assertEqual(reconcile(self.payload), report)
        totals = {key: Decimal(value) for key, value in result["currency_totals"]["INR"].items()}
        self.assertEqual(totals["net_received"], totals["gross_received"] - totals["refunded"])
        self.assertEqual(totals["invoiced"] - totals["net_allocated"], totals["outstanding"] - totals["excess"])
        self.assertEqual({"PAID": 1}, result["classification_counts"])
        self.assertEqual("NOT_PERFORMED", result["policy_check_status"])
        self.assertEqual([], result["external_actions_executed"])

    def test_lookup_is_confined_to_this_session(self):
        result = self.session.run_case("demo")
        found = self.session.lookup_receipt(result["run_id"])
        self.assertEqual({**result, "status": "FOUND"}, found)
        other = CaseSession(self.root, {"demo": "demo.json"})
        self.assertEqual("UNKNOWN_RUN", other.lookup_receipt(result["run_id"])["error_code"])
        with self.assertRaises(KeyError):
            other.get_receipt(result["run_id"])

    def test_return_values_and_event_ledger_cannot_mutate_stored_state(self):
        result = self.session.run_case("demo")
        run_id = result["run_id"]
        result["currency_totals"]["INR"]["net_received"] = "999999.00"
        result["classification_counts"]["PAID"] = 999
        report = self.session.get_receipt(run_id)
        report["invoices"][0]["net_paid"] = "999999.00"
        report["external_actions_executed"].append("invented")
        found = self.session.lookup_receipt(run_id)
        found["currency_totals"].clear()
        events = self.session.events
        events[0]["status"] = "invented"
        events.clear()
        self.assertEqual("100.00", self.session.get_receipt(run_id)["invoices"][0]["net_paid"])
        self.assertEqual("100.00", self.session.lookup_receipt(run_id)["currency_totals"]["INR"]["net_received"])
        self.assertEqual("RECONCILED", self.session.events[0]["status"])

    def test_registry_is_copied_and_identical_replays_are_safe(self):
        cases = {"demo": "demo.json", "alias": "demo.json"}
        session = CaseSession(self.root, cases)
        cases["demo"] = "missing.json"
        first = session.run_case("demo")
        self.assertEqual("RECONCILED", first["status"])
        self.assertEqual(first, session.run_case("demo"))
        alias = session.run_case("alias")
        self.assertEqual(first["run_id"], alias["run_id"])
        self.assertEqual("alias", alias["case_id"])
        self.assertEqual("demo", session.lookup_receipt(first["run_id"])["case_id"])

    def test_case_ids_are_identifiers_not_paths(self):
        invalid_ids = ("../demo", "demo.json", "nested/demo", r"C:\demo", "..", "", "x" * 65, "démo", None, [])
        for bad in invalid_ids:
            with self.subTest(identifier=bad):
                result = self.session.run_case(bad)
                self.assertEqual({"status": "ERROR", "error_code": "INVALID_CASE_ID"}, result)
        self.assertEqual("UNKNOWN_CASE", self.session.run_case("missing")["error_code"])
        self.assertEqual(len(invalid_ids) + 1, len(self.session.events))

    def test_failed_new_case_never_returns_old_success(self):
        self.write_case("invalid.json", {"private_example": "do-not-echo"})
        session = CaseSession(self.root, {"demo": "demo.json", "invalid": "invalid.json"})
        first = session.run_case("demo")
        for case_id, error in (("invalid", "INVALID_INPUT"), ("missing", "UNKNOWN_CASE")):
            failed = session.run_case(case_id)
            self.assertEqual({"status": "ERROR", "case_id": case_id, "error_code": error}, failed)
            self.assertNotIn("run_id", failed)
            self.assertNotIn("do-not-echo", json.dumps(failed))
        self.assertEqual("FOUND", session.lookup_receipt(first["run_id"])["status"])

    def test_invalid_json_duplicate_fields_and_nonutf8_are_safe_errors(self):
        for text in ('{"as_of_date":"2026-11-30","as_of_date":"2026-11-29"}', "{broken"):
            with self.subTest(text=text):
                (self.root / "broken.json").write_text(text, encoding="utf-8")
                session = CaseSession(self.root, {"broken": "broken.json"})
                self.assertEqual("INVALID_INPUT", session.run_case("broken")["error_code"])
        (self.root / "broken.json").write_bytes(b"\xff")
        self.assertEqual("INVALID_INPUT", session.run_case("broken")["error_code"])

    def test_missing_directory_absolute_and_traversal_cases_are_unavailable(self):
        outside = self.base / "outside.json"
        outside.write_text(json.dumps(self.payload), encoding="utf-8")
        session = CaseSession(self.root, {"escape": "../outside.json", "absolute": str(outside),
                                          "directory": ".", "missing": "absent.json"})
        for case_id in ("escape", "absolute", "directory", "missing"):
            with self.subTest(case=case_id):
                result = session.run_case(case_id)
                self.assertEqual({"status": "ERROR", "case_id": case_id, "error_code": "CASE_UNAVAILABLE"}, result)
                self.assertNotIn(str(self.base), json.dumps(result))

    def test_symlink_file_and_directory_escapes_are_unavailable(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "case.json").write_text(json.dumps(self.payload), encoding="utf-8")
        try:
            (self.root / "linked.json").symlink_to(outside / "case.json")
            (self.root / "linked_dir").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation is unavailable for this account")
        session = CaseSession(self.root, {"file": "linked.json", "directory": "linked_dir/case.json"})
        for case_id in ("file", "directory"):
            self.assertEqual("CASE_UNAVAILABLE", session.run_case(case_id)["error_code"])

    def test_nested_registered_case_within_root_is_supported(self):
        self.write_case("nested/case.json", self.payload)
        session = CaseSession(self.root, {"nested": "nested/case.json"})
        self.assertEqual("RECONCILED", session.run_case("nested")["status"])

    @unittest.skipUnless(os.name == "nt", "Windows junction-specific containment check")
    def test_windows_junction_escape_is_unavailable(self):
        import _winapi

        outside = self.base / "outside_junction"
        outside.mkdir()
        (outside / "case.json").write_text(json.dumps(self.payload), encoding="utf-8")
        try:
            _winapi.CreateJunction(str(outside), str(self.root / "junction"))
        except (OSError, AttributeError):
            self.skipTest("Junction creation is unavailable for this account")
        session = CaseSession(self.root, {"escape": "junction/case.json"})
        self.assertEqual("CASE_UNAVAILABLE", session.run_case("escape")["error_code"])

    def test_unknown_or_path_shaped_run_ids_are_safe_and_recorded(self):
        for run_id in ("run-" + "0" * 64, "../receipt.json", None, []):
            result = self.session.lookup_receipt(run_id)
            self.assertEqual("ERROR", result["status"])
            self.assertEqual("UNKNOWN_RUN", result["error_code"])
            with self.assertRaises(KeyError):
                self.session.get_receipt(run_id)
        self.assertEqual(4, len(self.session.events))
        self.assertTrue(all(event["tool_name"] == "get_reconciliation_receipt" for event in self.session.events))

    def test_tool_summary_is_bounded_instead_of_returning_record_rows(self):
        large = snapshot()
        large["refunds"] = []
        large["invoices"], large["payments"] = [], []
        for index in range(200):
            inv, pay = deepcopy(self.payload["invoices"][0]), deepcopy(self.payload["payments"][0])
            inv.update(invoice_id=f"I{index}", invoice_reference=f"INV-{index}")
            pay.update(payment_id=f"P{index}", invoice_reference=f"INV-{index}", amount="100.00")
            large["invoices"].append(inv)
            large["payments"].append(pay)
        self.write_case("large.json", large)
        session = CaseSession(self.root, {"large": "large.json"})
        result = session.run_case("large")
        self.assertEqual(200, result["invoice_count"])
        self.assertEqual(200, result["payment_count"])
        self.assertEqual(0, result["refund_count"])
        for name in ("invoices", "payments", "refunds", "input", "path"):
            self.assertNotIn(name, result)
        self.assertLess(len(json.dumps(result)), 6000)
        self.assertGreater(len(json.dumps(session.get_receipt(result["run_id"]))), 4 * len(json.dumps(result)))


if __name__ == "__main__":
    unittest.main()
