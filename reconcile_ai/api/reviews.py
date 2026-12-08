"""Persistent local review executions with a bounded queue."""

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unicodedata

from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reviews.findings import build_review_report
from reconcile_ai.api.storage import StoreError


class ServiceBusy(RuntimeError):
    pass


async def native_agent_runner(question, *, data_root, cases):
    from reconcile_ai.agents.runner import run_browser_review
    return await run_browser_review(data_root=data_root, cases=cases)


class ReconciliationService:
    def __init__(self, store, settings, runner=None):
        self.store, self.settings = store, settings
        self.runner = native_agent_runner if runner is None else runner
        self.tasks = {}
        self.model_lock = asyncio.Lock()
        self.submission_lock = asyncio.Lock()
        self.closing = False
        self.snapshots = Path(settings.private_root).resolve() / "snapshots"
        if self.snapshots.is_symlink() or (hasattr(self.snapshots, "is_junction") and self.snapshots.is_junction()):
            raise ValueError("INVALID_SNAPSHOT_DIRECTORY")
        self.snapshots.mkdir(parents=True, exist_ok=True)
        if not self.snapshots.resolve().is_relative_to(Path(settings.private_root).resolve()):
            raise ValueError("INVALID_SNAPSHOT_DIRECTORY")

    def create_case(self, owner, payload):
        return self.store.create_case(owner, payload)

    async def submit(self, owner, case_id, idempotency_key):
        async with self.submission_lock:
            if self.closing:
                raise ServiceBusy()
            existing = self.store.find_run(owner, case_id, idempotency_key)
            if existing is not None:
                return existing
            if len(self.tasks) >= self.settings.max_pending:
                # Rejected admission neither duplicates a snapshot nor consumes
                # an idempotency key. The same request can retry when space frees.
                raise ServiceBusy()
            row = self.store.reserve_run(owner, case_id, idempotency_key)
            if row["reused"]:
                return row
            task = asyncio.create_task(self._execute(owner, row), name=row["execution_id"])
            self.tasks[row["execution_id"]] = task
            task.add_done_callback(lambda _task, identifier=row["execution_id"]: self.tasks.pop(identifier, None))
            return row

    def _verify_snapshot(self, path, row):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("INVALID_SNAPSHOT_FILE")
        from reconcile_ai.__main__ import read_json
        actual = reconcile(read_json(path))
        if actual["input_sha256"] != row["input_sha256"] or actual["run_id"] != row["engine_run_id"]:
            raise ValueError("SNAPSHOT_INTEGRITY_FAILED")

    def _materialize(self, row):
        path = self.snapshots / (row["execution_id"] + ".json")
        encoded = json.dumps(row["payload"], sort_keys=True, ensure_ascii=False)
        if (self.snapshots.is_symlink()
                or (hasattr(self.snapshots, "is_junction") and self.snapshots.is_junction())
                or not self.snapshots.resolve().is_relative_to(Path(self.settings.private_root).resolve())):
            raise ValueError("INVALID_SNAPSHOT_DIRECTORY")
        if path.exists() or path.is_symlink():
            self._verify_snapshot(path, row)
            return path
        descriptor, temporary_name = tempfile.mkstemp(dir=self.snapshots, prefix="snapshot-", suffix=".tmp")
        temporary = Path(temporary_name)
        try:
            file = os.fdopen(descriptor, "w", encoding="utf-8")
            descriptor = None
            with file:
                file.write(encoded)
                file.flush()
                os.fsync(file.fileno())
            self._verify_snapshot(temporary, row)
            if path.exists() or path.is_symlink():
                self._verify_snapshot(path, row)
            else:
                os.replace(temporary, path)
            self._verify_snapshot(path, row)
            return path
        finally:
            if descriptor is not None:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)

    async def _execute(self, owner, row):
        identifier = row["execution_id"]
        try:
            async with self.model_lock:
                path = self._materialize(row)
                question = f"Prepare a reconciliation review of registered case {row['case_id']} using its exact balances and relevant policy evidence."
                result = await self.runner(question, data_root=self.snapshots,
                                           cases={row["case_id"]: path.name})
                from reconcile_ai.reviews.narrative import MODEL_NARRATIVE_FORMAT, RECEIPT_NARRATIVE_FORMAT
                explanation = result.get("model_explanation")
                if (explanation and result.get("model_explanation_format") not in {
                        "VERIFIED_INVOICE_EXPLANATION", MODEL_NARRATIVE_FORMAT, RECEIPT_NARRATIVE_FORMAT}
                        and any(character.isnumeric() or unicodedata.category(character) == "Sc"
                                for character in explanation)):
                    result = {**result, "model_explanation": None,
                              "explanation_verification": "WITHHELD_NUMERIC_CONTENT"}
                receipt = result.get("calculation_receipt")
                if receipt is None and result.get("agent_status") == "ERROR":
                    receipt = reconcile(row["payload"])
                if receipt is not None:
                    review = result.get("review_report") or build_review_report(receipt)
                    result = {**result, "calculation_receipt": receipt, "review_report": review}
                self.store.complete_run(owner, identifier, result)
        except asyncio.CancelledError:
            self._fail_safely(owner, identifier, "INTERRUPTED")
            raise
        except Exception:
            self._fail_safely(owner, identifier, "SERVICE_EXECUTION_FAILED")

    def _fail_safely(self, owner, execution_id, code):
        try:
            self.store.fail_run(owner, execution_id, code)
        except StoreError:
            # On a storage outage the PENDING row is recovered on next startup.
            pass

    async def shutdown(self):
        self.closing = True
        pending = list(self.tasks.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
