"""Application queue/snapshot checks with a local arithmetic runner, no SDK/DB service."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from reconcile_ai.__main__ import read_json
from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.api.reviews import ReconciliationService, ServiceBusy
from reconcile_ai.api.storage import ServiceStore


def snapshot():
    return {"as_of_date": "2026-11-30", "invoices": [{"invoice_id": "I1", "invoice_reference": "INV-1",
            "customer_id": "SYNTHETIC-C1", "currency": "INR", "amount": "100.00",
            "issued_on": "2026-11-01", "due_on": "2026-11-20"}], "payments": []}


class ServiceLogicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "private-data"
        self.store = ServiceStore(self.root / "service.sqlite3")
        self.settings = SimpleNamespace(private_root=self.root, max_pending=1)
        self.calls = []
        self.service = ReconciliationService(self.store, self.settings, runner=self.local_runner)
        self.addAsyncCleanup(self.service.shutdown)
        self.case = self.store.create_case("owner-a", snapshot())

    async def local_runner(self, question, *, data_root, cases):
        """Pure application fixture; does not claim native agent execution."""
        self.calls.append({"question": question, "data_root": data_root, "cases": dict(cases)})
        path = Path(data_root) / next(iter(cases.values()))
        receipt = reconcile(read_json(path))
        return {"agent_status": "COMPLETE", "error_code": None, "calculation_receipt": receipt,
                "policy_evidence": {"run_id": receipt["run_id"], "demo_only": True}, "external_actions_executed": []}

    async def drain(self):
        pending = list(self.service.tasks.values())
        if pending:
            await asyncio.gather(*pending)
        await asyncio.sleep(0)

    async def test_queue_rejection_does_not_consume_key_and_can_retry_when_free(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocking_runner(*args, **kwargs):
            entered.set()
            await release.wait()
            return await self.local_runner(*args, **kwargs)

        self.service.runner = blocking_runner
        first = await self.service.submit("owner-a", self.case["case_id"], "first")
        await entered.wait()
        with self.assertRaises(ServiceBusy):
            await self.service.submit("owner-a", self.case["case_id"], "retry-after-capacity")
        self.assertIsNone(self.store.find_run("owner-a", self.case["case_id"], "retry-after-capacity"))
        release.set()
        await self.drain()
        retried = await self.service.submit("owner-a", self.case["case_id"], "retry-after-capacity")
        self.assertFalse(retried["reused"])
        self.assertNotEqual(first["execution_id"], retried["execution_id"])
        await self.drain()
        self.assertEqual("COMPLETE", self.store.get_run("owner-a", retried["execution_id"])["status"])

    async def test_existing_replay_is_returned_even_when_queue_is_full(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocking_runner(*args, **kwargs):
            entered.set()
            await release.wait()
            return await self.local_runner(*args, **kwargs)

        self.service.runner = blocking_runner
        first = await self.service.submit("owner-a", self.case["case_id"], "same-key")
        await entered.wait()
        replayed = await self.service.submit("owner-a", self.case["case_id"], "same-key")
        self.assertTrue(replayed["reused"])
        self.assertEqual(first["execution_id"], replayed["execution_id"])
        self.assertEqual(1, len(self.service.tasks))
        release.set()
        await self.drain()
        self.assertEqual(1, len(self.calls))

    async def test_concurrent_replays_schedule_one_application_execution(self):
        results = await asyncio.gather(*(self.service.submit("owner-a", self.case["case_id"], "concurrent")
                                         for _ in range(12)))
        self.assertEqual(1, sum(not result["reused"] for result in results))
        self.assertEqual(1, len({result["execution_id"] for result in results}))
        await self.drain()
        self.assertEqual(1, len(self.calls))

    async def test_write_failure_cleans_temporary_file_and_does_not_poison_case(self):
        with patch("reconcile_ai.api.reviews.os.fsync", side_effect=OSError("synthetic write failure")):
            failed = await self.service.submit("owner-a", self.case["case_id"], "failed-write")
            await self.drain()
        self.assertEqual("ERROR", self.store.get_run("owner-a", failed["execution_id"])["status"])
        self.assertEqual([], list(self.service.snapshots.glob("*.tmp")))
        self.assertFalse((self.service.snapshots / (failed["execution_id"] + ".json")).exists())
        self.assertEqual(0, len(self.calls))
        recovered = await self.service.submit("owner-a", self.case["case_id"], "new-run-after-write-failure")
        await self.drain()
        self.assertEqual("COMPLETE", self.store.get_run("owner-a", recovered["execution_id"])["status"])
        self.assertEqual(1, len(self.calls))

    def test_atomic_snapshot_is_execution_specific_integrity_checked_and_immutable(self):
        row = self.store.reserve_run("owner-a", self.case["case_id"], "materialize")
        with patch("reconcile_ai.api.reviews.os.replace", wraps=__import__("os").replace) as replace:
            path = self.service._materialize(row)
        self.assertEqual(row["execution_id"] + ".json", path.name)
        replace.assert_called_once()
        expected = path.read_bytes()
        self.assertEqual(row["engine_run_id"], reconcile(read_json(path))["run_id"])
        with patch("reconcile_ai.api.reviews.os.replace") as replace:
            self.assertEqual(path, self.service._materialize(row))
        replace.assert_not_called()
        self.assertEqual(expected, path.read_bytes())
        self.assertEqual([], list(self.service.snapshots.glob("*.tmp")))
        changed = deepcopy(row["payload"])
        changed["invoices"][0]["amount"] = "101.00"
        path.write_text(json.dumps(changed), encoding="utf-8")
        corrupt_bytes = path.read_bytes()
        with self.assertRaises(ValueError):
            self.service._materialize(row)
        self.assertEqual(corrupt_bytes, path.read_bytes())
        other_row = self.store.reserve_run("owner-a", self.case["case_id"], "fresh-execution")
        fresh_path = self.service._materialize(other_row)
        self.assertNotEqual(path, fresh_path)
        self.assertEqual(row["engine_run_id"], reconcile(read_json(fresh_path))["run_id"])

    async def test_runner_receives_case_registry_for_actual_execution_snapshot(self):
        row = await self.service.submit("owner-a", self.case["case_id"], "registry")
        await self.drain()
        self.assertEqual({self.case["case_id"]: row["execution_id"] + ".json"}, self.calls[0]["cases"])
        self.assertEqual(self.service.snapshots, self.calls[0]["data_root"])
        self.assertEqual("COMPLETE", self.store.get_run("owner-a", row["execution_id"])["status"])

    async def test_numeric_model_commentary_is_withheld_without_losing_the_report(self):
        async def runner(*args, **kwargs):
            result = await self.local_runner(*args, **kwargs)
            return {**result, "model_explanation": "The balance is $4.50."}

        self.service.runner = runner
        queued = await self.service.submit("owner-a", self.case["case_id"], "numeric-comment")
        await self.drain()
        run = self.store.get_run("owner-a", queued["execution_id"])
        self.assertEqual("COMPLETE", run["status"])
        self.assertIsNone(run["result"]["model_explanation"])
        self.assertEqual("WITHHELD_NUMERIC_CONTENT", run["result"]["explanation_verification"])
        self.assertEqual("100.00", run["result"]["calculation_receipt"]["currency_totals"]["INR"]["outstanding"])
        self.assertTrue(run["result"]["review_report"]["findings"])


if __name__ == "__main__":
    unittest.main()
