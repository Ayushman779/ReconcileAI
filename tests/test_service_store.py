"""Durable owner isolation and atomic reservations using temporary SQLite only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.api.storage import ServiceStore, StoreConflict, StoreInputError, StoreNotFound


def snapshot(amount="100.00"):
    return {"as_of_date": "2026-11-30",
            "invoices": [{"invoice_id": "I1", "invoice_reference": "INV-1", "customer_id": "SYNTHETIC-C1",
                          "currency": "INR", "amount": "100.00", "issued_on": "2026-11-01", "due_on": "2026-11-20"}],
            "payments": [{"payment_id": "P1", "invoice_reference": "INV-1", "customer_id": "SYNTHETIC-C1",
                          "currency": "INR", "amount": amount, "paid_on": "2026-11-20", "status": "SETTLED"}],
            "refunds": []}


class ServiceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "private-data" / "service.sqlite3"
        self.store = ServiceStore(self.path)
        self.payload = snapshot()
        self.case = self.store.create_case("owner-a", self.payload)

    def reserve(self, key="request-1"):
        return self.store.reserve_run("owner-a", self.case["case_id"], key)

    def result(self, payload=None, *, status="COMPLETE"):
        receipt = reconcile(self.payload if payload is None else payload)
        return {"agent_status": status, "error_code": None if status == "COMPLETE" else "AGENT_TIMEOUT",
                "calculation_receipt": receipt, "model_explanation": "Synthetic result." if status == "COMPLETE" else None,
                "policy_evidence": {"run_id": receipt["run_id"], "demo_only": True},
                "external_actions_executed": []}

    def test_case_is_validated_normalized_and_durable(self):
        payload = snapshot()
        payload["invoices"][0]["invoice_reference"] = " INV-1 "
        created = self.store.create_case("owner-a", payload)
        self.assertRegex(created["case_id"], r"^case-[0-9a-f]{32}$")
        self.assertTrue(created["created_at"].endswith("Z"))
        self.assertNotIn("payload", created)
        reopened = ServiceStore(self.path)
        stored = reopened.get_case("owner-a", created["case_id"])
        self.assertEqual("INV-1", stored["payload"]["invoices"][0]["invoice_reference"])
        expected = reconcile(stored["payload"])
        self.assertEqual(expected["input_sha256"], created["input_sha256"])
        self.assertEqual(expected["run_id"], created["engine_run_id"])

    def test_unknown_and_other_owner_cases_and_runs_are_indistinguishable(self):
        run = self.reserve()
        pairs = [lambda: self.store.get_case("owner-b", self.case["case_id"]),
                 lambda: self.store.get_case("owner-b", "case-" + "0" * 32),
                 lambda: self.store.get_run("owner-b", run["execution_id"]),
                 lambda: self.store.get_run("owner-b", "exec-" + "0" * 32),
                 lambda: self.store.reserve_run("owner-b", self.case["case_id"], "request-1"),
                 lambda: self.store.complete_run("owner-b", run["execution_id"], self.result())]
        messages = []
        for operation in pairs:
            with self.assertRaises(StoreNotFound) as caught:
                operation()
            messages.append(str(caught.exception))
        self.assertEqual(1, len(set(messages)))
        self.assertEqual("PENDING", self.store.get_run("owner-a", run["execution_id"])["status"])

    def test_owner_queries_are_parameterized(self):
        other = self.store.create_case("owner' OR 1=1 --", snapshot("80.00"))
        with self.assertRaises(StoreNotFound):
            self.store.get_case("owner' OR 1=1 --", self.case["case_id"])
        self.assertEqual(other["case_id"], self.store.get_case("owner' OR 1=1 --", other["case_id"])["case_id"])

    def test_replayed_key_reserves_only_one_execution_without_resetting_state(self):
        first, second = self.reserve(), self.reserve()
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["execution_id"], second["execution_id"])
        self.assertEqual("PENDING", second["status"])
        finished = self.store.complete_run("owner-a", first["execution_id"], self.result())
        replayed = self.reserve()
        self.assertTrue(replayed["reused"])
        self.assertEqual("COMPLETE", replayed["status"])
        self.assertEqual(finished["result"], replayed["result"])
        self.assertEqual(finished["updated_at"], replayed["updated_at"])

    def test_find_run_is_read_only_and_returns_independent_replay_snapshot(self):
        self.assertIsNone(self.store.find_run("owner-a", self.case["case_id"], "not-yet-reserved"))
        created = self.reserve("not-yet-reserved")
        self.assertFalse(created["reused"])
        found = self.store.find_run("owner-a", self.case["case_id"], "not-yet-reserved")
        self.assertTrue(found["reused"])
        self.assertEqual(created["execution_id"], found["execution_id"])
        found["payload"]["payments"].clear()
        self.assertEqual(self.payload, self.store.find_run("owner-a", self.case["case_id"], "not-yet-reserved")["payload"])

    def test_find_run_enforces_case_ownership_and_idempotency_target(self):
        self.reserve()
        with self.assertRaises(StoreNotFound):
            self.store.find_run("owner-b", self.case["case_id"], "request-1")
        other = self.store.create_case("owner-a", snapshot("80.00"))
        with self.assertRaises(StoreConflict):
            self.store.find_run("owner-a", other["case_id"], "request-1")
        with self.assertRaises(StoreInputError):
            self.store.find_run("owner-a", other["case_id"], "not a valid key")

    def test_same_key_for_different_owned_case_is_conflict_and_other_owner_is_independent(self):
        first = self.reserve()
        other = self.store.create_case("owner-a", snapshot("80.00"))
        with self.assertRaises(StoreConflict):
            self.store.reserve_run("owner-a", other["case_id"], "request-1")
        foreign = self.store.create_case("owner-b", self.payload)
        independent = self.store.reserve_run("owner-b", foreign["case_id"], "request-1")
        self.assertNotEqual(first["execution_id"], independent["execution_id"])

    def test_concurrent_identical_reservations_have_one_execution_winner(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.reserve("simultaneous"), range(12)))
        self.assertEqual(1, len({row["execution_id"] for row in results}))
        self.assertEqual(1, sum(not row["reused"] for row in results))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0])

    def test_snapshots_and_results_cannot_be_mutated_through_callers(self):
        original = deepcopy(self.payload)
        self.payload["invoices"][0]["amount"] = "999.00"
        case = self.store.get_case("owner-a", self.case["case_id"])
        self.assertEqual(original, case["payload"])
        case["payload"]["invoices"].clear()
        run = self.reserve()
        run["payload"]["payments"].clear()
        self.assertEqual(original, self.reserve()["payload"])
        result = self.result(original)
        completed = self.store.complete_run("owner-a", run["execution_id"], result)
        result["calculation_receipt"]["currency_totals"].clear()
        completed["result"]["calculation_receipt"]["invoices"].clear()
        saved = self.store.get_run("owner-a", run["execution_id"])
        self.assertEqual(reconcile(original), saved["result"]["calculation_receipt"])

    def test_completed_and_error_results_are_durable_and_terminal(self):
        run = self.reserve()
        expected = self.result()
        first = self.store.complete_run("owner-a", run["execution_id"], expected)
        again = self.store.complete_run("owner-a", run["execution_id"], deepcopy(expected))
        self.assertEqual(first, again)
        conflicting = deepcopy(expected); conflicting["model_explanation"] = "Different outcome."
        with self.assertRaises(StoreConflict):
            self.store.complete_run("owner-a", run["execution_id"], conflicting)
        with self.assertRaises(StoreConflict):
            self.store.fail_run("owner-a", run["execution_id"], "AGENT_TIMEOUT")
        failed_run = self.reserve("request-2")
        partial = self.result(status="ERROR")
        failed = self.store.complete_run("owner-a", failed_run["execution_id"], partial)
        self.assertEqual("ERROR", failed["status"])
        self.assertEqual(partial, ServiceStore(self.path).get_run("owner-a", failed_run["execution_id"])["result"])

    def test_pending_survives_reopen_until_explicit_startup_recovery(self):
        pending = self.reserve()
        foreign_case = self.store.create_case("owner-b", snapshot())
        foreign = self.store.reserve_run("owner-b", foreign_case["case_id"], "pending")
        terminal = self.reserve("finished")
        self.store.complete_run("owner-a", terminal["execution_id"], self.result())
        reopened = ServiceStore(self.path)
        self.assertEqual("PENDING", reopened.get_run("owner-a", pending["execution_id"])["status"])
        self.assertTrue(reopened.reserve_run("owner-a", self.case["case_id"], "request-1")["reused"])
        self.assertEqual(2, reopened.mark_interrupted_runs())
        self.assertEqual(0, reopened.mark_interrupted_runs())
        for owner, identifier in (("owner-a", pending["execution_id"]), ("owner-b", foreign["execution_id"])):
            row = reopened.get_run(owner, identifier)
            self.assertEqual("ERROR", row["status"])
            self.assertEqual("INTERRUPTED", row["error_code"])
            self.assertEqual("INTERRUPTED", row["result"]["error_code"])
        self.assertEqual("COMPLETE", reopened.get_run("owner-a", terminal["execution_id"])["status"])
        self.assertEqual(self.payload, reopened.get_case("owner-a", self.case["case_id"])["payload"])
        replay = reopened.reserve_run("owner-a", self.case["case_id"], "request-1")
        self.assertTrue(replay["reused"])
        self.assertEqual("ERROR", replay["status"])

    def test_invalid_case_crosslinks_conflicts_and_refund_limits_do_not_write(self):
        invalid = []
        payload = snapshot(); payload["payments"].append({**payload["payments"][0], "amount": "110.00"}); invalid.append(payload)
        payload = snapshot(); payload["refunds"] = [{"refund_id": "R1", "payment_id": "UNKNOWN", "currency": "INR",
            "amount": "10.00", "refunded_on": "2026-11-25", "status": "SETTLED"}]; invalid.append(payload)
        payload = snapshot(); payload["refunds"] = [{"refund_id": "R1", "payment_id": "P1", "currency": "INR",
            "amount": "100.01", "refunded_on": "2026-11-25", "status": "SETTLED"}]; invalid.append(payload)
        for payload in invalid:
            with self.assertRaises(StoreInputError):
                self.store.create_case("owner-a", payload)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0])

    def test_wrong_receipt_hash_run_or_policy_run_is_rejected_without_state_change(self):
        run = self.reserve()
        variants = []
        result = self.result(); result["calculation_receipt"]["input_sha256"] = "0" * 64; variants.append(result)
        result = self.result(); result["calculation_receipt"]["run_id"] = "run-" + "0" * 64; variants.append(result)
        result = self.result(); result["policy_evidence"]["run_id"] = "run-" + "0" * 64; variants.append(result)
        result = self.result(); result["calculation_receipt"] = None; variants.append(result)
        for result in variants:
            with self.assertRaises(StoreConflict):
                self.store.complete_run("owner-a", run["execution_id"], result)
            self.assertEqual("PENDING", self.store.get_run("owner-a", run["execution_id"])["status"])

    def test_early_failure_needs_no_calculation_receipt_and_uses_safe_code(self):
        run = self.reserve()
        row = self.store.fail_run("owner-a", run["execution_id"], "AGENT_SETUP_FAILED")
        self.assertEqual("ERROR", row["status"])
        self.assertEqual("AGENT_SETUP_FAILED", row["error_code"])
        self.assertEqual([], row["result"]["external_actions_executed"])
        for code in ("raw error with customer details", "", None):
            with self.assertRaises(StoreInputError):
                self.store.fail_run("owner-a", run["execution_id"], code)

    def test_invalid_identifiers_keys_and_nonjson_results_fail_safely(self):
        for identifier in ("../private.env", None, [], "case-incorrect"):
            with self.assertRaises(StoreNotFound):
                self.store.get_case("owner-a", identifier)
        for key in ("", "has whitespace", "x" * 129, None, []):
            with self.assertRaises(StoreInputError):
                self.store.reserve_run("owner-a", self.case["case_id"], key)
        run = self.reserve()
        for result in ({"agent_status": "UNKNOWN"}, {"agent_status": "ERROR", "number": float("nan")}):
            with self.assertRaises(StoreInputError):
                self.store.complete_run("owner-a", run["execution_id"], result)
        self.assertEqual("PENDING", self.store.get_run("owner-a", run["execution_id"])["status"])

    def test_repr_and_safe_errors_do_not_reveal_payload_or_database_location(self):
        text = repr(self.store)
        self.assertNotIn("SYNTHETIC-C1", text)
        self.assertNotIn(str(self.path), text)
        with self.assertRaises(StoreNotFound) as caught:
            self.store.get_case("other-owner", self.case["case_id"])
        self.assertNotIn(self.case["case_id"], str(caught.exception))
        self.assertNotIn("owner", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
