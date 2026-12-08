"""Application-helper tests; these do not verify or emulate the IAT SDK.

Only package metadata is mocked. No SDK classes or model responses are faked.
"""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from reconcile_ai.agents import runtime


class ReceiptStore:
    """Small application-level receipt fixture, not an SDK implementation."""

    def __init__(self, receipts, policies=None):
        self.receipts = receipts
        self.policies = policies or {}
        self.lookups = []

    def get_receipt(self, run_id):
        self.lookups.append(run_id)
        return self.receipts[run_id]

    def get_policy_evidence(self, run_id):
        return self.policies.get(run_id)


def event(tool="run_reconciliation", status="RECONCILED", run_id="run-current"):
    return {"tool_name": tool, "status": status, "run_id": run_id}


def policy_event(run_id="run-current", retrieval_id="policy-current", status="RETRIEVED_DEMO_POLICIES"):
    return {**event("retrieve_financial_policies", status, run_id), "policy_retrieval_id": retrieval_id}


class ConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = json.loads(runtime.CONFIG_PATH.read_text(encoding="utf-8"))

    def load_fixture(self, config, case_ids=("demo",)):
        with tempfile.TemporaryDirectory(prefix="reconcile-config-test-") as directory:
            path = Path(directory) / "agent_config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with patch.object(runtime, "CONFIG_PATH", path), patch.dict(runtime.os.environ, {}, clear=True):
                return runtime.load_config(case_ids)

    def test_declared_config_has_exact_tool_bindings_and_sorted_case_ids(self):
        loaded = self.load_fixture(self.base, case_ids=("zeta", "alpha"))
        self.assertEqual(runtime.TOOL_NAMES, set(loaded["lambdas"]))
        self.assertEqual(runtime.TOOL_NAMES, set(loaded["agents"]["assistant"]["tools"]))
        system = loaded["prompts"]["reconciliation_prompt"]["prompt_snippets"]["SYSTEM"]
        self.assertIn("Registered case IDs: alpha, zeta", system)
        self.assertNotIn("Registered case IDs:", self.base["prompts"]["reconciliation_prompt"]["prompt_snippets"]["SYSTEM"])

    def test_missing_or_extra_tool_declarations_are_rejected(self):
        missing = copy.deepcopy(self.base)
        del missing["lambdas"]["get_reconciliation_receipt"]
        extra = copy.deepcopy(self.base)
        extra["lambdas"]["unapproved_action"] = {}
        for config in (missing, extra):
            with self.subTest(config=config["lambdas"].keys()), self.assertRaises(runtime.AgentSetupError):
                self.load_fixture(config)

    def test_unbound_or_extra_agent_tools_are_rejected(self):
        for tools in (["run_reconciliation"], [*sorted(runtime.TOOL_NAMES), "unapproved_action"]):
            config = copy.deepcopy(self.base)
            config["agents"]["assistant"]["tools"] = tools
            with self.subTest(tools=tools), self.assertRaises(runtime.AgentSetupError):
                self.load_fixture(config)

    def test_duplicate_tool_bindings_are_rejected(self):
        config = copy.deepcopy(self.base)
        config["agents"]["assistant"]["tools"].append("run_reconciliation")
        with self.assertRaises(runtime.AgentSetupError):
            self.load_fixture(config)

    def test_prompt_placeholder_must_match_messages_input(self):
        config = copy.deepcopy(self.base)
        config["prompts"]["reconciliation_prompt"]["prompt_snippets"]["PLACEHOLDER"] = "{question}"
        with self.assertRaises(runtime.AgentSetupError):
            self.load_fixture(config)

    def test_graph_start_must_select_assistant(self):
        config = copy.deepcopy(self.base)
        config["graphs"][runtime.GRAPH_LABEL]["primary"]["start"] = ["other_agent"]
        with self.assertRaises(runtime.AgentSetupError):
            self.load_fixture(config)

    def test_runtime_graph_requires_matching_message_state(self):
        config = copy.deepcopy(self.base)
        del config["graph_states"][runtime.GRAPH_LABEL]
        with self.assertRaises(runtime.AgentSetupError):
            self.load_fixture(config)

    def test_agent_and_graph_message_states_must_keep_expected_annotation(self):
        for location in ("agent", "graph"):
            for field in ("name", "messages"):
                config = copy.deepcopy(self.base)
                state = (config["agents"]["assistant"]["state"] if location == "agent"
                         else config["graph_states"][runtime.GRAPH_LABEL]["primary"])
                if field == "name":
                    state["name"] = "OtherState"
                else:
                    state["members_annotations"]["messages"] = "list[str]"
                with self.subTest(location=location, field=field), self.assertRaises(runtime.AgentSetupError):
                    self.load_fixture(config)

    def test_missing_or_invalid_nested_fields_become_setup_errors(self):
        missing = copy.deepcopy(self.base)
        del missing["agents"]
        wrong_type = copy.deepcopy(self.base)
        wrong_type["prompts"] = None
        for config in (missing, wrong_type, {}):
            with self.subTest(config_type=type(config).__name__), self.assertRaises(runtime.AgentSetupError):
                self.load_fixture(config)

    def test_invalid_json_or_unreadable_config_becomes_setup_error(self):
        with tempfile.TemporaryDirectory(prefix="reconcile-config-test-") as directory:
            path = Path(directory) / "config.json"
            path.write_text("{invalid json", encoding="utf-8")
            with patch.object(runtime, "CONFIG_PATH", path), self.assertRaises(runtime.AgentSetupError):
                runtime.load_config()
            absent = Path(directory) / "absent.json"
            with patch.object(runtime, "CONFIG_PATH", absent), self.assertRaises(runtime.AgentSetupError):
                runtime.load_config()

    def test_environment_overrides_apply_but_do_not_enter_dependency_diagnostic(self):
        overrides = {
            "RECONCILE_LLM_ENDPOINT": "http://127.0.0.1:11434/v1",
            "RECONCILE_LLM_MODEL": "application-test-model",
            "RECONCILE_LLM_API_KEY": "synthetic-test-key-not-a-real-secret",
        }
        with patch.dict(runtime.os.environ, overrides, clear=True):
            config = runtime.load_config()
            diagnostic = json.dumps(runtime.dependency_status())
        llm = config["llms"]["local_model"]
        self.assertEqual(overrides["RECONCILE_LLM_ENDPOINT"], llm["service_endpoint"])
        self.assertEqual(overrides["RECONCILE_LLM_MODEL"], llm["model_id"])
        self.assertEqual(overrides["RECONCILE_LLM_API_KEY"], llm["api_key"])
        for value in overrides.values():
            self.assertNotIn(value, diagnostic)


