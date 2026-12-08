"""Score a saved AI explanation with IAT RAG evaluation and local Ollama."""

import argparse
from collections import defaultdict
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from importlib import import_module, metadata
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import patch

from reconcile_ai.__main__ import read_json
from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.evaluation.grounding import (
    EVALUATION_METHOD, SUGGESTED_STEP, TRIPLET_FIELDS, _claim_triplet, evidence_context, native_judge_output, prepare_judge_request,
    recorded_suggestions, verified_counted_duplicate_label, verified_invoice_amount_label,
)
from reconcile_ai.evaluation.tool_checks import _citations_status
from reconcile_ai.policy.catalog import PolicyCatalog
from reconcile_ai.reviews.findings import format_finding_paragraph
from reconcile_ai.reviews.narrative import RECEIPT_NARRATIVE_FORMAT, receipt_claims, receipt_summary
from reconcile_ai.reviews.planning import approved_sections


ROOT = Path(__file__).resolve().parents[2]
MODEL = "qwen3:1.7b"
METRICS = ("faithfulness", "recall")
MAX_EVALUATION_CONTEXT = 24_000
MAX_BATCH_BYTES = 12_000
MAX_BATCH_CLAIMS = 12
JUDGE_CALL_ERRORS = (KeyError, TypeError, ValueError, RuntimeError, OSError, HTTPException)


class EvaluationTooLarge(ValueError):
    pass


def _request_ollama(instruction, payload, schema, tokens, *, timeout=140):
    body = json.dumps({
        "model": MODEL, "stream": False, "think": False,
        "messages": [{"role": "system", "content": instruction},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}],
        "format": schema,
        "options": {"temperature": 0, "seed": 42, "num_predict": tokens, "num_ctx": 8192},
    })
    connection = HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        connection.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Local Ollama returned HTTP {response.status}.")
        result = json.loads(response.read(1_000_000))
    finally:
        connection.close()
    if not result["message"]["content"].strip() or result.get("done_reason") == "length":
        raise RuntimeError("The local evaluation model returned an incomplete answer.")
    return result


