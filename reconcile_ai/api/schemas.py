"""Typed native IAT request/response contracts."""

from typing import Any, Annotated, Literal

from iat_service.models import IATRequest, IATResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reconciliation.models import InputValidationError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=None, strict=True)


class InvoiceInput(StrictModel):
    invoice_id: StrictStr
    invoice_reference: StrictStr
    customer_id: StrictStr
    currency: StrictStr
    amount: StrictStr
    issued_on: StrictStr
    due_on: StrictStr


class PaymentInput(StrictModel):
    payment_id: StrictStr
    invoice_reference: StrictStr | None = None
    customer_id: StrictStr
    currency: StrictStr
    amount: StrictStr
    paid_on: StrictStr
    status: Literal["SETTLED"]


class RefundInput(StrictModel):
    refund_id: StrictStr
    payment_id: StrictStr
    currency: StrictStr
    amount: StrictStr
    refunded_on: StrictStr
    status: Literal["SETTLED"]


class FinancialSnapshot(StrictModel):
    as_of_date: StrictStr
    invoices: Annotated[list[InvoiceInput], Field(max_length=10_000)]
    payments: Annotated[list[PaymentInput], Field(max_length=10_000)]
    refunds: Annotated[list[RefundInput], Field(max_length=10_000)] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_financial_rules(self):
        try:
            reconcile(self.model_dump())
        except InputValidationError:
            raise ValueError("INVALID_FINANCIAL_SNAPSHOT") from None
        return self


class CreateCaseRequest(IATRequest):
    model_config = ConfigDict(alias_generator=None, extra="forbid", strict=True,
                              validate_by_alias=False, validate_by_name=True)
    snapshot: FinancialSnapshot


class StartRunRequest(IATRequest):
    model_config = ConfigDict(alias_generator=None, extra="forbid", strict=True,
                              validate_by_alias=False, validate_by_name=True)
    idempotency_key: Annotated[StrictStr, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]


class ReviewQuestionRequest(IATRequest):
    model_config = ConfigDict(alias_generator=None, extra="forbid", strict=True)
    question: Annotated[StrictStr, Field(min_length=1, max_length=500, pattern=r"\S")]


class ServiceResponse(IATResponse):
    model_config = ConfigDict(alias_generator=None, populate_by_name=True, extra="forbid")
    request_id: str
    demo_only: bool = True


class HealthResponse(ServiceResponse):
    status: Literal["OK"] = "OK"
    service: Literal["ReconcileAI"] = "ReconcileAI"
    api_version: Literal["0.4.0"] = "0.4.0"


class CaseResponse(ServiceResponse):
    case_id: str
    created_at: str
    as_of_date: str
    input_sha256: str
    engine_run_id: str
    snapshot: FinancialSnapshot | None = None


class AllocationConfirmation(StrictModel):
    source_execution_id: str
    payment_id: str
    invoice_id: str


class RunResponse(ServiceResponse):
    execution_id: str
    case_id: str
    status: Literal["PENDING", "COMPLETE", "ERROR"]
    created_at: str
    updated_at: str
    reused: bool = False
    allocation_confirmation: AllocationConfirmation | None = None
    result: dict[str, Any] | None = None
    error_code: str | None = None


class ScorePair(StrictModel):
    faithfulness: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    recall: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class PolicyEvidenceComparison(StrictModel):
    before: ScorePair
    before_sections: Annotated[int, Field(ge=1)]
    after_sections: Annotated[int, Field(ge=1)]
    baseline_source: Literal["SAVED", "RERUN"]
    added_policy_references: list[str]


class ExplanationBaseline(StrictModel):
    execution_id: Annotated[str, Field(pattern=r"^exec-[0-9a-f]{32}$")]
    scores: ScorePair
    policy_section_count: Annotated[int, Field(ge=1)]


class ClaimAssessment(StrictModel):
    claim: str
    status: Literal["SUPPORTED", "NOT_SUPPORTED", "CONTRADICTED"]


class EvaluatorBaseline(StrictModel):
    scores: ScorePair
    policy_section_count: Annotated[int, Field(ge=1)]


class ResponseScores(ScorePair):
    judge_model: Literal["qwen3:1.7b", "qwen3:4b-instruct"]
    evaluation_sdk: Literal["1.1.24"]
    comparison: PolicyEvidenceComparison | None = None
    explanation_baseline: ExplanationBaseline | None = None
    claim_assessments: list[ClaimAssessment] | None = None
    evaluation_method: Literal[
        "RECEIPT_AND_POLICY_V2", "RECEIPT_AND_POLICY_V3", "RECEIPT_AND_POLICY_V4", "RECEIPT_AND_POLICY_V5",
        "RECEIPT_AND_POLICY_V6",
    ] | None = None
    evaluator_baseline: EvaluatorBaseline | None = None
    reference_source: Literal["RECEIPT"] | None = None


class EvaluationResponse(ServiceResponse):
    status: Literal["READY", "PENDING", "COMPLETE", "ERROR", "UNAVAILABLE"]
    scores: ResponseScores | None = None
    reason: Literal["COMPLETED_EXPLANATION_REQUIRED", "EVALUATOR_SETUP_REQUIRED",
                    "SCORING_CONTEXT_TOO_LARGE", "SCORING_TIMED_OUT", "EVALUATION_FAILED"] | None = None


class ReviewAnswerResponse(ServiceResponse):
    answer: str
    sources: list[str]


class ServiceErrorResponse(IATResponse):
    model_config = ConfigDict(alias_generator=None, extra="forbid")
    error_code: str
    request_id: str
