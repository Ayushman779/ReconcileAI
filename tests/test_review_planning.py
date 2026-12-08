import unittest
from unittest.mock import patch

from reconcile_ai.reviews.planning import _plan_actions
from reconcile_ai.reviews.questions import QuestionUnavailable


class ReviewPlanningTests(unittest.TestCase):
    def test_ollama_retry_uses_a_smaller_batch_and_preserves_generated_order(self):
        findings = {f"F{index}": {"currency": "INR", "records": []} for index in range(1, 10)}
        policy_sections = {"S1": {"currency": "INR", "text": "Review the remittance for the missing reference."}}
        recovered = {"plan": [
            {"id": "F2", "section": "S1", "step": "Locate the remittance reference"},
            {"id": "F1", "section": "S1", "step": "Review the original remittance"},
        ]}
        with patch("reconcile_ai.reviews.planning.ollama_answer_json",
                   side_effect=[QuestionUnavailable, recovered]) as model:
            plan = _plan_actions(findings, policy_sections)

        self.assertEqual(["F2", "F1"], [entry["finding"] for entry in plan])
        self.assertEqual("Locate the remittance reference", plan[0]["action"])
        self.assertEqual(["S1"], plan[0]["sections"])
        self.assertLess(len(model.call_args.args[1]["findings"]), len(findings))

    def test_wrong_scope_and_unsupported_amounts_cannot_generate_recommendations(self):
        findings = {"F1": {"currency": "INR", "records": [{"currency": "INR", "amount": "100.00"}]}}
        policy_sections = {"S1": {"currency": "USD"}, "S2": {"currency": "INR"}}
        attempts = [
            {"plan": [{"id": "F1", "section": "S1", "step": "Review the reference"}]},
            {"plan": [{"id": "F1", "section": "S2", "step": "Check INR 200.00"}]},
        ]
        with patch("reconcile_ai.reviews.planning.ollama_answer_json", side_effect=attempts):
            plan = _plan_actions(findings, policy_sections)
        self.assertEqual([{"finding": "F1", "sections": [], "action": ""}], plan)