class DependencyDiagnosticTests(unittest.TestCase):
    def status(self, installed, python=(3, 12, 9)):
        def version(package):
            if installed.get(package) is None:
                raise runtime.metadata.PackageNotFoundError(package)
            return installed[package]
        with patch.object(runtime.metadata, "version", side_effect=version), patch.object(runtime.sys, "version_info", python):
            return runtime.dependency_status()

    def test_exact_metadata_baseline_is_ready(self):
        result = self.status(dict(runtime.PACKAGE_BASELINE))
        self.assertTrue(result["python_ok"])
        self.assertTrue(result["dependencies_ready"])
        self.assertTrue(all(row["status"] == "OK" for row in result["packages"].values()))

    def test_missing_package_is_reported_without_importing_it(self):
        installed = dict(runtime.PACKAGE_BASELINE)
        installed["iat-agent-sdk"] = None
        result = self.status(installed)
        self.assertFalse(result["dependencies_ready"])
        self.assertEqual("MISSING", result["packages"]["iat-agent-sdk"]["status"])
        self.assertIsNone(result["packages"]["iat-agent-sdk"]["installed"])

    def test_different_installed_version_is_not_treated_as_verified(self):
        installed = dict(runtime.PACKAGE_BASELINE)
        installed["iat-agent-sdk"] = "0.0.0-test"
        result = self.status(installed)
        self.assertFalse(result["dependencies_ready"])
        self.assertEqual("VERSION_MISMATCH", result["packages"]["iat-agent-sdk"]["status"])

    def test_wrong_python_prevents_ready_even_when_packages_match(self):
        result = self.status(dict(runtime.PACKAGE_BASELINE), python=(3, 13, 1))
        self.assertFalse(result["python_ok"])
        self.assertFalse(result["dependencies_ready"])


