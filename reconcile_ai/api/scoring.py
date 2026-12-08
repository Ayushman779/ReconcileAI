"""Run the explanation scorer off the API request path."""

import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from reconcile_ai.__main__ import read_json
from reconcile_ai.evaluation.response import EvaluationTooLarge
from reconcile_ai.evaluation.grounding import EVALUATION_METHOD
from reconcile_ai.api.settings import ROOT
from reconcile_ai.api.reviews import ServiceBusy
from reconcile_ai.api.schemas import ResponseScores


SCORING_TIMEOUT_SECONDS = 280


class LocalResponseScorer:
    def __init__(self, private_root, python=None):
        self.private_root = Path(private_root)
        self.python = Path(python) if python else ROOT / ".venv-response-evaluation" / "Scripts/python.exe"

    def available(self):
        site = self.python.parent.parent / "Lib/site-packages"
        return self.python.is_file() and all((site / name / "METADATA").is_file() for name in (
            "iat_evaluation_sdk-1.1.24.dist-info", "jishnu-26.8.1.dist-info", "click-8.3.3.dist-info",
        ))

    async def __call__(self, review):
        # Give the worker only the application report and system settings it needs.
        system_keys = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "USERPROFILE", "LOCALAPPDATA"}
        environment = {key: value for key, value in os.environ.items() if key.upper() in system_keys}
        snapshot = review["snapshot"]
        payload = json.dumps({key: value for key, value in review.items() if key != "snapshot"}).encode("utf-8")
        with TemporaryDirectory(prefix="evaluation-", dir=self.private_root) as directory:
            output = Path(directory) / "scores.json"
            snapshot_file = Path(directory) / "snapshot.json"
            snapshot_file.write_text(json.dumps(snapshot), encoding="utf-8")
            # Uvicorn's Windows selector loop does not support asyncio subprocesses.
            process = subprocess.Popen(
                [str(self.python), "-B", "-m", "reconcile_ai.evaluation.response",
                 "--stdin-report", "--snapshot", str(snapshot_file), "--receipt-reference", "--output", str(output)],
                cwd=ROOT, env=environment, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            complete = asyncio.create_task(asyncio.to_thread(
                process.communicate, payload, timeout=SCORING_TIMEOUT_SECONDS))
            try:
                await asyncio.shield(complete)
                if process.returncode == 3:
                    raise EvaluationTooLarge("The review exceeds the local judge context.")
                if process.returncode:
                    raise RuntimeError("The response scorer failed.")
                result = read_json(output)
                if result["execution_id"] != review["execution_id"]:
                    raise ValueError("The response scorer returned an unexpected review ID.")
                scores = {
                    "faithfulness": result["metrics"]["faithfulness"], "recall": result["metrics"]["recall"],
                    "judge_model": result["judge_model"], "evaluation_sdk": result["evaluation_sdk"],
                    "evaluation_method": result["evaluation_method"],
                    "claim_assessments": result["claim_assessments"],
                    "reference_source": result["reference_source"],
                }
                return scores
            finally:
                if process.poll() is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await asyncio.gather(complete, return_exceptions=True)
                await asyncio.to_thread(process.wait)


class ResponseEvaluation:
    def __init__(self, store, reconciliation, scorer):
        self.store = store
        self.reconciliation = reconciliation
        self.scorer = scorer
        self.job = None
        self.task = None
        self.error = None
        self.closing = False

    def status(self, owner, execution_id, *, start=False):
        review = self.store.get_run(owner, execution_id)
        result = review["result"] or {}
        previous = result.get("response_evaluation")
        if previous and previous.get("evaluation_method") == EVALUATION_METHOD:
            return {"status": "COMPLETE", "scores": previous}
        if (review["status"] != "COMPLETE" or not result.get("model_explanation")
                or not result.get("policy_evidence") or not result.get("review_report")):
            return {"status": "UNAVAILABLE", "reason": "COMPLETED_EXPLANATION_REQUIRED"}
        if not self.scorer.available():
            return {"status": "UNAVAILABLE", "reason": "EVALUATOR_SETUP_REQUIRED", "scores": previous}
        identifier = (owner, execution_id)
        if self.task is not None and not self.task.done():
            if identifier == self.job:
                return {"status": "PENDING", "scores": previous}
            if start:
                raise ServiceBusy()
        elif start:
            if self.closing:
                raise ServiceBusy()
            self.job, self.error = identifier, None
            self.task = asyncio.create_task(self._run(owner, review))
            return {"status": "PENDING", "scores": previous}
        if self.job == identifier and self.error:
            return {"status": "ERROR", "reason": self.error, "scores": previous}
        return {"status": "READY", "scores": previous}

    async def _run(self, owner, review):
        try:
            async with asyncio.timeout(SCORING_TIMEOUT_SECONDS), self.reconciliation.model_lock:
                case = self.store.get_case(owner, review["case_id"])
                request = {**review, "snapshot": case["payload"]}
                scores = ResponseScores.model_validate(await self.scorer(request))
                self.store.save_response_evaluation(owner, review["execution_id"], scores.model_dump(exclude_none=True))
        except asyncio.CancelledError:
            raise
        except (TimeoutError, subprocess.TimeoutExpired):
            self.error = "SCORING_TIMED_OUT"
        except EvaluationTooLarge:
            self.error = "SCORING_CONTEXT_TOO_LARGE"
        except Exception as error:
            logging.getLogger(__name__).warning("Response evaluation failed (%s)", type(error).__name__)
            self.error = "EVALUATION_FAILED"

    async def shutdown(self):
        self.closing = True
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