def _batch_judgments(prompts, single, *, verified_facts=(), displayed_facts=(), explanation=None):
    """Reuse evidence within a batch and return one label per original claim."""
    prepared = [prepare_judge_request(prompt) for prompt in prompts]
    if any(kind != "judgment" for kind, *_ in prepared):
        return single(prompts)
    groups = defaultdict(list)
    answers = [None] * len(prompts)
    for index, (_, instructions, payload, _, _) in enumerate(prepared):
        claim = tuple(_claim_triplet(payload["claim"]) or ())
        if isinstance(payload["evidence"], dict) and claim in displayed_facts:
            verified = "Entailment"
        elif payload["evidence"] == explanation and claim in verified_facts:
            verified = "Entailment" if claim in displayed_facts else "Neutral"
        else:
            verified = verified_invoice_amount_label(payload) or verified_counted_duplicate_label(payload)
        if verified is None:
            groups[instructions].append(index)
        else:
            answers[index] = verified
    label_by_code = {"E": "Entailment", "N": "Neutral", "C": "Contradiction"}

    def batch_payload(batch):
        sources = []
        evidence_indices = {}
        claims = []
        for index in batch:
            payload = prepared[index][2]
            evidence = payload["evidence"]
            key = json.dumps(evidence, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            if key not in evidence_indices:
                evidence_indices[key] = len(sources)
                sources.append(evidence)
            claims.append([evidence_indices[key], payload["claim"]])
        return {"evidence": sources, "claims": claims}

    def judge_batch(batch, instructions):
        if len(batch) == 1:
            return single([prompts[batch[0]]])
        schema = {"type": "object", "properties": {"labels": {"type": "array", "minItems": len(batch),
                  "maxItems": len(batch), "items": {"type": "string", "enum": list(label_by_code)}}},
                  "required": ["labels"], "additionalProperties": False}
        try:
            rules = instructions.removesuffix(" Return only the label in the required format.")
            response = _request_ollama(
                rules + " Each item in claims is [evidence index, claim]. Evidence indices start at zero. "
                "Use only the evidence at that index for each claim. Judge independently and return labels in claim order. "
                "Return E for Entailment, N for Neutral, or C for Contradiction.",
                batch_payload(batch), schema, 100, timeout=55,
            )
            codes = json.loads(response["message"]["content"])["labels"]
            if not isinstance(codes, list) or len(codes) != len(batch):
                raise ValueError("Invalid batch of evaluation labels.")
            return [label_by_code[code] for code in codes]
        except JUDGE_CALL_ERRORS:
            middle = len(batch) // 2
            return judge_batch(batch[:middle], instructions) + judge_batch(batch[middle:], instructions)

    for instructions, indices in groups.items():
        start = 0
        while start < len(indices):
            end = min(start + MAX_BATCH_CLAIMS, len(indices))
            batch = indices[start:end]
            while len(batch) > 1:
                size = len(json.dumps(batch_payload(batch), ensure_ascii=False, separators=(",", ":")).encode())
                if size <= MAX_BATCH_BYTES:
                    break
                batch = batch[:-1]
            labels = judge_batch(batch, instructions)
            for index, label in zip(batch, labels, strict=True):
                answers[index] = label
            start += len(batch)
    return answers


def _extract_claims(instruction, excerpt, schema, tokens):
    """Use compact triples, with the original object format as a fallback."""
    triple = {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "string"}}
    compact_schema = {"type": "object", "properties": {"claims": {"type": "array", "items": triple}},
                      "required": ["claims"], "additionalProperties": False}
    payload = {"answer": excerpt}
    try:
        response = _request_ollama(instruction + " Write each triple as [subject, predicate, object].",
                                   payload, compact_schema, tokens)
        triples = json.loads(response["message"]["content"])["claims"]
        if not isinstance(triples, list) or any(
            not isinstance(row, list) or len(row) != 3
            or any(not isinstance(value, str) or not value.strip() for value in row)
            for row in triples
        ):
            raise ValueError("The local judge returned invalid claim triples.")
        claims = [dict(zip(TRIPLET_FIELDS, row, strict=True)) for row in triples]
    except JUDGE_CALL_ERRORS:
        response = _request_ollama(instruction, payload, schema, tokens)
        claims = json.loads(response["message"]["content"])["claims"]
    return claims, response.get("prompt_eval_count", 0), response.get("eval_count", 0)


@lru_cache(maxsize=1)
def _native_evaluator():
    # Evaluation SDK 1.1.24 imports paths that Jishnu 26.8.1 moved.
    # Point those imports at the installed native classes during import.
    installed = metadata.distribution("jishnu")
    if installed.version != "26.8.1" or metadata.version("iat-evaluation-sdk") != "1.1.24":
        raise ValueError("Run the response evaluation setup script to install the compatible SDK versions.")
    checker_name = "jishnu.utilities.refchecker.checker"
    # The vendor initializer eagerly imports two neural backends. Defer those
    # imports because this command uses the built-in LLMChecker backend.
    if checker_name not in sys.modules:
        checker = ModuleType(checker_name)
        checker.__path__ = [str(installed.locate_file(checker_name.replace(".", "/")))]

        def alignscore(*args, **kwargs):
            return import_module(checker_name + ".alignscore.alignscore_checker").AlignScoreChecker(*args, **kwargs)

        def nli(*args, **kwargs):
            return import_module(checker_name + ".nli_checker").NLIChecker(*args, **kwargs)

        def checker_attribute(name):
            if name == "LLMChecker":
                return import_module(checker_name + ".llm_checker").LLMChecker
            raise AttributeError(name)

        checker.AlignScoreChecker = alignscore
        checker.NLIChecker = nli
        checker.__getattr__ = checker_attribute
        sys.modules[checker_name] = checker
    # The LLM backend needs sentence boundaries but no trained spaCy model.
    from spacy.lang.en import English

    text_utils = import_module("jishnu.utilities.refchecker.utils")
    if text_utils.nlp is None:
        text_utils.nlp = English()
        text_utils.nlp.add_pipe("sentencizer")
    scorer_path = installed.locate_file("jishnu/tools/knowledge_assistant/ragchecker_evaluator_tool.py")
    spec = spec_from_file_location("reconcile_ai._native_jishnu_ragchecker", scorer_path)
    toolkit = module_from_spec(spec)
    # Load just the evaluator. The containing package eagerly loads unrelated
    # clustering and data-store integrations.
    sys.modules[spec.name] = toolkit
    spec.loader.exec_module(toolkit)
    tools = import_module("jishnu.tools")
    aliases = {
        "jishnu.evaluation.metrics": toolkit,
        "jishnu.evaluation.models.ragchecker_input_record": toolkit,
    }
    for name, module in aliases.items():
        sys.modules.setdefault(name, module)
    with patch.object(tools, "RAGCheckerEvaluatorTool", toolkit.RAGCheckerEvaluatorTool):
        return import_module("iat_evaluation.evaluators_hub.rag_evaluator")