class ToolReceiptTests(unittest.TestCase):
    def test_receipt_verification_requires_current_application_event(self):
        payload = ("run_reconciliation", {"status": "RECONCILED", "run_id": "run-current"})
        self.assertFalse(runtime.verify_tool_receipts([payload], []))
        self.assertFalse(runtime.verify_tool_receipts([], [event()]))

    def test_current_application_receipt_matches_name_status_and_run_id(self):
        good = ("run_reconciliation", {"status": "RECONCILED", "run_id": "run-current"})
        self.assertTrue(runtime.verify_tool_receipts([good], [event()]))
        bad = [
            ("get_reconciliation_receipt", {"status": "RECONCILED", "run_id": "run-current"}),
            ("run_reconciliation", {"status": "FOUND", "run_id": "run-current"}),
            ("run_reconciliation", {"status": "RECONCILED", "run_id": "run-old"}),
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                self.assertFalse(runtime.verify_tool_receipts([payload], [event()]))

    def test_every_successful_current_tool_operation_needs_a_receipt(self):
        events = [event(), event("get_reconciliation_receipt", "FOUND")]
        first = ("run_reconciliation", {"status": "RECONCILED", "run_id": "run-current"})
        second = ("get_reconciliation_receipt", {"status": "FOUND", "run_id": "run-current"})
        self.assertFalse(runtime.verify_tool_receipts([first], events))
        self.assertTrue(runtime.verify_tool_receipts([first, second], events))

    def test_failed_tool_event_is_not_a_successful_receipt(self):
        failure = event(status="ERROR", run_id=None)
        self.assertFalse(runtime.verify_tool_receipts([("run_reconciliation", {"status": "ERROR"})], [failure]))

    def test_policy_receipt_must_match_current_retrieval_id(self):
        expected = policy_event()
        payload = {"status": "RETRIEVED_DEMO_POLICIES", "run_id": "run-current",
                   "policy_retrieval_id": "policy-current"}
        self.assertTrue(runtime.verify_tool_receipts([("retrieve_financial_policies", payload)], [expected]))
        for changes in ({"policy_retrieval_id": "policy-old"}, {"run_id": "run-old"},
                        {"status": "INSUFFICIENT_EVIDENCE"}, {"policy_retrieval_id": None}):
            with self.subTest(changes=changes):
                self.assertFalse(runtime.verify_tool_receipts(
                    [("retrieve_financial_policies", {**payload, **changes})], [expected]))


class TurnResultTests(unittest.TestCase):
    def setUp(self):
        self.current = {"run_id": "run-current", "currency_totals": {"INR": {"gross_received": "100.00"}}}
        self.old = {"run_id": "run-old", "currency_totals": {"INR": {"gross_received": "999.00"}}}
        self.session = ReceiptStore({"run-current": self.current, "run-old": self.old})

    def test_current_calculation_without_policy_evidence_cannot_complete(self):
        result = runtime.turn_result(self.session, [event()], explanation="The tool receipt is available.")
        self.assertEqual("ERROR", result["agent_status"])
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertIsNone(result["model_explanation"])
        self.assertIsNone(result["policy_evidence"])
        self.assertEqual("NOT_PERFORMED", result["policy_retrieval_status"])

    def test_current_calculation_and_matching_policy_event_can_complete(self):
        evidence = {"run_id": "run-current", "status": "RETRIEVED_DEMO_POLICIES",
                    "policy_retrieval_id": "policy-current", "missing_topics": []}
        self.session.policies["run-current"] = evidence
        result = runtime.turn_result(self.session, [event(), policy_event()], explanation="The tool receipt is available.")
        self.assertEqual("COMPLETE", result["agent_status"])
        self.assertIsNone(result["error_code"])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertEqual(evidence, result["policy_evidence"])
        self.assertEqual("RETRIEVED_DEMO_POLICIES", result["policy_retrieval_status"])
        self.assertEqual("NOT_EVALUATED", result["explanation_verification"])
        self.assertEqual("NOT_PERFORMED", result["policy_check_status"])
        self.assertEqual([], result["external_actions_executed"])

    def test_stored_policy_evidence_without_current_policy_event_is_not_selected(self):
        self.session.policies["run-current"] = {
            "run_id": "run-current", "status": "RETRIEVED_DEMO_POLICIES",
            "policy_retrieval_id": "policy-old", "missing_topics": [],
        }
        result = runtime.turn_result(self.session, [event()], explanation="An older policy result exists.")
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertIsNone(result["policy_evidence"])
        self.assertIsNone(result["model_explanation"])

    def test_policy_event_for_stale_retrieval_id_cannot_complete(self):
        self.session.policies["run-current"] = {
            "run_id": "run-current", "status": "RETRIEVED_DEMO_POLICIES",
            "policy_retrieval_id": "policy-current", "missing_topics": [],
        }
        result = runtime.turn_result(self.session, [event(), policy_event(retrieval_id="policy-old")])
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertIsNone(result["policy_evidence"])

    def test_policy_for_another_run_cannot_replace_current_calculation(self):
        self.session.policies["run-old"] = {
            "run_id": "run-old", "status": "RETRIEVED_DEMO_POLICIES",
            "policy_retrieval_id": "policy-old", "missing_topics": [],
        }
        result = runtime.turn_result(self.session, [event(), policy_event("run-old", "policy-old")])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertEqual("NO_POLICY_EVIDENCE", result["error_code"])
        self.assertIsNone(result["policy_evidence"])

    def test_policy_only_current_tool_operation_can_select_its_session_receipt(self):
        self.session.policies["run-current"] = {
            "run_id": "run-current", "status": "RETRIEVED_DEMO_POLICIES",
            "policy_retrieval_id": "policy-current", "missing_topics": [],
        }
        result = runtime.turn_result(self.session, [policy_event()], explanation="Current retrieved demo policy.")
        self.assertEqual("COMPLETE", result["agent_status"])
        self.assertEqual(self.current, result["calculation_receipt"])

    def test_failed_policy_refresh_does_not_fall_back_to_stored_success(self):
        self.session.policies["run-current"] = {
            "run_id": "run-current", "status": "RETRIEVED_DEMO_POLICIES",
            "policy_retrieval_id": "policy-current", "missing_topics": [],
        }
        events = [event(), policy_event(), policy_event(status="ERROR", retrieval_id=None)]
        result = runtime.turn_result(self.session, events, explanation="Unsupported fallback claim.")
        self.assertEqual("TOOL_FAILURE", result["error_code"])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertIsNone(result["policy_evidence"])
        self.assertIsNone(result["model_explanation"])

    def test_explicit_insufficient_policy_evidence_preserves_evidence_and_errors(self):
        evidence = {"run_id": "run-current", "status": "INSUFFICIENT_EVIDENCE",
                    "policy_retrieval_id": "policy-current",
                    "missing_topics": [{"currency": "USD", "topic": "OVERPAYMENT"}]}
        self.session.policies["run-current"] = evidence
        result = runtime.turn_result(self.session, [event(), policy_event(status="INSUFFICIENT_EVIDENCE")],
                                     explanation="Unsupported completion claim.")
        self.assertEqual("ERROR", result["agent_status"])
        self.assertEqual("POLICY_EVIDENCE_INSUFFICIENT", result["error_code"])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertEqual(evidence, result["policy_evidence"])
        self.assertIsNone(result["model_explanation"])

    def test_success_status_with_missing_topics_still_cannot_complete(self):
        self.session.policies["run-current"] = {
            "run_id": "run-current", "status": "RETRIEVED_DEMO_POLICIES",
            "policy_retrieval_id": "policy-current", "missing_topics": [{"currency": "INR", "topic": "UNPAID"}],
        }
        result = runtime.turn_result(self.session, [event(), policy_event()])
        self.assertEqual("POLICY_EVIDENCE_INSUFFICIENT", result["error_code"])

    def test_model_only_claim_cannot_reuse_an_old_session_receipt(self):
        result = runtime.turn_result(self.session, [], explanation="I finished the reconciliation.")
        self.assertEqual("ERROR", result["agent_status"])
        self.assertEqual("NO_RECONCILIATION_RECEIPT", result["error_code"])
        self.assertIsNone(result["calculation_receipt"])
        self.assertIsNone(result["model_explanation"])
        self.assertEqual([], self.session.lookups)

    def test_latest_successful_current_event_selects_current_receipt(self):
        events = [event(run_id="run-old"), event("get_reconciliation_receipt", "FOUND", "run-current")]
        result = runtime.turn_result(self.session, events, explanation="Current receipt summary.")
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertEqual(["run-current"], self.session.lookups)

    def test_tool_failure_preserves_successful_current_receipt_but_marks_error(self):
        events = [event(), event("get_reconciliation_receipt", "ERROR", None)]
        result = runtime.turn_result(self.session, events, explanation="Unsupported success claim.")
        self.assertEqual("ERROR", result["agent_status"])
        self.assertEqual("TOOL_FAILURE", result["error_code"])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertEqual(events, result["tool_events"])
        self.assertIsNone(result["model_explanation"])

    def test_explicit_model_error_preserves_receipt_without_success_claim(self):
        result = runtime.turn_result(self.session, [event()], explanation="Incomplete explanation.", error_code="MODEL_FAILURE")
        self.assertEqual("ERROR", result["agent_status"])
        self.assertEqual("MODEL_FAILURE", result["error_code"])
        self.assertEqual(self.current, result["calculation_receipt"])
        self.assertIsNone(result["model_explanation"])

    def test_only_failed_events_never_select_an_old_receipt(self):
        result = runtime.turn_result(self.session, [event(status="ERROR", run_id="run-old")])
        self.assertEqual("TOOL_FAILURE", result["error_code"])
        self.assertIsNone(result["calculation_receipt"])
        self.assertEqual([], self.session.lookups)


if __name__ == "__main__":
    unittest.main()
