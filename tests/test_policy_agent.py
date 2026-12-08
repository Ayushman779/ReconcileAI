"""Application-only policy/session checks with a patched async retrieval boundary.

These tests do not simulate SDK execution or access a database/model. Native
IAT integration is checked separately against the installed SDK and services.
"""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from reconcile_ai.agents.runtime import receipt_for_events, turn_result, verify_tool_receipts
from reconcile_ai.agents.policy_session import PolicyAwareSession
from reconcile_ai.policy.database import DatabaseNotConfigured


def input_snapshot(amount="100.00"):
    return {"as_of_date": "2026-11-30",
            "invoices": [{"invoice_id": "I1", "invoice_reference": "INV-1", "customer_id": "C1",
                          "currency": "INR", "amount": "100.00", "issued_on": "2026-11-01", "due_on": "2026-11-20"}],
            "payments": [{"payment_id": "P1", "invoice_reference": "INV-1", "customer_id": "C1",
                          "currency": "INR", "amount": amount, "paid_on": "2026-11-20", "status": "SETTLED"}]}


def evidence_for(receipt, *, insufficient=False):
    return {"status": "INSUFFICIENT_EVIDENCE" if insufficient else "RETRIEVED_DEMO_POLICIES",
            "run_id": receipt["run_id"], "policy_retrieval_id": "policy-" + "b" * 64,
            "as_of_date": receipt["as_of_date"], "demo_only": True,
            "business_entity": "DEMO_ENTITY", "jurisdiction": "DEMO_ONLY",
            "corpus_id": "reconcileai-demo-policies-v1", "corpus_sha256": "a" * 64,
            "passages": [{"policy_id": "DEMO-MATCH", "version": "1.0", "section_id": "S1",
                          "source_reference": "demo://DEMO-MATCH/1.0/S1", "text": "Synthetic matching review guidance only.",
                          "similarity_score": 0.8, "source_sha256": "c" * 64, "reviewed_sha256": "d" * 64,
                          "effective_from": "2026-01-01", "effective_to": None, "scope_currency": "INR"}],
            "missing_topics": [{"currency": "INR", "topic": "MATCHING"}] if insufficient else [],
            "external_actions_executed": []}


class PolicyAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name, amount in (("demo", "100.00"), ("other", "120.00")):
            (self.root / f"{name}.json").write_text(json.dumps(input_snapshot(amount)), encoding="utf-8")
        self.session = PolicyAwareSession(self.root, {"demo": "demo.json", "other": "other.json"})
        self.calculation = self.session.run_case("demo")
        self.run_id = self.calculation["run_id"]
        self.receipt = self.session.get_receipt(self.run_id)
        self.evidence = evidence_for(self.receipt)

    async def retrieve(self, value=None):
        mock = AsyncMock(return_value=self.evidence if value is None else value)
        with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", mock):
            result = await self.session.retrieve_policies(self.run_id)
        return result, mock

    async def test_backend_receives_only_authoritative_stored_receipt(self):
        result, backend = await self.retrieve()
        backend.assert_awaited_once()
        supplied = backend.await_args.args[0]
        self.assertEqual(self.receipt, supplied)
        self.assertEqual("2026-11-30", result["as_of_date"])
        self.assertEqual("RETRIEVED_DEMO_POLICIES", result["status"])
        supplied["currency_totals"].clear()
        self.assertEqual(self.receipt, self.session.get_receipt(self.run_id))

    async def test_successful_sidecar_is_independent_of_immutable_core_receipt(self):
        result, _ = await self.retrieve()
        result["passages"][0]["text"] = "mutated return"
        self.evidence["passages"][0]["text"] = "mutated backend value"
        copy = self.session.get_policy_evidence(self.run_id)
        self.assertEqual("Synthetic matching review guidance only.", copy["passages"][0]["text"])
        copy["passages"].clear()
        self.assertEqual(1, len(self.session.get_policy_evidence(self.run_id)["passages"]))
        self.assertEqual("NOT_PERFORMED", self.session.get_receipt(self.run_id)["policy_check_status"])
        self.assertEqual([], self.session.get_receipt(self.run_id)["external_actions_executed"])

    async def test_actual_session_events_and_matching_tool_receipts_allow_completion(self):
        policy, _ = await self.retrieve()
        payloads = [("run_reconciliation", self.calculation), ("retrieve_financial_policies", policy)]
        self.assertTrue(verify_tool_receipts(payloads, self.session.events))
        result = turn_result(self.session, self.session.events, explanation="Demo policy reference DEMO-MATCH v1.0 S1.")
        self.assertEqual("COMPLETE", result["agent_status"])
        self.assertEqual(self.receipt, result["calculation_receipt"])
        self.assertEqual("RETRIEVED_DEMO_POLICIES", result["policy_retrieval_status"])
        self.assertEqual("NOT_PERFORMED", result["policy_check_status"])
        self.assertEqual("NOT_EVALUATED", result["explanation_verification"])

    def test_calculation_without_policy_evidence_does_not_claim_complete(self):
        result = turn_result(self.session, self.session.events, explanation="No unsupported completion.")
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertEqual(self.receipt, result["calculation_receipt"])
        self.assertIsNone(result["policy_evidence"])
        self.assertIsNone(result["model_explanation"])

    async def test_insufficient_structured_topics_preserve_partial_evidence_and_core(self):
        partial = evidence_for(self.receipt, insufficient=True)
        returned, _ = await self.retrieve(partial)
        self.assertEqual("INSUFFICIENT_EVIDENCE", returned["status"])
        result = turn_result(self.session, self.session.events, explanation="Incomplete policy evidence.")
        self.assertEqual("POLICY_EVIDENCE_INSUFFICIENT", result["error_code"])
        self.assertEqual(partial["missing_topics"], result["policy_evidence"]["missing_topics"])
        self.assertEqual("INSUFFICIENT_EVIDENCE", result["policy_retrieval_status"])
        self.assertEqual(self.receipt, result["calculation_receipt"])

    async def test_no_passages_is_valid_insufficient_evidence(self):
        partial = evidence_for(self.receipt, insufficient=True)
        partial["passages"] = []
        result, _ = await self.retrieve(partial)
        self.assertEqual("INSUFFICIENT_EVIDENCE", result["status"])
        self.assertEqual("POLICY_EVIDENCE_INSUFFICIENT", turn_result(self.session, self.session.events)["error_code"])

    async def test_unknown_run_does_not_call_backend_or_echo_paths(self):
        with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", AsyncMock()) as backend:
            for identifier in ("run-" + "0" * 64, "../private.env", None, []):
                result = await self.session.retrieve_policies(identifier)
                self.assertEqual("UNKNOWN_RUN", result["error_code"])
                self.assertNotIn("private.env", json.dumps(result))
        backend.assert_not_awaited()

    async def test_backend_errors_are_safe_and_preserve_successful_calculation(self):
        for exception, code in ((DatabaseNotConfigured(), "POLICY_DATABASE_NOT_CONFIGURED"),
                                (ValueError("private-diagnostic"), "INVALID_POLICY_EVIDENCE"),
                                (RuntimeError("private-diagnostic"), "POLICY_RETRIEVAL_FAILED")):
            with self.subTest(kind=type(exception).__name__):
                before = len(self.session.events)
                with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", AsyncMock(side_effect=exception)):
                    result = await self.session.retrieve_policies(self.run_id)
                self.assertEqual(code, result["error_code"])
                self.assertNotIn("private-diagnostic", json.dumps(result))
                self.assertEqual(1, len(self.session.events) - before)
                final = turn_result(self.session, self.session.events)
                self.assertEqual("TOOL_FAILURE", final["error_code"])
                self.assertEqual("ERROR", final["policy_retrieval_status"])
                self.assertEqual(self.receipt, final["calculation_receipt"])

    async def test_failed_refresh_does_not_reuse_previous_evidence(self):
        await self.retrieve()
        with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", AsyncMock(side_effect=RuntimeError("omitted"))):
            result = await self.session.retrieve_policies(self.run_id)
        self.assertEqual("ERROR", result["status"])
        self.assertIsNone(self.session.get_policy_evidence(self.run_id))
        self.assertEqual(self.receipt, self.session.get_receipt(self.run_id))

    async def test_previous_turn_evidence_does_not_satisfy_new_turn_gate(self):
        await self.retrieve()
        start = len(self.session.events)
        self.session.run_case("demo")
        result = turn_result(self.session, self.session.events[start:])
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertIsNone(result["policy_evidence"])

    async def test_policy_for_another_run_cannot_replace_current_calculation(self):
        start = len(self.session.events)
        other = self.session.run_case("other")
        await self.retrieve()
        events = self.session.events[start:]
        selected = receipt_for_events(self.session, events)
        self.assertEqual(other["run_id"], selected["run_id"])
        result = turn_result(self.session, events)
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertEqual(other["run_id"], result["calculation_receipt"]["run_id"])
        self.assertIsNone(result["policy_evidence"])

    async def test_policy_only_current_turn_can_select_existing_owned_run(self):
        start = len(self.session.events)
        await self.retrieve()
        result = turn_result(self.session, self.session.events[start:], explanation="Synthetic evidence only.")
        self.assertEqual("COMPLETE", result["agent_status"])
        self.assertEqual(self.run_id, result["calculation_receipt"]["run_id"])

    async def test_tool_confirmation_requires_exact_retrieval_identifier(self):
        result, _ = await self.retrieve()
        altered = deepcopy(result)
        altered["policy_retrieval_id"] = "policy-" + "0" * 64
        self.assertFalse(verify_tool_receipts([("run_reconciliation", self.calculation),
                                             ("retrieve_financial_policies", altered)], self.session.events))

    async def test_rejects_wrong_scope_date_identity_actions_and_unbounded_payloads(self):
        bad_values = []
        for changes in ({"run_id": "run-" + "0" * 64}, {"as_of_date": "2026-12-01"},
                        {"demo_only": False}, {"business_entity": "OTHER"}, {"jurisdiction": "OTHER"},
                        {"corpus_sha256": "invalid"}, {"external_actions_executed": ["refund"]},
                        {"missing_topics": ["unstructured"]}):
            bad_values.append({**deepcopy(self.evidence), **changes})
        too_many = deepcopy(self.evidence); too_many["passages"] *= 9; bad_values.append(too_many)
        oversized = deepcopy(self.evidence); oversized["passages"][0]["text"] = "x" * 701; bad_values.append(oversized)
        nonfinite = deepcopy(self.evidence); nonfinite["passages"][0]["similarity_score"] = float("nan"); bad_values.append(nonfinite)
        for value in bad_values:
            with self.subTest(case=len(value["passages"])):
                result, _ = await self.retrieve(value)
                self.assertEqual("INVALID_POLICY_EVIDENCE", result["error_code"])
                self.assertIsNone(self.session.get_policy_evidence(self.run_id))
                self.assertEqual(self.receipt, self.session.get_receipt(self.run_id))

    async def test_unknown_extra_backend_fields_are_not_forwarded_to_model(self):
        value = deepcopy(self.evidence)
        value["internal_path"] = "private-path"
        value["passages"][0]["internal_diagnostic"] = "private-diagnostic"
        result, _ = await self.retrieve(value)
        self.assertNotIn("private-path", json.dumps(result))
        self.assertNotIn("private-diagnostic", json.dumps(result))

    async def test_deduplicated_passage_topic_coverage_is_preserved_without_aliasing(self):
        value = deepcopy(self.evidence)
        value["passages"][0]["topics"] = ["PARTIAL_PAYMENT", "UNPAID"]
        result, _ = await self.retrieve(value)
        self.assertEqual(["PARTIAL_PAYMENT", "UNPAID"], result["passages"][0]["topics"])
        result["passages"][0]["topics"].append("mutated-return")
        value["passages"][0]["topics"].clear()
        self.assertEqual(["PARTIAL_PAYMENT", "UNPAID"],
                         self.session.get_policy_evidence(self.run_id)["passages"][0]["topics"])

    async def test_topic_coverage_rejects_unbounded_or_untyped_lists(self):
        for topics in ("PARTIAL_PAYMENT", [], ["PARTIAL_PAYMENT"] * 2, ["x"] * 17, [123], ["x" * 81]):
            value = deepcopy(self.evidence)
            value["passages"][0]["topics"] = topics
            result, _ = await self.retrieve(value)
            self.assertEqual("INVALID_POLICY_EVIDENCE", result["error_code"])


if __name__ == "__main__":
    unittest.main()
