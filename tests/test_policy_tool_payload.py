"""Actual SDK Lambda serialization with patched application retrieval only."""

from importlib import metadata
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch


try:
    HAS_AGENT = metadata.version("iat-agent-sdk") == "2.6.3"
except metadata.PackageNotFoundError:
    HAS_AGENT = False


@unittest.skipUnless(HAS_AGENT, "IAT Agent SDK is not installed in this interpreter")
class CompactPolicyToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from reconcile_ai.agents.tools import RetrieveFinancialPolicies
        from reconcile_ai.agents.policy_session import PolicyAwareSession

        self.tool_class = RetrieveFinancialPolicies
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        payload = {"as_of_date": "2026-11-30", "invoices": [{"invoice_id": "I1", "invoice_reference": "INV-1",
                   "customer_id": "C1", "currency": "INR", "amount": "100.00",
                   "issued_on": "2026-11-01", "due_on": "2026-11-20"}], "payments": []}
        (root / "demo.json").write_text(json.dumps(payload), encoding="utf-8")
        self.session = PolicyAwareSession(root, {"demo": "demo.json"})
        self.run_id = self.session.run_case("demo")["run_id"]
        self.evidence = {"status": "RETRIEVED_DEMO_POLICIES", "run_id": self.run_id,
            "policy_retrieval_id": "policy-" + "a" * 64, "as_of_date": "2026-11-30",
            "demo_only": True, "business_entity": "DEMO_ENTITY", "jurisdiction": "DEMO_ONLY",
            "corpus_id": "reconcileai-demo-policies-v1", "corpus_sha256": "b" * 64,
            "passages": [{"policy_id": "DEMO-PAY", "version": "1.0", "section_id": "S2",
                "source_reference": "demo://DEMO-PAY/1.0/S2", "text": "Demo only: review unpaid invoices.",
                "topics": ["PARTIAL_PAYMENT", "UNPAID"], "similarity_score": 0.9,
                "source_sha256": "c" * 64, "reviewed_sha256": "d" * 64,
                "effective_from": "2026-01-01", "effective_to": None, "scope_currency": "INR"}],
            "missing_topics": [], "external_actions_executed": []}

    async def test_model_payload_is_compact_and_full_sidecar_remains_authoritative(self):
        with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", AsyncMock(return_value=self.evidence)):
            result = json.loads(await self.tool_class(config=self.session)(run_id=self.run_id))
        self.assertEqual({"status", "run_id", "policy_retrieval_id", "demo_only", "missing_topics",
                          "external_actions_executed", "passages"}, set(result))
        self.assertEqual({"text", "topics"}, set(result["passages"][0]))
        stored = self.session.get_policy_evidence(self.run_id)
        self.assertEqual(self.evidence, stored)
        self.assertIn("similarity_score", stored["passages"][0])
        self.assertIn("corpus_sha256", stored)
        self.assertEqual("NOT_PERFORMED", self.session.get_receipt(self.run_id)["policy_check_status"])

    async def test_safe_errors_are_not_reformatted_into_success_envelopes(self):
        with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", AsyncMock(side_effect=RuntimeError("private-error"))):
            result = json.loads(await self.tool_class(config=self.session)(run_id=self.run_id))
        self.assertEqual({"status": "ERROR", "run_id": self.run_id, "error_code": "POLICY_RETRIEVAL_FAILED"}, result)
        self.assertNotIn("next_step", result)
        self.assertNotIn("private-error", json.dumps(result))

    async def test_insufficient_evidence_keeps_its_status_and_missing_topics(self):
        self.evidence["status"] = "INSUFFICIENT_EVIDENCE"
        self.evidence["missing_topics"] = [{"currency": "INR", "topic": "OVERDUE_BALANCE"}]
        with patch("reconcile_ai.agents.policy_session._retrieve_for_receipt", AsyncMock(return_value=self.evidence)):
            result = json.loads(await self.tool_class(config=self.session)(run_id=self.run_id))
        self.assertEqual("INSUFFICIENT_EVIDENCE", result["status"])
        self.assertEqual(self.evidence["missing_topics"], result["missing_topics"])
        self.assertEqual(self.evidence, self.session.get_policy_evidence(self.run_id))


if __name__ == "__main__":
    unittest.main()
