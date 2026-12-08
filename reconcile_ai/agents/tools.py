"""Real IAT LambdaFunction adapters, imported only when the SDK is available.

These follow the reference's constructor-free subclass and .config injection
pattern. Business logic stays in the independently tested CaseSession.
"""

import json

from iat_agent.lambdas.lambda_type import LambdaFunction
from langchain.tools import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from reconcile_ai.agents.session import CaseSession
from reconcile_ai.agents.policy_session import PolicyAwareSession


RECEIPT_REFERENCE = r"^(?:receipt-[1-9][0-9]*|run-[0-9a-f]{64})$"


class SDKToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def allow_framework_runtime(cls, value):
        # IAT 2.6.3's LangChain wrapper causes ToolNode to inject a runtime
        # object before schema validation. It is not a model-visible argument.
        # Accept only the actual SDK type; arbitrary JSON fields stay forbidden.
        if isinstance(value, dict) and isinstance(value.get("runtime"), ToolRuntime):
            return {key: item for key, item in value.items() if key != "runtime"}
        return value


class RunReconciliationInput(SDKToolInput):
    case_id: StrictStr = Field(
        min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
        description="An exact registered case ID from the request. Never a file path.",
    )


class GetReceiptInput(SDKToolInput):
    run_id: StrictStr = Field(
        max_length=68, pattern=RECEIPT_REFERENCE,
        description="A receipt_handle or exact run_id from this session. Prefer the short receipt_handle.",
    )


class RetrievePoliciesInput(SDKToolInput):
    run_id: StrictStr = Field(
        max_length=68, pattern=RECEIPT_REFERENCE,
        description="A receipt_handle or exact run_id from this session. Prefer the short receipt_handle.",
    )


class RunReconciliation(LambdaFunction):
    def __call__(self, case_id: str) -> str:
        if not isinstance(self.config, CaseSession):
            return json.dumps({"status": "ERROR", "error_code": "SESSION_UNAVAILABLE"})
        result = self.config.run_case(case_id)
        if result["status"] == "RECONCILED":
            result = {key: result[key] for key in (
                "status", "run_id", "review_required", "issue_codes", "invoice_flag_codes",
            )} | {"invoice_classifications": list(result["classification_counts"]),
                  "receipt_handle": self.config.receipt_handle(result["run_id"])}
        return json.dumps(result, ensure_ascii=False)


class GetReconciliationReceipt(LambdaFunction):
    def __call__(self, run_id: str) -> str:
        if not isinstance(self.config, CaseSession):
            return json.dumps({"status": "ERROR", "error_code": "SESSION_UNAVAILABLE"})
        return json.dumps(self.config.lookup_receipt(self.config.resolve_run_reference(run_id)), ensure_ascii=False)


class RetrieveFinancialPolicies(LambdaFunction):
    async def __call__(self, run_id: str) -> str:
        if not isinstance(self.config, PolicyAwareSession):
            return json.dumps({"status": "ERROR", "error_code": "SESSION_UNAVAILABLE"})
        evidence = await self.config.retrieve_policies(self.config.resolve_run_reference(run_id))
        if evidence["status"] == "ERROR":
            return json.dumps(evidence, ensure_ascii=False)
        # The application sends the confirmed receipt to the answer model separately.
        compact = {key: evidence[key] for key in ("status", "run_id", "policy_retrieval_id",
                   "demo_only", "missing_topics", "external_actions_executed")}
        compact["passages"] = [
            {key: passage[key] for key in ("text", "topics") if key in passage}
            for passage in evidence["passages"]
        ]
        return json.dumps(compact, ensure_ascii=False)