def _structured_action_claims(result, answer):
    """Read typed actions only when they match the complete saved narrative."""
    summary = result.get("model_summary")
    findings = result.get("model_findings")
    format_name = result.get("model_explanation_format")
    if format_name not in {"OLLAMA_RECEIPT_REVIEW", RECEIPT_NARRATIVE_FORMAT} or not summary or findings is None:
        return answer, []

    references = {row["invoice_id"]: row["invoice_reference"] for row in result["calculation_receipt"]["invoices"]}
    record_types = {(row["code"], tuple(row["record_ids"])): row["record_type"]
                    for row in result["review_report"]["findings"]}
    paragraphs = [summary]
    factual_prose = [summary]
    claims = []
    for finding in findings:
        ids = finding["record_ids"]
        kind = record_types.get((finding["code"], tuple(ids)))
        action = finding["suggested_action"]
        if not kind or not action:
            return answer, []
        records = ", ".join(references.get(key, key) if kind == "invoice" or format_name == "OLLAMA_RECEIPT_REVIEW"
                            else key for key in ids)
        paragraphs.append(format_finding_paragraph(finding, records))
        if finding.get("observation"):
            factual_prose.append(finding["observation"])
        claims.append(dict(zip(TRIPLET_FIELDS, (f"{kind.capitalize()} {records}", SUGGESTED_STEP, action), strict=True)))
    if "\n\n".join(paragraphs).strip() != answer.strip():
        return answer, []
    return "\n\n".join(factual_prose), claims


