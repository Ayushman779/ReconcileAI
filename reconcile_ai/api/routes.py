"""Native IAT Service SDK app factory. No model/database work occurs on import."""

import logging
import os
from pathlib import Path
from typing import Annotated

# These SDK features are not used by this local service. Set before its module
# settings are instantiated; never dump vendor settings (they contain defaults).
os.environ["CACHE_ENABLED"] = "false"
os.environ["TRACING_ENABLED"] = "false"

from fastapi import Depends, HTTPException, Path as ApiPath, Request
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
from iat_service.iat_app import IATApp
from iat_service.router import IATRouter
from iat_service.models import (IATAppRouters, IATExceptionHandler, IATMiddleware,
                                IATRouterArgs, IATServiceConfig)

from reconcile_ai.api.settings import load_service_settings
from reconcile_ai.api.access import LocalAccessMiddleware, error_response
from reconcile_ai.api.scoring import LocalResponseScorer, ResponseEvaluation
from reconcile_ai.api.reviews import ReconciliationService, ServiceBusy
from reconcile_ai.reviews.questions import QuestionContextTooLarge, QuestionUnavailable, answer_question
from reconcile_ai.api.schemas import (CaseResponse, CreateCaseRequest, EvaluationResponse, HealthResponse,
                             ReviewAnswerResponse, ReviewQuestionRequest, RunResponse, ServiceErrorResponse,
                             StartRunRequest)
from reconcile_ai.api.storage import (ServiceStore, StoreConflict, StoreError, StoreInputError, StoreNotFound)


CASE_PATH = Annotated[str, ApiPath(pattern=r"^case-[0-9a-f]{32}$")]
RUN_PATH = Annotated[str, ApiPath(pattern=r"^exec-[0-9a-f]{32}$")]
BEARER = HTTPBearer(auto_error=False)
FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "frontend"
UI_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class PublicFrontend(StaticFiles):
    """Serve curated UI assets only; never follow links outside their directory."""

    def lookup_path(self, path):
        full_path, stat_result = super().lookup_path(path)
        if stat_result is not None:
            try:
                relative = Path(full_path).relative_to(Path(self.directory).resolve())
            except ValueError:
                return "", None
            if any(component.startswith(".") for component in relative.parts):
                return "", None
        return full_path, stat_result

    async def get_response(self, path, scope):
        components = [] if path in {"", "."} else path.replace("\\", "/").split("/")
        if any(component.startswith(".") for component in components if component):
            response = PlainTextResponse("Not found", status_code=404)
        else:
            try:
                response = await super().get_response(path, scope)
            except StarletteHTTPException as error:
                if error.status_code not in {404, 405}:
                    raise
                response = PlainTextResponse("Not found" if error.status_code == 404 else "Method not allowed",
                                             status_code=error.status_code, headers=error.headers)
        response.headers.update(UI_SECURITY_HEADERS)
        return response


def require_owner(http_request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(BEARER)):
    owner = getattr(http_request.state, "owner_id", None)
    if owner is None:
        raise HTTPException(status_code=401, detail="UNAUTHORIZED", headers={"WWW-Authenticate": "Bearer"})
    return owner


def request_id(request):
    return request.state.api_request_id


def _case_response(row, identifier, include_snapshot=False):
    return CaseResponse(request_id=identifier, case_id=row["case_id"], created_at=row["created_at"],
        as_of_date=row["as_of_date"], input_sha256=row["input_sha256"], engine_run_id=row["engine_run_id"],
        snapshot=row.get("payload") if include_snapshot else None)


def _run_response(row, identifier):
    return RunResponse(request_id=identifier, **{key: row[key] for key in (
        "execution_id", "case_id", "status", "created_at", "updated_at", "result", "error_code")},
        reused=row.get("reused", False), allocation_confirmation=row.get("allocation_confirmation"))


