"""SDK-independent configuration and turn validation helpers."""

from importlib import metadata
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "agent_config.json"
GRAPH_LABEL = "reconciliation_graph"
TOOL_NAMES = {"run_reconciliation", "get_reconciliation_receipt", "retrieve_financial_policies"}
PACKAGE_BASELINE = {"iat-agent-sdk": "2.6.3", "langchain-core": "1.5.4", "pydantic": "2.13.4"}


class AgentSetupError(RuntimeError):
    pass


def load_config(case_ids=("demo",)):
    """JSON supplies the same ConfigCrate dictionary fields as reference YAML."""
    try:
        return _load_config(case_ids)
    except AgentSetupError:
        raise
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise AgentSetupError("Agent configuration is incomplete or invalid") from error


def _load_config(case_ids):
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    bindings = config["agents"]["assistant"]["tools"]
    if set(config["lambdas"]) != TOOL_NAMES or set(bindings) != TOOL_NAMES or len(bindings) != len(TOOL_NAMES):
        raise AgentSetupError("Agent tool declarations and bindings disagree")
    if config["prompts"]["reconciliation_prompt"]["prompt_snippets"]["PLACEHOLDER"] != "{messages}":
        raise AgentSetupError("Agent messages placeholder is missing")
    if config["graphs"][GRAPH_LABEL]["primary"]["start"] != ["assistant"]:
        raise AgentSetupError("Agent start graph is invalid")
    expected_state = {"name": "Messages", "members_annotations": {
        "messages": "typing.Annotated[list[langchain_core.messages.AnyMessage], langgraph.graph.message.add_messages]"
    }}
    if (config["graph_states"][GRAPH_LABEL]["primary"] != expected_state
            or config["agents"]["assistant"]["state"] != expected_state):
        raise AgentSetupError("Agent and graph message states disagree")
    system = config["prompts"]["reconciliation_prompt"]["prompt_snippets"]["SYSTEM"]
    config["prompts"]["reconciliation_prompt"]["prompt_snippets"]["SYSTEM"] = (
        system + "\nRegistered case IDs: " + ", ".join(sorted(case_ids))
    )
    llm = config["llms"]["local_model"]
    for variable, field in (("RECONCILE_LLM_ENDPOINT", "service_endpoint"),
                            ("RECONCILE_LLM_MODEL", "model_id"),
                            ("RECONCILE_LLM_API_KEY", "api_key")):
        if os.environ.get(variable):
            llm[field] = os.environ[variable]
    return config


def dependency_status():
    packages = {}
    for package, expected in PACKAGE_BASELINE.items():
        try:
            installed = metadata.version(package)
        except metadata.PackageNotFoundError:
            installed = None
        packages[package] = {"required": expected, "installed": installed,
                             "status": "OK" if installed == expected else "MISSING" if installed is None else "VERSION_MISMATCH"}
    return {"python_version": ".".join(map(str, sys.version_info[:3])),
            "required_python": "3.12", "python_ok": sys.version_info[:2] == (3, 12),
            "packages": packages,
            "dependencies_ready": sys.version_info[:2] == (3, 12) and all(row["status"] == "OK" for row in packages.values())}


def receipt_for_events(session, events):
    """Only successful current-turn application operations can select a receipt."""
    for event in reversed(events):
        calculation = event.get("tool_name") in {"run_reconciliation", "get_reconciliation_receipt"} and event.get("status") in {"RECONCILED", "FOUND"}
        if calculation and event.get("run_id"):
            return session.get_receipt(event["run_id"])
    # A policy-only turn may look up an existing session-owned run. It cannot
    # replace a different calculation selected in this same turn.
    for event in reversed(events):
        policy = event.get("tool_name") == "retrieve_financial_policies" and event.get("status") in {"RETRIEVED_DEMO_POLICIES", "INSUFFICIENT_EVIDENCE"}
        if policy and event.get("run_id"):
            return session.get_receipt(event["run_id"])
    return None


def verify_tool_receipts(tool_payloads, events):
    statuses = {"RECONCILED", "FOUND", "RETRIEVED_DEMO_POLICIES", "INSUFFICIENT_EVIDENCE"}
    expected = {(event.get("tool_name"), event.get("status"), event.get("run_id"), event.get("policy_retrieval_id"))
                for event in events if event.get("tool_name") in TOOL_NAMES and event.get("status") in statuses}
    returned = {(name, payload.get("status"), payload.get("run_id"), payload.get("policy_retrieval_id"))
                for name, payload in tool_payloads if name in TOOL_NAMES}
    return bool(expected) and expected.issubset(returned)


def turn_result(session, events, *, explanation=None, error_code=None):
    receipt = receipt_for_events(session, events)
    evidence = None
    policy_status = "NOT_PERFORMED"
    if receipt is not None and hasattr(session, "get_policy_evidence"):
        for event in reversed(events):
            if event.get("tool_name") == "retrieve_financial_policies" and event.get("run_id") == receipt["run_id"]:
                if event.get("status") == "ERROR":
                    policy_status = "ERROR"
                stored = session.get_policy_evidence(receipt["run_id"])
                if (stored and event.get("status") == stored.get("status")
                        and event.get("policy_retrieval_id") == stored.get("policy_retrieval_id")):
                    evidence = stored
                    policy_status = stored["status"]
                break
    if not error_code and any(event.get("status") == "ERROR" for event in events):
        error_code = "TOOL_FAILURE"
    if not error_code and receipt is None:
        error_code = "NO_RECONCILIATION_RECEIPT"
    if not error_code and evidence is None:
        error_code = "NO_POLICY_EVIDENCE"
    if not error_code and (evidence["status"] != "RETRIEVED_DEMO_POLICIES" or evidence["missing_topics"]):
        error_code = "POLICY_EVIDENCE_INSUFFICIENT"
    return {
        "agent_status": "ERROR" if error_code else "COMPLETE", "error_code": error_code,
        "model_explanation": None if error_code else explanation,
        "explanation_verification": "NOT_EVALUATED",
        "tool_events": list(events), "calculation_receipt": receipt,
        "policy_evidence": evidence,
        "policy_retrieval_status": policy_status,
        "policy_check_status": "NOT_PERFORMED", "external_actions_executed": [],
    }