def _ollama_tool(explanation=None, suggestions=(), reference=None, reference_claims=None, *, action_claims=None,
                 displayed_facts=None):
    from jishnu.base import AbstractInferenceTool, ChatResponse, LLMTokenUsage

    class OllamaJudge(AbstractInferenceTool):
        """The inference interface used by Jishnu, with a loopback-only endpoint."""

        def __init__(self):
            super().__init__(
                auth_provider="openai-compatible",
                auth_key="ollama",
                service_endpoint="http://127.0.0.1:11434/v1",
                compartment_id="local",
                model_id=MODEL,
            )
            self.input = ""
            self.output = None

        def __copy__(self):
            return OllamaJudge()

        def run(self):
            self.invoke()

        def invoke(self):
            kind, instruction, payload, schema, tokens = prepare_judge_request(self.input)
            if kind == "extraction" and reference_claims is not None and payload["answer"] == reference:
                encoded = json.dumps({"claims": [dict(zip(TRIPLET_FIELDS, claim, strict=True)) for claim in reference_claims]})
                self.output = ChatResponse(chat_history=[], text=native_judge_output(kind, encoded),
                                           usage=LLMTokenUsage(input_token_count=0, output_token_count=0, total_token_count=0))
                return
            if kind == "extraction" and displayed_facts is not None and payload["answer"] == explanation:
                claims = [dict(zip(TRIPLET_FIELDS, claim, strict=True)) for claim in displayed_facts]
                encoded = json.dumps({"claims": claims + action_claims[1]})
                self.output = ChatResponse(chat_history=[], text=native_judge_output(kind, encoded),
                                           usage=LLMTokenUsage(input_token_count=0, output_token_count=0, total_token_count=0))
                return
            if kind == "extraction":
                prose, actions = action_claims if action_claims and payload["answer"] == explanation else (payload["answer"], [])
                paragraphs = prose.split("\n\n")
                claims = []
                input_tokens = output_tokens = 0
                for offset in range(0, len(paragraphs), 3):
                    excerpt = "\n\n".join(paragraphs[offset:offset + 3])
                    extracted, input_count, output_count = _extract_claims(
                        instruction, excerpt, schema, tokens if len(paragraphs) == 1 else 720,
                    )
                    claims.extend(extracted)
                    input_tokens += input_count
                    output_tokens += output_count
                answer = json.dumps({"claims": claims + actions})
            else:
                result = _request_ollama(instruction, payload, schema, tokens)
                answer = result["message"]["content"].strip()
                input_tokens = result.get("prompt_eval_count", 0)
                output_tokens = result.get("eval_count", 0)
            usage = LLMTokenUsage(input_token_count=input_tokens, output_token_count=output_tokens,
                                  total_token_count=input_tokens + output_tokens)
            recorded = suggestions if kind == "extraction" and payload["answer"] == explanation else ()
            self.output = ChatResponse(chat_history=[], text=native_judge_output(kind, answer, recorded), usage=usage)

    return OllamaJudge()


def all_cited_policy_sections(receipt, evidence, saved_review):
    """Resolve the full source text for each citation displayed on the review."""
    approved = approved_sections(receipt)
    source_keys = ("scope_currency", "source_reference")

    def key(section):
        return tuple(section[field] for field in source_keys)

    saved = {key(section): section for section in saved_review["policy_sections"]}
    if (len(saved) != len(saved_review["policy_sections"])
            or any(approved.get(identity) != section for identity, section in saved.items())
            or any((finding["currency"], reference) not in saved
                   for finding in saved_review["findings"] for reference in finding["policy_references"])):
        raise ValueError("The review's policy sections differ from the verified sources.")

    catalog = PolicyCatalog()
    sections = {}
    for citation in evidence["passages"]:
        source = catalog.get_section(citation["policy_id"], citation["version"], citation["section_id"])
        sections[key(citation)] = {**citation, "text": source["text"]}
    for section in saved.values():
        sections.setdefault(key(section), section)
    return list(sections.values())


def _sdk_claim_assessments(outcome):
    """Summarize the same native claim labels used to compute faithfulness."""
    claims, labels = outcome["response_claims"], outcome["retrieved2response"]
    if not isinstance(claims, list) or not isinstance(labels, list) or len(claims) != len(labels):
        raise ValueError("The IAT evaluator returned incomplete claim evidence.")
    assessments = []
    for claim, matches in zip(claims, labels):
        if isinstance(claim, list):
            text = " ".join(claim)
        else:
            text = claim
        if (not isinstance(text, str) or not text.strip() or not isinstance(matches, list)
                or not matches or not set(matches) <= {"Entailment", "Neutral", "Contradiction"}):
            raise ValueError("The IAT evaluator returned an invalid claim assessment.")
        status = ("SUPPORTED" if "Entailment" in matches else
                  "CONTRADICTED" if "Contradiction" in matches else "NOT_SUPPORTED")
        assessments.append({"claim": text, "status": status})
    expected = sum(item["status"] == "SUPPORTED" for item in assessments) / len(assessments) if assessments else 0
    if not math.isclose(outcome["metrics"]["faithfulness"], expected):
        raise ValueError("The native claim labels and faithfulness score disagree.")
    return assessments


def receipt_reference_answer(receipt):
    return _format_reference(receipt_claims(receipt))


def _format_reference(claims):
    return "\n".join(" ".join(claim).rstrip(".") + "." for claim in claims)