async def _safely(operation):
    try:
        result = operation()
        import inspect
        return await result if inspect.isawaitable(result) else result
    except StoreNotFound:
        raise HTTPException(404, "NOT_FOUND") from None
    except StoreConflict:
        raise HTTPException(409, "IDEMPOTENCY_OR_RESULT_CONFLICT") from None
    except StoreInputError:
        raise HTTPException(422, "INVALID_INPUT") from None
    except QuestionContextTooLarge:
        raise HTTPException(422, "QUESTION_CONTEXT_TOO_LARGE") from None
    except QuestionUnavailable:
        raise HTTPException(503, "FOLLOW_UP_UNAVAILABLE") from None
    except ServiceBusy:
        raise HTTPException(503, "SERVICE_BUSY", headers={"Retry-After": "10"}) from None
    except StoreError:
        raise HTTPException(503, "STORAGE_UNAVAILABLE") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(500, "INTERNAL_ERROR") from None


async def validation_error(request, _error):
    return error_response(422, "INVALID_REQUEST", request_id(request))


async def response_validation_error(request, _error):
    return error_response(500, "INTERNAL_ERROR", request_id(request))


async def http_error(request, error):
    allowed = {"UNAUTHORIZED", "NOT_FOUND", "IDEMPOTENCY_OR_RESULT_CONFLICT", "INVALID_INPUT",
               "SERVICE_BUSY", "STORAGE_UNAVAILABLE", "INTERNAL_ERROR", "QUESTION_CONTEXT_TOO_LARGE",
               "FOLLOW_UP_UNAVAILABLE"}
    code = error.detail if isinstance(error.detail, str) and error.detail in allowed else "REQUEST_FAILED"
    return error_response(error.status_code, code, request_id(request), headers=error.headers)


