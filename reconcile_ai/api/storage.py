"""Owner-bound local service persistence with atomic execution reservations.

The database path and owner principal come from trusted service configuration.
No model, external database, SDK or financial action is invoked here. Transactions
are short and never span agent/model execution.
"""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from reconcile_ai.reconciliation.engine import reconcile
from reconcile_ai.reconciliation.models import InputValidationError, parse_input


_CASE_ID = re.compile(r"case-[0-9a-f]{32}")
_EXECUTION_ID = re.compile(r"exec-[0-9a-f]{32}")
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")


class StoreError(RuntimeError):
    """Storage failed without exposing paths, SQL or record contents."""

    def __init__(self):
        super().__init__("Local service storage is unavailable")


class StoreNotFound(StoreError):
    def __init__(self):
        RuntimeError.__init__(self, "Requested resource was not found")


class StoreConflict(StoreError):
    def __init__(self):
        RuntimeError.__init__(self, "Operation conflicts with stored execution state")


class StoreInputError(ValueError):
    def __init__(self):
        super().__init__("Service storage input is invalid")


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _owner(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or value != value.strip() or not value.isprintable()):
        raise StoreInputError()
    return value


def _json_default(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("Unsupported snapshot value")


def _encode(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise StoreInputError() from None


def _normalize_snapshot(payload):
    try:
        parsed = parse_input(payload)
        normalized = json.loads(json.dumps(asdict(parsed), default=_json_default, sort_keys=True,
                                           separators=(",", ":"), ensure_ascii=False, allow_nan=False))
        # Validate cross-record links, conflicting IDs, refund limits and dates.
        receipt = reconcile(normalized)
    except (InputValidationError, TypeError, ValueError, RecursionError, OverflowError):
        raise StoreInputError() from None
    return _encode(normalized), receipt


class ServiceStore:
    """A local SQLite store. No deletion, reset or automatic retry API exists."""

    def __init__(self, db_path: Path):
        try:
            self._db_path = Path(db_path).resolve()
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError, TypeError):
            raise StoreError() from None
        with self._connection() as connection:
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise StoreError()
        with self._transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS cases (
                    case_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    input_sha256 TEXT NOT NULL,
                    as_of_date TEXT NOT NULL,
                    engine_run_id TEXT NOT NULL,
                    engine_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    UNIQUE(owner, case_id)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS executions (
                    execution_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('PENDING', 'COMPLETE', 'ERROR')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    input_sha256 TEXT NOT NULL,
                    as_of_date TEXT NOT NULL,
                    engine_run_id TEXT NOT NULL,
                    engine_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    result_json TEXT,
                    error_code TEXT,
                    UNIQUE(owner, idempotency_key),
                    FOREIGN KEY(owner, case_id) REFERENCES cases(owner, case_id)
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS executions_owner_case ON executions(owner, case_id)")
            self._has_allocation_history = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'allocation_confirmations'"
            ).fetchone() is not None

    @contextmanager
    def _connection(self):
        connection = None
        try:
            connection = sqlite3.connect(self._db_path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA synchronous=FULL")
            yield connection
        except sqlite3.Error:
            raise StoreError() from None
        finally:
            if connection is not None:
                connection.close()

    @contextmanager
    def _transaction(self):
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _case_metadata(row):
        return {key: row[key] for key in ("case_id", "created_at", "input_sha256", "as_of_date",
                                          "engine_run_id", "engine_version")}

    @staticmethod
    def _execution(row, *, payload=False, reused=None):
        result = {key: row[key] for key in ("execution_id", "case_id", "status", "created_at", "updated_at",
                  "input_sha256", "as_of_date", "engine_run_id", "engine_version", "error_code")}
        result["result"] = json.loads(row["result_json"]) if row["result_json"] is not None else None
        if payload:
            result["payload"] = json.loads(row["payload_json"])
        if reused is not None:
            result["reused"] = reused
        return result

    def create_case(self, owner: str, payload: dict) -> dict:
        owner = _owner(owner)
        encoded, receipt = _normalize_snapshot(payload)
        case_id, created = "case-" + uuid4().hex, _now()
        with self._transaction() as connection:
            connection.execute("""
                INSERT INTO cases(case_id, owner, created_at, input_sha256, as_of_date,
                                  engine_run_id, engine_version, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (case_id, owner, created, receipt["input_sha256"], receipt["as_of_date"],
                  receipt["run_id"], receipt["engine_version"], encoded))
            row = connection.execute("SELECT * FROM cases WHERE owner = ? AND case_id = ?", (owner, case_id)).fetchone()
            return self._case_metadata(row)

    def get_case(self, owner: str, case_id: str) -> dict:
        owner = _owner(owner)
        if not isinstance(case_id, str) or _CASE_ID.fullmatch(case_id) is None:
            raise StoreNotFound()
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM cases WHERE owner = ? AND case_id = ?", (owner, case_id)).fetchone()
            if row is None:
                raise StoreNotFound()
            return {**self._case_metadata(row), "payload": json.loads(row["payload_json"])}

    def reserve_run(self, owner: str, case_id: str, idempotency_key: str) -> dict:
        owner = _owner(owner)
        if not isinstance(case_id, str) or _CASE_ID.fullmatch(case_id) is None:
            raise StoreNotFound()
        if not isinstance(idempotency_key, str) or _IDEMPOTENCY_KEY.fullmatch(idempotency_key) is None:
            raise StoreInputError()
        with self._transaction() as connection:
            case = connection.execute("SELECT * FROM cases WHERE owner = ? AND case_id = ?", (owner, case_id)).fetchone()
            if case is None:
                raise StoreNotFound()
            existing = connection.execute("SELECT * FROM executions WHERE owner = ? AND idempotency_key = ?",
                                          (owner, idempotency_key)).fetchone()
            if existing is not None:
                if existing["case_id"] != case_id:
                    raise StoreConflict()
                return self._execution(existing, payload=True, reused=True)
            execution_id, created = "exec-" + uuid4().hex, _now()
            connection.execute("""
                INSERT INTO executions(execution_id, owner, case_id, idempotency_key, status,
                    created_at, updated_at, input_sha256, as_of_date, engine_run_id, engine_version, payload_json)
                VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?)
            """, (execution_id, owner, case_id, idempotency_key, created, created,
                  case["input_sha256"], case["as_of_date"], case["engine_run_id"], case["engine_version"], case["payload_json"]))
            row = connection.execute("SELECT * FROM executions WHERE owner = ? AND execution_id = ?",
                                     (owner, execution_id)).fetchone()
            return self._execution(row, payload=True, reused=False)

    def find_run(self, owner: str, case_id: str, idempotency_key: str) -> dict | None:
        """Read an existing reservation without consuming a new key."""
        owner = _owner(owner)
        if not isinstance(case_id, str) or _CASE_ID.fullmatch(case_id) is None:
            raise StoreNotFound()
        if not isinstance(idempotency_key, str) or _IDEMPOTENCY_KEY.fullmatch(idempotency_key) is None:
            raise StoreInputError()
        with self._connection() as connection:
            case = connection.execute("SELECT case_id FROM cases WHERE owner = ? AND case_id = ?",
                                      (owner, case_id)).fetchone()
            if case is None:
                raise StoreNotFound()
            row = connection.execute("SELECT * FROM executions WHERE owner = ? AND idempotency_key = ?",
                                     (owner, idempotency_key)).fetchone()
            if row is None:
                return None
            if row["case_id"] != case_id:
                raise StoreConflict()
            return self._execution(row, payload=True, reused=True)

    @staticmethod
    def _result_values(result, row):
        if not isinstance(result, dict) or result.get("agent_status") not in {"COMPLETE", "ERROR"}:
            raise StoreInputError()
        receipt = result.get("calculation_receipt")
        if result["agent_status"] == "COMPLETE" and receipt is None:
            raise StoreConflict()
        if receipt is not None and (not isinstance(receipt, dict)
                or receipt.get("input_sha256") != row["input_sha256"]
                or receipt.get("run_id") != row["engine_run_id"]):
            raise StoreConflict()
        evidence = result.get("policy_evidence")
        if evidence is not None and (not isinstance(evidence, dict) or evidence.get("run_id") != row["engine_run_id"]):
            raise StoreConflict()
        status = result["agent_status"]
        error_code = None
        if status == "ERROR":
            code = result.get("error_code")
            error_code = code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else "AGENT_EXECUTION_FAILED"
        return status, _encode(result), error_code

    def complete_run(self, owner: str, execution_id: str, result: dict) -> dict:
        owner = _owner(owner)
        if not isinstance(execution_id, str) or _EXECUTION_ID.fullmatch(execution_id) is None:
            raise StoreNotFound()
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM executions WHERE owner = ? AND execution_id = ?",
                                     (owner, execution_id)).fetchone()
            if row is None:
                raise StoreNotFound()
            status, encoded, error_code = self._result_values(result, row)
            if row["status"] != "PENDING":
                if row["status"] == status and row["result_json"] == encoded and row["error_code"] == error_code:
                    return self._execution(row)
                raise StoreConflict()
            connection.execute("""
                UPDATE executions SET status = ?, updated_at = ?, result_json = ?, error_code = ?
                WHERE owner = ? AND execution_id = ? AND status = 'PENDING'
            """, (status, _now(), encoded, error_code, owner, execution_id))
            updated = connection.execute("SELECT * FROM executions WHERE owner = ? AND execution_id = ?",
                                         (owner, execution_id)).fetchone()
            return self._execution(updated)

    def fail_run(self, owner: str, execution_id: str, error_code: str) -> dict:
        if not isinstance(error_code, str) or _ERROR_CODE.fullmatch(error_code) is None:
            raise StoreInputError()
        return self.complete_run(owner, execution_id, {"agent_status": "ERROR", "error_code": error_code,
                                                       "external_actions_executed": []})

    def get_run(self, owner: str, execution_id: str) -> dict:
        owner = _owner(owner)
        if not isinstance(execution_id, str) or _EXECUTION_ID.fullmatch(execution_id) is None:
            raise StoreNotFound()
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM executions WHERE owner = ? AND execution_id = ?",
                                     (owner, execution_id)).fetchone()
            if row is None:
                raise StoreNotFound()
            result = self._execution(row)
            if self._has_allocation_history:
                allocation = connection.execute("""
                    SELECT source_execution_id, payment_id, invoice_id
                    FROM allocation_confirmations WHERE owner = ? AND execution_id = ?
                """, (owner, execution_id)).fetchone()
                if allocation is not None:
                    result["allocation_confirmation"] = dict(allocation)
            return result

    def save_response_evaluation(self, owner: str, execution_id: str, scores: dict) -> None:
        """Attach scores to a completed review without changing its status or receipt."""
        owner = _owner(owner)
        with self._transaction() as connection:
            row = connection.execute("SELECT status, result_json FROM executions WHERE owner = ? AND execution_id = ?",
                                     (owner, execution_id)).fetchone()
            if row is None:
                raise StoreNotFound()
            if row["status"] != "COMPLETE" or not row["result_json"]:
                raise StoreConflict()
            result = json.loads(row["result_json"])
            result["response_evaluation"] = scores
            connection.execute("UPDATE executions SET result_json = ? WHERE owner = ? AND execution_id = ?",
                               (_encode(result), owner, execution_id))

    def mark_interrupted_runs(self) -> int:
        """Startup-only recovery: never automatically execute a pending run again."""
        result = _encode({"agent_status": "ERROR", "error_code": "INTERRUPTED", "external_actions_executed": []})
        with self._transaction() as connection:
            cursor = connection.execute("""
                UPDATE executions SET status = 'ERROR', updated_at = ?, error_code = 'INTERRUPTED',
                    result_json = COALESCE(result_json, ?) WHERE status = 'PENDING'
            """, (_now(), result))
            return cursor.rowcount
