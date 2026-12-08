"""Native IAT Agent SDK wiring. No SDK or model is loaded for missing-dependency checks."""

import argparse
import asyncio
import json
import logging
from pathlib import Path
import sys
from uuid import uuid4

from reconcile_ai.agents.runtime import AgentSetupError, GRAPH_LABEL, ROOT, dependency_status, load_config, turn_result
from reconcile_ai.agents.policy_session import PolicyAwareSession
from reconcile_ai.reviews.findings import build_review_report, format_finding_paragraph
from reconcile_ai.reviews.planning import plan_review


def _prepare_config(session, case_ids=("demo",)):
    from iat_agent.interfaces.interfaces import ConfigCrate
    from reconcile_ai.agents.tools import GetReceiptInput, RunReconciliationInput, RetrievePoliciesInput

    config = ConfigCrate(**load_config(case_ids))
    for name, schema in {"run_reconciliation": RunReconciliationInput,
                         "get_reconciliation_receipt": GetReceiptInput,
                         "retrieve_financial_policies": RetrievePoliciesInput}.items():
        config.lambdas[name].lambda_schema = schema
        config.lambdas[name].config = session
    return config


def check_environment():
    result = dependency_status()
    result.update(configuration="NOT_CHECKED", sdk_imports="NOT_CHECKED", model_connection="NOT_CHECKED",
                  ready_for_agent_build=False)
    try:
        load_config()
        result["configuration"] = "STRUCTURE_OK"
    except (AgentSetupError, OSError, ValueError, KeyError):
        result["configuration"] = "INVALID"
        return result
    if result["dependencies_ready"]:
        try:
            from iat_agent.interfaces.interfaces import InputCrate
            from iat_agent.pipelines.pipeline import IATAgentPipeline
            from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
            _prepare_config(PolicyAwareSession(ROOT, {}), ())
            result.update(configuration="SDK_VALIDATED", sdk_imports="OK", ready_for_agent_build=True)
        except Exception as error:
            result.update(sdk_imports="FAILED", failure_type=type(error).__name__)
    return result


async def run_agent(question, *, data_root, cases):
    readiness = check_environment()
    if not readiness["ready_for_agent_build"]:
        raise AgentSetupError("Agent environment is not ready. Run --check for setup status.")
    from iat_agent.interfaces.interfaces import InputCrate
    from iat_agent.pipelines.pipeline import IATAgentPipeline
    from langchain_core.messages import HumanMessage

    registered = dict(cases)
    session = PolicyAwareSession(data_root, registered)
    events_start = len(session.events)
    orchestration_error = None
    try:
        config = _prepare_config(session, tuple(registered))
        pipeline = await asyncio.wait_for(IATAgentPipeline.instantiate(config), timeout=60)
        logging.getLogger("iat-agent").setLevel(logging.WARNING)
        model_question = question
        if config.llms["local_model"].model.lower().startswith("qwen3") and not question.rstrip().endswith("/no_think"):
            model_question = question.rstrip() + "\n/no_think"
        await asyncio.wait_for(
            pipeline.lowcode_pipeline_async(
                pipeline_input=InputCrate(pipeline_placeholders={"messages": [HumanMessage(content=model_question, id=uuid4().hex)]}),
                predefined_runtime_graph_label=GRAPH_LABEL, framework_config={"recursion_limit": 12},
            ), timeout=420,
        )
    except asyncio.TimeoutError:
        orchestration_error = "AGENT_TIMEOUT"
    except Exception:
        orchestration_error = "AGENT_EXECUTION_FAILED"

    # The tool session owns the confirmed receipt and policy evidence. The SDK
    # conversation can omit its acknowledgement or serialize tool messages differently.
    events = session.events[events_start:]
    outcome = turn_result(session, events)
    if orchestration_error and outcome["agent_status"] != "COMPLETE":
        return turn_result(session, events, error_code=orchestration_error)
    outcome = await _recover_missing_policy(session, events, outcome)
    return await _write_explanation(outcome)


async def _recover_missing_policy(session, events, outcome):
    """Complete an omitted lookup once using the receipt verified by the agent tools."""
    receipt = outcome.get("calculation_receipt")
    if (outcome.get("error_code") != "NO_POLICY_EVIDENCE" or not receipt
            or any(event["tool_name"] == "retrieve_financial_policies" for event in events)):
        return outcome

    from reconcile_ai.agents.tools import RetrieveFinancialPolicies

    start = len(session.events)
    error_code = None
    try:
        await asyncio.wait_for(RetrieveFinancialPolicies(config=session)(run_id=receipt["run_id"]), timeout=90)
    except asyncio.TimeoutError:
        error_code = "POLICY_RETRIEVAL_TIMEOUT"
    recovered = [{**event, "invoked_by": "completion_recovery"} for event in session.events[start:]]
    return turn_result(session, events + recovered, error_code=error_code)


