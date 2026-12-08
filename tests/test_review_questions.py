import asyncio
import unittest
from unittest.mock import patch

from reconcile_ai.reviews.questions import (
    UNVERIFIED_AMOUNTS, UNVERIFIED_FACTS, QuestionUnavailable, _ask_ollama, _clean_answer_text, _generate_answer,
    _unsupported_amounts, answer_question, question_evidence,
)


class ReviewQuestionTests(unittest.TestCase):
    @staticmethod
    def _agent_lookup(*labels):
        def choose(_instruction, request, _schema, **_settings):
            return {"lookups": [key for key, source in request["catalog"].items()
                                if source["label"] in labels] + ["UNKNOWN_SOURCE"]}
        return choose

    def test_source_metadata_is_removed_from_follow_up_prose(self):
        source = "Invoice I101 (INV101)"
        sentence = "The invoice shows INR 12,000.00 net paid."
        self.assertEqual(sentence, _clean_answer_text(sentence + " {" + source + " {", [source]))
        self.assertEqual(sentence, _clean_answer_text(sentence + "\nSources: " + source, [source]))
        self.assertEqual(sentence, _clean_answer_text(sentence + " " + sentence, [source]))

    def setUp(self):
        self.invoice = {"invoice_id": "I101", "invoice_reference": "INV101", "currency": "INR", "gross_paid": "14000.00",
                        "net_paid": "12000.00", "refunded": "2000.00", "outstanding": "0.00", "classification": "PAID"}
        self.other = {**self.invoice, "invoice_id": "I105", "invoice_reference": "INV105", "outstanding": "6000.00"}
        self.payment = {"payment_id": "P101", "invoice_reference": "INV101", "invoice_id": "I101",
                        "currency": "INR", "amount": "14000.00"}
        self.refund = {"refund_id": "R101", "payment_id": "P101", "invoice_id": "I101",
                       "currency": "INR", "amount": "2000.00"}
        self.snapshot = {"invoices": [self.invoice, self.other], "payments": [self.payment], "refunds": [self.refund]}
        self.receipt = {**self.snapshot, "as_of_date": "2026-11-30", "issues": [], "external_actions_executed": [],
                        "currency_totals": {"INR": {"net_received": "54250.00", "outstanding": "8000.00"}}}

    def test_refund_question_routes_to_ollama_with_exact_linked_receipt_fields(self):
        review = {"status": "COMPLETE", "result": {"calculation_receipt": self.receipt}}
        question = "How did refund R101 affect invoice INV101?"
        model_answer = {"answer": "Answer supplied by Ollama", "sources": ["Refund R101", "Invoice I101 (INV101)"]}
        with patch("reconcile_ai.reviews.planning.approved_sections", return_value={}), \
             patch("reconcile_ai.reviews.questions.ollama_answer_json", side_effect=self._agent_lookup(
                 "Invoice I101 (INV101)", "Payment P101", "Refund R101")), \
             patch("reconcile_ai.reviews.questions._ask_ollama", return_value=model_answer) as model:
            reply = asyncio.run(answer_question(review, self.snapshot, question, asyncio.Lock()))
        model.assert_called_once()
        asked, evidence = model.call_args.args
        self.assertEqual(question, asked)
        self.assertEqual(model_answer, reply)
        self.assertEqual("P101", evidence["Refund R101"]["payment_id"])
        self.assertEqual("I101", evidence["Payment P101"]["invoice_id"])
        self.assertEqual("12000.00", evidence["Invoice I101 (INV101)"]["net_paid"])
        self.assertEqual("0.00", evidence["Invoice I101 (INV101)"]["outstanding"])
        self.assertNotIn("Review totals", evidence)
        self.assertNotIn("Invoice I105 (INV105)", evidence)

    def test_agent_can_add_a_policy_to_the_named_refund_and_its_linked_records(self):
        policy = {"policy_id": "OVR-001", "version": "1.0", "section_id": "2", "scope_currency": "INR",
                  "title": "Overpayments", "heading": "Refund review", "text": "Review linked refund records."}
        label = "Policy OVR-001 v1.0 §2"
        with patch("reconcile_ai.reviews.planning.approved_sections", return_value={("INR", "approved-policy"): policy}), \
             patch("reconcile_ai.reviews.questions.ollama_answer_json",
                   side_effect=self._agent_lookup("Refund R101", label)):
            evidence = question_evidence(self.receipt, self.snapshot, "Which policy applies to refund R101?")
        self.assertEqual({"Refund R101", "Payment P101", "Invoice I101 (INV101)", label}, set(evidence))
        self.assertEqual(policy["text"], evidence[label])

    def test_named_refund_can_use_its_receipt_chain_when_lookup_planning_times_out(self):
        with patch("reconcile_ai.reviews.planning.approved_sections", return_value={}), \
             patch("reconcile_ai.reviews.questions.ollama_answer_json", side_effect=QuestionUnavailable):
            evidence = question_evidence(self.receipt, self.snapshot, "How did R101 affect INV101?")
        self.assertEqual({"Refund R101", "Payment P101", "Invoice I101 (INV101)"}, set(evidence))

    def test_ollama_failure_does_not_return_a_preset_refund_answer(self):
        review = {"status": "COMPLETE", "result": {"calculation_receipt": self.receipt}}
        with patch("reconcile_ai.reviews.questions.question_evidence", return_value={"Refund R101": self.refund}), \
             patch("reconcile_ai.reviews.questions._ask_ollama", side_effect=QuestionUnavailable), \
             self.assertRaises(QuestionUnavailable):
            asyncio.run(answer_question(review, self.snapshot, "How did R101 affect INV101?", asyncio.Lock()))

    def test_amount_references_insert_the_exact_amount_and_add_its_source(self):
        invoice = "Invoice I101 (INV101)"

        def draft(_instruction, request, _schema, **_settings):
            selected = request["evidence"]
            refund = selected["Refund R101"]["amount"]["ref"]
            net_paid = selected[invoice]["net_paid"]["ref"]
            return {"answer": f"R101 refunded {refund}. INV101 has net_paid of INR 12,000.00 {net_paid}.",
                    "sources": [invoice]}

        with patch("reconcile_ai.reviews.questions.ollama_answer_json", side_effect=draft):
            reply = _generate_answer("How did R101 affect INV101?", {invoice: self.invoice, "Refund R101": self.refund},
                                     None, 10)
        self.assertEqual("R101 refunded INR 2000.00. INV101 has net paid of INR 12,000.00.", reply["answer"])
        self.assertEqual([invoice, "Refund R101"], reply["sources"])

    def test_checks_amounts_against_cited_currency_and_leaves_dates_alone(self):
        amounts = _unsupported_amounts("On 2026-11-23, net paid was ₹10,000.00 and the balance was INR 0.00.", [self.invoice])
        self.assertEqual(["₹10,000.00"], amounts)
        self.assertEqual([], _unsupported_amounts("Net paid was 12,000.00 INR. The policy section is §2.01.", [self.invoice]))
        self.assertEqual(["USD 12000"], _unsupported_amounts("The amount is USD 12000.", [self.invoice]))
        self.assertEqual([], _unsupported_amounts("This represents 85.71%.", [self.invoice]))

    def test_invalid_draft_retries_with_evidence_feedback_and_returns_model_wording(self):
        evidence = {"Invoice I101 (INV101)": self.invoice}
        wrong = {"answer": "After the refund, ₹10,000.00 remained paid.", "sources": list(evidence)}
        corrected = {"answer": "The invoice shows ₹12,000.00 net paid.", "sources": list(evidence)}
        with patch("reconcile_ai.reviews.questions._generate_answer", side_effect=[wrong, corrected]) as model, \
             patch("reconcile_ai.reviews.questions._verify_answer", return_value=(True, "")):
            self.assertEqual(corrected, _ask_ollama("What is the effect of the refund?", evidence))
        self.assertEqual(["₹10,000.00"], model.call_args.args[2]["amounts_missing_from_cited_records"])

        with patch("reconcile_ai.reviews.questions._generate_answer", side_effect=[wrong, wrong]):
            self.assertEqual({"answer": UNVERIFIED_AMOUNTS, "sources": []}, _ask_ollama("What is the effect of the refund?", evidence))

    def test_correct_amounts_do_not_validate_an_invented_balance_history(self):
        evidence = {"Invoice I101 (INV101)": self.invoice, "Refund R101": self.refund}
        wrong = {"answer": "The outstanding balance was reduced from INR 0.00 to INR 0.00.", "sources": list(evidence)}
        corrected = {"answer": "The refund was INR 2000.00. The current outstanding balance is INR 0.00.",
                     "sources": list(evidence)}
        with patch("reconcile_ai.reviews.questions._generate_answer", side_effect=[wrong, corrected]) as model, \
             patch("reconcile_ai.reviews.questions._verify_answer", return_value=(True, "")):
            self.assertEqual(corrected, _ask_ollama("What is the effect of the refund?", evidence))
        self.assertIn("balance_and_status", model.call_args.args[2])

    def test_allocation_balance_and_payment_questions_use_ollama_with_computed_facts(self):
        overpaid = {**self.invoice, "invoice_id": "I103", "invoice_reference": "INV103", "classification": "OVERPAID",
                    "amount": "15000.00", "gross_paid": "30000.00", "net_paid": "30000.00", "refunded": "0.00",
                    "excess": "15000.00", "days_overdue": 0, "max_payment_days_late": 0, "payment_ids": ["P103", "P104"]}
        unpaid = {**overpaid, "invoice_id": "I105", "invoice_reference": "INV105", "classification": "UNPAID",
                  "amount": "6000.00", "gross_paid": "0.00", "net_paid": "0.00", "outstanding": "6000.00",
                  "excess": "0.00", "days_overdue": 10, "payment_ids": []}
        unallocated = {**self.payment, "payment_id": "P106", "invoice_id": None, "invoice_reference": None,
                       "review_reason": "MISSING_INVOICE_REFERENCE", "potential_duplicate": False}
        receipt = {**self.receipt, "invoices": [overpaid, unpaid], "payments": [unallocated]}
        review = {"status": "COMPLETE", "result": {"calculation_receipt": receipt}}
        checks = [
            ("Why was payment P106 left unallocated?", "Payment P106", "allocation_reason", "missing invoice reference",
             "Payment P106 lacks an invoice reference."),
            ("Why is INV103 overpaid?", "Invoice I103 (INV103)", "net_paid_compared_with_billed_amount", "greater",
             "INV103 was overpaid by INR 15000.00."),
            ("Did INV105 receive any payment?", "Invoice I105 (INV105)", "has_settled_allocated_payment", False,
             "INV105 had no settled payment allocated to it."),
        ]
        for question, source, field, value, draft in checks:
            with self.subTest(question=question), \
                 patch("reconcile_ai.reviews.planning.approved_sections", return_value={}), \
                 patch("reconcile_ai.reviews.questions.ollama_answer_json", side_effect=[
                     {"lookups": []}, {"answer": draft, "sources": [source]}, {"verified": True, "reason": ""},
                 ]) as model:
                reply = asyncio.run(answer_question(review, self.snapshot, question, asyncio.Lock()))
                self.assertEqual({"answer": draft, "sources": [source]}, reply)
                self.assertEqual(3, model.call_count)
                self.assertEqual(value, model.call_args_list[1].args[1]["evidence"][source][field])
                self.assertEqual(value, model.call_args_list[2].args[1]["cited_evidence"][source][field])

    def test_unsupported_comparison_with_real_amounts_is_withheld(self):
        source = "Invoice I101 (INV101)"
        draft = {"answer": "INR 12000.00 is greater than INR 12000.00.", "sources": [source]}
        with patch("reconcile_ai.reviews.questions._generate_answer", return_value=draft) as model, \
             patch("reconcile_ai.reviews.questions._verify_answer", return_value=(False, "The amounts are equal.")):
            reply = _ask_ollama("Is the net paid amount higher?", {source: self.invoice})
        self.assertEqual({"answer": UNVERIFIED_FACTS, "sources": []}, reply)
        self.assertEqual("The amounts are equal.", model.call_args.args[2]["unsupported_claim"])