def evaluate_explanation(report, snapshot, reference, *, policy_sections=None, reference_claims=None):
    if report.get("status") != "COMPLETE":
        raise ValueError("A completed browser review is required.")
    result = report["result"]
    receipt, evidence = result["calculation_receipt"], result["policy_evidence"]
    answer = result.get("model_explanation")
    if not isinstance(answer, str) or not answer.strip() or not reference.strip():
        raise ValueError("The saved explanation and reference answer must both contain text.")
    if reconcile(snapshot) != receipt or _citations_status(evidence, receipt) != "PASS":
        raise ValueError("The saved receipt or policy citations could not be verified.")

    context = evidence_context(
        receipt, evidence["passages"] if policy_sections is None else policy_sections,
        review_findings=(result.get("review_report") or {}).get("findings", ()),
    )
    if len(context.encode()) > MAX_EVALUATION_CONTEXT or max(len(answer.encode()), len(reference.encode())) > 10_000:
        raise EvaluationTooLarge("This saved review is too large for the local judge context.")
    evaluator = _native_evaluator()
    # The SDK wrapper returns only scores. Invoke the same native evaluator
    # through its SDK adapter to keep its claim-by-claim output as well.
    suggestions = recorded_suggestions(answer, result.get("invoice_explanation") or [])
    action_claims = _structured_action_claims(result, answer)
    displayed_facts = None
    if result.get("model_explanation_format") == RECEIPT_NARRATIVE_FORMAT:
        summary, facts = receipt_summary(receipt)
        if summary == result.get("model_summary") == action_claims[0]:
            displayed_facts = facts
    scorer = evaluator.RAGCheckerEvaluator(
        metrics=list(METRICS), llm_model=_ollama_tool(
            answer.strip(), suggestions, reference.strip(), reference_claims,
            action_claims=action_claims, displayed_facts=displayed_facts,
        ),
    )
    record = scorer.create_input_record(
        report["execution_id"],
        "Explain the important reconciliation discrepancies and any policy-supported review actions.",
        answer, [context], reference,
    )
    native = scorer.get_evaluator(record)
    native_type = type(native)
    sdk_batch = native_type._llm_func_
    def judge(tool, prompts):
        return _batch_judgments(
            prompts, lambda values: sdk_batch(tool, values),
            verified_facts=set(receipt_claims(receipt)) if displayed_facts is not None else (),
            displayed_facts=set(displayed_facts or ()), explanation=answer.strip(),
        )

    with patch.object(native_type, "_llm_func_", judge):
        native.invoke()
    outcome = native.output["results"][0]
    scores = {key: outcome["metrics"].get(key) for key in METRICS}
    if not all(type(score) in (int, float) and math.isfinite(score) and 0 <= score <= 1
               for score in scores.values()):
        raise ValueError("The IAT evaluator did not return the requested scores on its zero-to-one scale.")
    return {
        "execution_id": report["execution_id"],
        "evaluation_sdk": metadata.version("iat-evaluation-sdk"),
        "jishnu": metadata.version("jishnu"),
        "judge_model": MODEL,
        "evaluation_method": EVALUATION_METHOD,
        "metrics": scores,
        "claim_assessments": _sdk_claim_assessments(outcome),
        "ai_explanation": answer,
        "reference_answer": reference,
    }


