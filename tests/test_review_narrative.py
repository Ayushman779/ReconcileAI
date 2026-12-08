import unittest
from unittest.mock import patch

from reconcile_ai.reviews.narrative import _complete_text, _model_record_notes, generate_review_narrative


class ReviewNarrativeTests(unittest.TestCase):
    def test_incomplete_tail_is_removed_without_cutting_an_amount(self):
        self.assertEqual("The recorded net paid was INR 12000.00.",
                         _complete_text("The recorded net paid was INR 12000.00. The policies say it shouldbe"))

    def test_ollama_wording_uses_exact_receipt_facts(self):
        invoice = {"invoice_id": "I1", "invoice_reference": "INV001", "currency": "INR",
                   "classification": "PARTIALLY_PAID", "net_paid": "8000.00", "outstanding": "2000.00",
                   "days_overdue": 10, "max_payment_days_late": 0}
        second = {**invoice, "invoice_id": "I2", "invoice_reference": "INV002"}
        receipt = {"invoices": [invoice, second], "payments": [], "refunds": []}
        written = "INV001 is partially paid, with INR 8000.00 net paid and INR 2000.00 outstanding, 10 days overdue."
        second_note = written.replace("INV001", "INV002")
        with patch("reconcile_ai.reviews.narrative.ollama_answer_json",
                   side_effect=[{"N1": second_note, "N2": second_note}, {"N1": written}]) as answer:
            lines = _model_record_notes(receipt)
        self.assertEqual([written, second_note], lines)
        self.assertEqual([["N1", "N2"], ["N1"]],
                         [list(call.args[1]["records"]) for call in answer.call_args_list])

    def test_model_writes_finding_text_and_can_only_cite_the_matching_policy(self):
        receipt = {"invoices": [{"invoice_id": "A"}], "payments": [{"payment_id": "B"}], "refunds": []}
        report = {"policy_sections": [{"source_reference": "policy-a", "text": "Check the linked payment."},
                                      {"source_reference": "policy-b", "text": "Review late deposits."}],
                  "findings": [{"code": "UNPAID", "record_type": "invoice", "record_ids": ["A"], "currency": "INR", "policy_references": ["policy-a"], "policy_coverage": "CITED", "observation": "Invoice A is unpaid."},
                               {"code": "LATE_PAYMENT", "record_type": "payment", "record_ids": ["B"], "currency": "INR", "policy_references": ["policy-b"], "policy_coverage": "CITED", "observation": "Payment B arrived late."}]}
        summary = "The reviewed records need a payment check before finance can decide what to do."
        with patch("reconcile_ai.reviews.narrative._model_record_notes", return_value=[summary]), patch(
            "reconcile_ai.reviews.narrative.ollama_answer_json",
            return_value={
                "F1": {"recommendation": "Trace the matching deposit.",
                       "citations": [{"reference": "policy-a", "excerpt": "Check the linked payment."}]},
                "F2": {"recommendation": "Open the payment record.",
                       "citations": [{"reference": "policy-a", "excerpt": "Check the linked payment."}]},
            },
        ) as answer:
            explanation, steps = generate_review_narrative(receipt, report)
        self.assertEqual(summary, explanation)
        self.assertEqual(1, len(steps))
        self.assertEqual("Trace the matching deposit.", steps[0]["suggested_action"])
        self.assertEqual(["policy-a"], steps[0]["policy_references"])
        self.assertEqual(1, answer.call_count)
        evidence = answer.call_args.args[1]
        self.assertEqual({"policy-a": "Check the linked payment.", "policy-b": "Review late deposits."},
                         evidence["policy_sections"])
        self.assertEqual([["policy-a"], ["policy-b"]],
                         [finding["allowed_references"] for finding in evidence["findings"].values()])
