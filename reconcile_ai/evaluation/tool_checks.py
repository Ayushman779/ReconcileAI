"""Evaluate a saved browser review with the native IAT SDK and local checks."""

import argparse
from importlib import metadata
import json
import logging
from pathlib import Path
import sys

from reconcile_ai.__main__ import read_json
from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reconciliation.models import InputValidationError
from reconcile_ai.policy.catalog import PolicyCatalog


SDK = "iat-evaluation-sdk"


def _tool_sequence_valid(events, receipt, evidence):
    """Accept any successful trace that respects tool dependencies."""
    if not receipt or not evidence or not evidence.get("policy_retrieval_id"):
        return False
    calculated = set()
    verified = False
    for event in events:
        operation = event["tool_name"], event["status"]
        run_id = event.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return False
        if operation == ("run_reconciliation", "RECONCILED"):
            calculated.add(run_id)
        elif run_id not in calculated:
            return False
        elif operation == ("retrieve_financial_policies", "RETRIEVED_DEMO_POLICIES"):
            verified |= (run_id == receipt.get("run_id") == evidence.get("run_id")
                         and event.get("policy_retrieval_id") == evidence.get("policy_retrieval_id"))
        elif operation != ("get_reconciliation_receipt", "FOUND"):
            return False
    return verified


def _sdk_tool_metrics(events):
    from iat_evaluation.evaluators_hub.agent_metrics import AgentMetrics
    from iat_evaluation.interfaces.agents import AgentConfig

    # The exported event ledger provides observed tool names and statuses.
    # It contains no duration, input, output or model-token telemetry.
    spans = {"root_spans": [{"operationName": "ReconcileAI"}], "child_spans": [
        {"operationName": event["tool_name"], "tags": {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.completion": "",
            "tool.status": event["status"],
            "OtherSpanDuration": None,
        }}
        for event in events
    ]}
    config = AgentConfig(agent_metrics=[{"name": "tool_calls", "switch": True}], rag_metrics=None)
    metric, = AgentMetrics(spans, config, logging.getLogger(__name__)).calculate_metrics()
    values = metric["metric_values"]
    if not values or values["no_of_tool_calls"] != len(events):
        raise ValueError("The IAT SDK did not return complete tool metrics.")
    return {"tool_calls": values["no_of_tool_calls"], "sequence": [
        {"tool": call["tool_name"], "status": call["status"]} for call in values["tool_calls"]
    ]}


def _citations_status(evidence, receipt):
    if (not evidence or not receipt or evidence.get("run_id") != receipt.get("run_id")
            or evidence.get("as_of_date") != receipt.get("as_of_date")
            or not evidence.get("passages") or evidence.get("missing_topics")
            or evidence.get("status") != "RETRIEVED_DEMO_POLICIES"):
        return "FAIL"
    catalog = PolicyCatalog()
    eligible = {
        (entry["policy_id"], entry["version"], currency)
        for currency in receipt["currency_totals"]
        for entry in catalog.eligible(receipt["as_of_date"], "DEMO_ENTITY", "DEMO_ONLY", currency)
    }
    if evidence.get("corpus_id") != catalog.corpus_id:
        return "FAIL"
    for passage in evidence["passages"]:
        policy, version, currency = (passage[key] for key in ("policy_id", "version", "scope_currency"))
        if (policy, version, currency) not in eligible:
            return "FAIL"
        section = catalog.get_section(policy, version, passage["section_id"])
        if any(passage.get(key) != section[key] for key in ("source_reference", "source_sha256", "reviewed_sha256")):
            return "FAIL"
        # The Oracle chunker can return a passage within a reviewed section.
        excerpt = passage.get("text")
        if not excerpt or excerpt not in section["text"]:
            return "FAIL"
    return "PASS"


def evaluate_review(report, snapshot=None):
    if not isinstance(report, dict) or report.get("status") not in {"COMPLETE", "ERROR"}:
        raise ValueError("Provide a completed or failed browser report downloaded from ReconcileAI.")
    result = report.get("result")
    if not isinstance(result, dict):
        raise ValueError("The saved review does not contain results.")
    events = result.get("tool_events", [])
    if not isinstance(events, list) or not all(isinstance(event, dict) and all(
            isinstance(event.get(key), str) for key in ("tool_name", "status")) for event in events):
        raise ValueError("The saved review contains invalid tool events.")
    metrics = _sdk_tool_metrics(events)
    receipt, evidence = result.get("calculation_receipt"), result.get("policy_evidence")
    try:
        citation_status = _citations_status(evidence, receipt)
    except (ValueError, KeyError, TypeError, AttributeError):
        citation_status = "FAIL"
    checks = {
        "review_complete": "PASS" if report["status"] == result.get("agent_status") == "COMPLETE" else "FAIL",
        "tool_sequence": "PASS" if _tool_sequence_valid(events, receipt, evidence) else "FAIL",
        "oracle_policy_citations": citation_status,
        "ai_explanation_available": "PASS" if result.get("model_explanation") else "FAIL",
        "receipt_matches_snapshot": "SKIPPED" if snapshot is None else (
            "PASS" if reconcile(snapshot) == receipt else "FAIL"
        ),
    }
    return {
        "evaluation_sdk": {"distribution": SDK, "version": metadata.version(SDK)},
        "execution_id": report.get("execution_id"),
        "status": "FAIL" if "FAIL" in checks.values() else "PASS",
        "sdk_tool_metrics": metrics,
        "checks": checks,
        "ai_explanation_quality": "NOT_SCORED",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path, help="Downloaded ReconcileAI JSON review")
    parser.add_argument("--snapshot", type=Path, help="Optional original input snapshot JSON")
    parser.add_argument("--output", type=Path, help="Save the evaluation as JSON")
    args = parser.parse_args(argv)
    try:
        inputs = {args.report.resolve()}
        if args.snapshot:
            inputs.add(args.snapshot.resolve())
        if args.output and args.output.resolve() in inputs:
            raise ValueError("The output must differ from both inputs.")
        snapshot = read_json(args.snapshot) if args.snapshot else None
        if args.snapshot and not isinstance(snapshot, dict):
            raise InputValidationError("The snapshot must be a JSON object.")
        summary = evaluate_review(read_json(args.report), snapshot)
        encoded = json.dumps(summary, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded, encoding="utf-8")
        print(encoded, end="")
        return 0 if summary["status"] == "PASS" else 1
    except ImportError:
        print("Install the optional Evaluation SDK using requirements-evaluation.txt.", file=sys.stderr)
        return 2
    except (InputValidationError, OSError, ValueError) as error:
        print(f"Evaluation could not run: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
