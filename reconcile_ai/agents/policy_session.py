"""Session-owned demo-policy evidence, separate from calculation receipts."""

from copy import deepcopy
import math
import re

from reconcile_ai.agents.session import CaseSession
from reconcile_ai.policy.database import DatabaseNotConfigured


POLICY_TOOL_NAME = "retrieve_financial_policies"
POLICY_STATUSES = {"RETRIEVED_DEMO_POLICIES", "INSUFFICIENT_EVIDENCE"}
_SHA256 = re.compile(r"[0-9a-f]{64}")


async def _retrieve_for_receipt(receipt):
    # Import only on an actual tool call, not a config check or core invocation.
    from reconcile_ai.policy.retrieval import retrieve_for_receipt
    return await retrieve_for_receipt(receipt)


def _text(value, maximum=160):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum and all(
        ord(character) >= 32 or character in "\n\r\t" for character in value
    )


def _validated_evidence(value, receipt):
    """Accept bounded provenance-bearing evidence for this exact stored run."""
    if not isinstance(value, dict) or value.get("status") not in POLICY_STATUSES:
        raise ValueError("Invalid policy evidence")
    if (value.get("run_id") != receipt["run_id"] or value.get("as_of_date") != receipt["as_of_date"]
            or value.get("demo_only") is not True or value.get("business_entity") != "DEMO_ENTITY"
            or value.get("jurisdiction") != "DEMO_ONLY" or not _text(value.get("policy_retrieval_id"))
            or not _text(value.get("corpus_id")) or not isinstance(value.get("corpus_sha256"), str)
            or _SHA256.fullmatch(value["corpus_sha256"]) is None
            or value.get("external_actions_executed") != []):
        raise ValueError("Policy evidence does not identify this demo run")
    missing = value.get("missing_topics")
    passages = value.get("passages")
    if (not isinstance(missing, list) or len(missing) > 64
            or not all(isinstance(topic, dict) and set(topic) == {"currency", "topic"}
                       and _text(topic["currency"], 16) and _text(topic["topic"], 80) for topic in missing)
            or not isinstance(passages, list) or len(passages) > 8
            or (value["status"] == "RETRIEVED_DEMO_POLICIES" and not passages)):
        raise ValueError("Policy evidence exceeds its supported bounds")
    clean_passages = []
    for passage in passages:
        if not isinstance(passage, dict) or not all(_text(passage.get(key), 700 if key == "text" else 300)
                for key in ("policy_id", "version", "section_id", "source_reference", "text")):
            raise ValueError("Policy passage lacks bounded provenance")
        score = passage.get("similarity_score")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise ValueError("Policy passage has an invalid score")
        clean = {key: passage[key] for key in
                 ("policy_id", "version", "section_id", "source_reference", "text", "similarity_score")}
        for key in ("source_sha256", "reviewed_sha256"):
            if key in passage:
                if not isinstance(passage[key], str) or _SHA256.fullmatch(passage[key]) is None:
                    raise ValueError("Policy passage has an invalid source hash")
                clean[key] = passage[key]
        for key in ("effective_from", "effective_to", "scope_currency", "topic", "chunk_id", "title"):
            if key in passage:
                if passage[key] is not None and not _text(passage[key], 160):
                    raise ValueError("Policy passage has invalid metadata")
                clean[key] = passage[key]
        if "topics" in passage:
            topics = passage["topics"]
            if (not isinstance(topics, list) or not 1 <= len(topics) <= 16
                    or not all(_text(topic, 80) for topic in topics)
                    or len(set(topics)) != len(topics)):
                raise ValueError("Policy passage has invalid topic coverage")
            clean["topics"] = list(topics)
        clean_passages.append(clean)
    evidence = {
        **{key: value[key] for key in ("status", "run_id", "policy_retrieval_id", "as_of_date",
                                      "demo_only", "business_entity", "jurisdiction", "corpus_id", "corpus_sha256")},
        "passages": clean_passages, "missing_topics": deepcopy(missing), "external_actions_executed": [],
    }
    if "search_questions" in value:
        questions = value["search_questions"]
        if (not isinstance(questions, dict) or len(questions) > 16
                or not all(_text(topic, 80) and _text(question, 240) and question.isprintable()
                           for topic, question in questions.items())):
            raise ValueError("Policy evidence has invalid search questions")
        evidence["search_questions"] = dict(questions)
    return evidence


class PolicyAwareSession(CaseSession):
    """A calculation session with optional, explicitly synthetic policy RAG."""

    def __init__(self, data_root, cases):
        super().__init__(data_root, cases)
        self._policy_evidence: dict[str, dict] = {}

    async def retrieve_policies(self, run_id: str) -> dict:
        try:
            receipt = self.get_receipt(run_id)
        except KeyError:
            identifiers = {"run_id": run_id} if self._valid_run_id(run_id) else {}
            return self._error(POLICY_TOOL_NAME, "UNKNOWN_RUN", **identifiers)
        # A failed refresh must not silently reuse an older successful lookup.
        self._policy_evidence.pop(run_id, None)
        try:
            evidence = _validated_evidence(await _retrieve_for_receipt(deepcopy(receipt)), receipt)
        except DatabaseNotConfigured:
            return self._error(POLICY_TOOL_NAME, "POLICY_DATABASE_NOT_CONFIGURED", run_id=run_id)
        except ValueError:
            return self._error(POLICY_TOOL_NAME, "INVALID_POLICY_EVIDENCE", run_id=run_id)
        except Exception:
            return self._error(POLICY_TOOL_NAME, "POLICY_RETRIEVAL_FAILED", run_id=run_id)
        self._policy_evidence[run_id] = deepcopy(evidence)
        self._events.append({"tool_name": POLICY_TOOL_NAME, "status": evidence["status"],
                             "run_id": run_id, "policy_retrieval_id": evidence["policy_retrieval_id"]})
        return deepcopy(evidence)

    def get_policy_evidence(self, run_id: str) -> dict | None:
        if not self._valid_run_id(run_id):
            return None
        return deepcopy(self._policy_evidence.get(run_id))