def compare_policy_evidence(report, snapshot, reference):
    if report.get("status") != "COMPLETE":
        raise ValueError("A completed browser review is required.")
    result = report["result"]
    receipt, evidence = result["calculation_receipt"], result["policy_evidence"]
    if reconcile(snapshot) != receipt or _citations_status(evidence, receipt) != "PASS":
        raise ValueError("The saved receipt or Oracle passages could not be verified.")
    sections = all_cited_policy_sections(receipt, evidence, result["review_report"])
    prior = result.get("response_evaluation") or {}
    prior_comparison = prior.get("comparison") or {}
    before = prior_comparison.get("before") if prior_comparison else prior
    prior_is_compatible = (
        prior.get("judge_model") == MODEL and prior.get("evaluation_sdk") == "1.1.24"
        and prior.get("evaluation_method") == EVALUATION_METHOD and bool(prior_comparison)
        and isinstance(before, dict) and all(
            type(before.get(name)) in (int, float) and 0 <= before[name] <= 1 for name in METRICS)
    )
    baseline = ({name: before[name] for name in METRICS} if prior_is_compatible
                else evaluate_explanation(report, snapshot, reference)["metrics"])
    expanded = evaluate_explanation(report, snapshot, reference, policy_sections=sections)
    oracle_keys = {(item["scope_currency"], item["source_reference"]) for item in evidence["passages"]}
    added = [item["source_reference"] for item in sections
             if (item["scope_currency"], item["source_reference"]) not in oracle_keys]
    expanded["comparison"] = {
        "before": baseline,
        "before_sections": len(oracle_keys),
        "after_sections": len(sections),
        "baseline_source": (prior_comparison.get("baseline_source", "SAVED")
                            if prior_is_compatible else "RERUN"),
        "added_policy_references": added,
    }
    return expanded


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    report_source = parser.add_mutually_exclusive_group(required=True)
    report_source.add_argument("--report", type=Path)
    report_source.add_argument("--stdin-report", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--snapshot", type=Path, required=True)
    reference_mode = parser.add_mutually_exclusive_group()
    reference_mode.add_argument("--reference", type=Path)
    reference_mode.add_argument("--receipt-reference", action="store_true", help="Use expected findings built from the receipt")
    parser.add_argument("--output", type=Path)
    evidence_mode = parser.add_mutually_exclusive_group()
    evidence_mode.add_argument("--compare-evidence", action="store_true", help="Compare Oracle retrieval with all cited sections")
    evidence_mode.add_argument("--all-cited", action="store_true", help="Score with every verified policy section cited by the review")
    args = parser.parse_args(argv)
    args.receipt_reference = args.receipt_reference or args.reference is None
    if args.receipt_reference and args.compare_evidence:
        parser.error("--compare-evidence requires an explicit --reference")
    try:
        inputs = {path.resolve() for path in (args.report, args.snapshot, args.reference) if path}
        if args.output and args.output.resolve() in inputs:
            raise ValueError("The output must differ from the input files.")
        if args.stdin_report:
            payload = sys.stdin.buffer.read(10 * 1024 * 1024 + 1)
            if len(payload) > 10 * 1024 * 1024:
                raise EvaluationTooLarge("The review exceeds the evaluation size limit.")
            report = json.loads(payload)
        else:
            report = read_json(args.report)
        snapshot = read_json(args.snapshot)
        reference = "" if args.receipt_reference else args.reference.read_text(encoding="utf-8").strip()
        if args.receipt_reference:
            result = report["result"]
            receipt = result["calculation_receipt"]
            sections = all_cited_policy_sections(receipt, result["policy_evidence"], result["review_report"])
            claims = receipt_claims(receipt)
            reference = _format_reference(claims)
            summary = evaluate_explanation(report, snapshot, reference, policy_sections=sections, reference_claims=claims)
            summary["reference_source"] = "RECEIPT"
        elif args.compare_evidence:
            summary = compare_policy_evidence(report, snapshot, reference)
        elif args.all_cited:
            result = report["result"]
            sections = all_cited_policy_sections(result["calculation_receipt"], result["policy_evidence"], result["review_report"])
            summary = evaluate_explanation(report, snapshot, reference, policy_sections=sections)
            summary["policy_section_count"] = len(sections)
            summary["policy_references"] = [section["source_reference"] for section in sections]
        else:
            summary = evaluate_explanation(report, snapshot, reference)
        encoded = json.dumps(summary, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded, encoding="utf-8")
        print(encoded, end="")
    except EvaluationTooLarge as error:
        print(str(error), file=sys.stderr)
        return 3
    except (AttributeError, ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(f"Response evaluation failed ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