async def run_browser_review(*, data_root, cases):
    """Run the required review tools once for a registered browser case."""
    from reconcile_ai.agents.tools import RetrieveFinancialPolicies, RunReconciliation
    from reconcile_ai.reviews.narrative import RECEIPT_NARRATIVE_FORMAT, receipt_summary

    session = PolicyAwareSession(data_root, cases)
    RunReconciliation(config=session)(case_id=next(iter(cases)))
    outcome = turn_result(session, session.events)
    outcome = await _recover_missing_policy(session, session.events, outcome)
    if outcome["agent_status"] != "COMPLETE":
        return outcome

    receipt = outcome["calculation_receipt"]
    review = await asyncio.to_thread(plan_review, receipt, build_review_report(receipt), write_actions=True)
    findings = review.pop("generated_actions", [])
    summary, _ = receipt_summary(receipt)
    references = {row["invoice_id"]: row["invoice_reference"] for row in receipt["invoices"]}
    actions = [format_finding_paragraph(finding, ", ".join(
        references[key] if finding["record_type"] == "invoice" else key for key in finding["record_ids"]
    )) for finding in findings]
    outcome.update(review_report=review, model_findings=findings, model_summary=summary,
                   model_explanation="\n\n".join(filter(None, [summary, *actions])),
                   model_explanation_format=RECEIPT_NARRATIVE_FORMAT)
    return outcome


async def _write_explanation(outcome):
    if outcome["agent_status"] != "COMPLETE":
        return outcome

    from reconcile_ai.reviews.narrative import MODEL_NARRATIVE_FORMAT, generate_review_narrative
    from reconcile_ai.reviews.questions import QuestionUnavailable
    receipt = outcome["calculation_receipt"]
    review = await asyncio.to_thread(plan_review, receipt, build_review_report(receipt))
    outcome.update(review_report=review, model_findings=[])
    try:
        explanation, findings = await asyncio.to_thread(generate_review_narrative, receipt, review)
        references = {row["invoice_id"]: row["invoice_reference"] for row in receipt["invoices"]}
        paragraphs = [explanation] if explanation else []
        for finding in findings:
            records = ", ".join(references.get(key, key) for key in finding["record_ids"])
            paragraphs.append(format_finding_paragraph(finding, records))
        outcome.update(model_explanation="\n\n".join(paragraphs), model_summary=explanation,
                       model_explanation_format=MODEL_NARRATIVE_FORMAT, model_findings=findings)
    except QuestionUnavailable:
        outcome["explanation_verification"] = "MODEL_NARRATIVE_UNAVAILABLE"
    return outcome


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate Python, package baseline and config without model calls")
    parser.add_argument("--question", help="Ask about case review after providing a snapshot")
    parser.add_argument("--snapshot", type=Path, help="Register an input JSON snapshot as case review")
    parser.add_argument("--output", type=Path, help="Write the agent result and authoritative calculation receipt")
    args = parser.parse_args(argv)
    if args.check:
        report = check_environment()
        print(json.dumps(report, indent=2))
        return 0 if report["ready_for_agent_build"] else 2
    if not args.question or not args.question.strip() or args.snapshot is None:
        parser.error("provide --check or both --snapshot and a nonempty --question")
    try:
        snapshot = args.snapshot.resolve(strict=True)
        if not snapshot.is_file():
            parser.error("--snapshot must be a file")
        result = asyncio.run(run_agent(args.question.strip(), data_root=snapshot.parent, cases={"review": snapshot.name}))
        encoded = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        if args.output:
            # Agent-controlled text cannot choose paths; this is a CLI argument.
            if args.output.resolve() == snapshot:
                raise AgentSetupError("Output must not overwrite a registered input snapshot")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded, encoding="utf-8")
            print(f"Agent turn: {result['agent_status']}. Result: {args.output}")
        else:
            # JSON escapes preserve Unicode on Windows non-UTF-8 terminals.
            print(json.dumps(result, indent=2) + "\n", end="")
        return 0 if result["agent_status"] == "COMPLETE" else 1
    except (AgentSetupError, OSError):
        print("Agent could not start. Run --check and consult the README.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