def create_app(settings=None, *, store=None, runner=None, scorer=None):
    """One IATApp per production process; app endpoints use fresh router classes."""
    from iat_service.configs.cache_config import cache_configs
    from iat_service.configs.tracing_configs import tracing_config
    cache_configs.cache_enabled = False
    tracing_config.tracing_enabled = False
    settings = load_service_settings() if settings is None else settings
    store = ServiceStore(Path(settings.private_root) / "service.sqlite3") if store is None else store
    interrupted = store.mark_interrupted_runs()
    service = ReconciliationService(store, settings, runner=runner)
    evaluation = ResponseEvaluation(store, service, scorer if scorer is not None else LocalResponseScorer(settings.private_root))

    class HealthRouter(IATRouter):
        async def __call__(self, http_request: Request) -> HealthResponse:
            return HealthResponse(request_id=request_id(http_request))

    class CreateCaseRouter(IATRouter):
        async def __call__(self, body: CreateCaseRequest, http_request: Request,
                           owner: str = Depends(require_owner)) -> CaseResponse:
            return await _safely(lambda: _case_response(
                service.create_case(owner, body.snapshot.model_dump()), request_id(http_request)))

    class ReadCaseRouter(IATRouter):
        async def __call__(self, case_id: CASE_PATH, http_request: Request,
                           owner: str = Depends(require_owner)) -> CaseResponse:
            return await _safely(lambda: _case_response(store.get_case(owner, case_id), request_id(http_request), True))

    class StartRunRouter(IATRouter):
        async def __call__(self, case_id: CASE_PATH, body: StartRunRequest, http_request: Request,
                           owner: str = Depends(require_owner)) -> RunResponse:
            async def submit():
                return _run_response(await service.submit(owner, case_id, body.idempotency_key), request_id(http_request))
            return await _safely(submit)

    class ReadRunRouter(IATRouter):
        async def __call__(self, execution_id: RUN_PATH, http_request: Request,
                           owner: str = Depends(require_owner)) -> RunResponse:
            return await _safely(lambda: _run_response(store.get_run(owner, execution_id), request_id(http_request)))

    class ReadEvaluationRouter(IATRouter):
        async def __call__(self, execution_id: RUN_PATH, http_request: Request,
                           owner: str = Depends(require_owner)) -> EvaluationResponse:
            return await _safely(lambda: EvaluationResponse(
                request_id=request_id(http_request), **evaluation.status(owner, execution_id)))

    class StartEvaluationRouter(IATRouter):
        async def __call__(self, execution_id: RUN_PATH, http_request: Request,
                           owner: str = Depends(require_owner)) -> EvaluationResponse:
            return await _safely(lambda: EvaluationResponse(
                request_id=request_id(http_request), **evaluation.status(owner, execution_id, start=True)))

    class ReviewQuestionRouter(IATRouter):
        async def __call__(self, execution_id: RUN_PATH, body: ReviewQuestionRequest, http_request: Request,
                           owner: str = Depends(require_owner)) -> ReviewAnswerResponse:
            async def ask():
                review = store.get_run(owner, execution_id)
                snapshot = store.get_case(owner, review["case_id"])["payload"]
                answer = await answer_question(review, snapshot, body.question.strip(), service.model_lock)
                return ReviewAnswerResponse(request_id=request_id(http_request), **answer)
            return await _safely(ask)

    definitions = [
        ("health", HealthRouter, "/api/health", ["GET"], HealthResponse, 200),
        ("create_case", CreateCaseRouter, "/api/cases", ["POST"], CaseResponse, 201),
        ("read_case", ReadCaseRouter, "/api/cases/{case_id}", ["GET"], CaseResponse, 200),
        ("start_run", StartRunRouter, "/api/cases/{case_id}/runs", ["POST"], RunResponse, 202),
        ("read_run", ReadRunRouter, "/api/runs/{execution_id}", ["GET"], RunResponse, 200),
        ("read_evaluation", ReadEvaluationRouter, "/api/runs/{execution_id}/evaluation", ["GET"], EvaluationResponse, 200),
        ("start_evaluation", StartEvaluationRouter, "/api/runs/{execution_id}/evaluation", ["POST"], EvaluationResponse, 202),
        ("review_question", ReviewQuestionRouter, "/api/runs/{execution_id}/questions", ["POST"], ReviewAnswerResponse, 200),
    ]
    # SDK 1.1.26 defaults these optional configs to None but rejects explicit
    # None under Pydantic validation; omit them as the reference does.
    config = IATServiceConfig(dbs={}, routers={
        label: IATAppRouters(label=label, router_class=router,
            router_args=IATRouterArgs(path=path, methods=methods, response_model=response, status_code=status),
            additional_kwargs={"reconciliation_service": service})
        for label, router, path, methods, response, status in definitions
    })
    application = IATApp(config=config, router_args=list(config.routers.values()),
        middlewares=[IATMiddleware(middleware_class=LocalAccessMiddleware, middleware_args={
            "api_keys": settings.api_keys, "browser_owner": settings.browser_owner})],
        shutdown_hooks={"response_evaluation": evaluation.shutdown, "reconciliation_service": service.shutdown},
        health_checks_calls={},
        exception_handlers=[IATExceptionHandler(exception=RequestValidationError, handler=validation_error),
            IATExceptionHandler(exception=ResponseValidationError, handler=response_validation_error),
            IATExceptionHandler(exception=StarletteHTTPException, handler=http_error)])
    application.logger.setLevel(logging.CRITICAL)
    app = application.app
    app.title = "ReconcileAI IAT Service"
    app.version = "0.4.0"
    app.state.reconciliation_service = service
    app.state.recovered_interrupted_runs = interrupted

    @app.get("/", include_in_schema=False)
    @app.get("/ui", include_in_schema=False)
    async def frontend_redirect():
        return RedirectResponse("/ui/", status_code=307, headers=UI_SECURITY_HEADERS)

    # check_dir=False permits app construction before optional UI assets are
    # installed. StaticFiles still checks the configured UI directory on use.
    app.mount("/ui", PublicFrontend(directory=FRONTEND_ROOT, html=True, check_dir=False,
                                    follow_symlink=False), name="frontend")
    # The native router arguments do not expose FastAPI's responses mapping.
    # Document the safe error shape used by our middleware/handlers explicitly.
    from fastapi.openapi.utils import get_openapi

    def api_schema():
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
            schema.setdefault("components", {}).setdefault("schemas", {})["ServiceErrorResponse"] = ServiceErrorResponse.model_json_schema()
            for path, operations in schema["paths"].items():
                if not path.startswith("/api/") or path == "/api/health":
                    continue
                for method, operation in operations.items():
                    if method not in {"get", "post"}:
                        continue
                    codes = [401, 422, 500, 503]
                    if "{" in path:
                        codes.append(404)
                    if method == "post":
                        codes.append(413)
                    if path.endswith("/runs"):
                        codes.append(409)
                    for code in codes:
                        operation["responses"][str(code)] = {"description": "Safe API error; no rejected input or credentials are returned.",
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ServiceErrorResponse"}}}}
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = api_schema
    return app
