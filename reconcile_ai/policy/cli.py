"""Step 3 policy setup, native ingestion, verification and scoped retrieval."""

import argparse
import asyncio
from importlib import metadata
import json
import os
from pathlib import Path
import sys

from reconcile_ai.policy.database import DatabaseNotConfigured, database_diagnostics, export_database_environment


ROOT = Path(__file__).resolve().parents[2]
SDK_VERSIONS = {"iat-rag-ingestion-sdk": "3.0.6", "iat-rag-retrieval-sdk": "1.1.22", "iat-common-sdk": "1.7.4"}


def check_setup():
    versions = {}
    for package, expected in SDK_VERSIONS.items():
        try:
            actual = metadata.version(package)
        except metadata.PackageNotFoundError:
            actual = None
        versions[package] = {"expected": expected, "installed": actual, "ok": actual == expected}
    result = {"python_ok": sys.version_info[:2] == (3, 12), "packages": versions,
              "database_configuration": database_diagnostics(), "database_connection": "NOT_CHECKED",
              "ingestion_status": "NOT_RUN", "embedding_connection": "NOT_CHECKED"}
    if not result["python_ok"] or not all(row["ok"] for row in versions.values()):
        result["ready"] = False
        return result
    from reconcile_ai.policy.ingestion import manifest_hash, preview_chunks
    chunks = preview_chunks()
    result.update(corpus_sha256=manifest_hash(), policy_count=len({key[:2] for key in chunks}),
                  native_chunk_count=len(chunks), offline_preview="PASSED", ready=True)
    return result


async def ingest():
    from reconcile_ai.policy.ingestion import PolicyIngestionPipeline, assemble_pipeline, preview_chunks
    from reconcile_ai.policy.store import PolicyStoreError, policy_database, validate_table, verify_corpus
    expected = preview_chunks()
    async with policy_database() as database:
        await validate_table(database)
        count = await database.dql("SELECT COUNT(*) AS N FROM RA_POLICY_EMBEDDINGS", {})
        if int(count["N"].iloc[0]):
            result = await verify_corpus(database, expected)
            result["status"] = "ALREADY_INGESTED_AND_VERIFIED"
            return result
    # SDK config construction connects synchronously; it belongs only here.
    previous_directory = Path.cwd()
    try:
        os.chdir(ROOT)
        with export_database_environment():
            pipeline = assemble_pipeline(PolicyIngestionPipeline(config_path=ROOT / "config/policy_ingestion.yaml"))
            toolkit = await pipeline.build()
            await toolkit.process_documents_in_batches()
            stats = dict(toolkit.indexer.stats)
    finally:
        os.chdir(previous_directory)
    result = await verify_corpus(expected=expected)
    if stats.get("failed_chunks") or stats.get("indexed_chunks") != len(expected):
        raise PolicyStoreError("NATIVE_INGESTION_STATISTICS_MISMATCH")
    return {**result, "status": "INGESTED_AND_VERIFIED", "native_indexer_stats": stats}


async def execute(args):
    from reconcile_ai.policy.store import setup_table, verify_corpus
    if args.setup_table:
        return await setup_table()
    if args.ingest:
        return await ingest()
    if args.verify:
        return await verify_corpus()
    from reconcile_ai.__main__ import read_json
    from reconcile_ai.reconciliation.engine import reconcile
    from reconcile_ai.policy.retrieval import retrieve_for_receipt
    receipt = reconcile(read_json(args.retrieve))
    return await retrieve_for_receipt(receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("check", "setup-table", "ingest", "verify"):
        modes.add_argument("--" + mode, action="store_true")
    modes.add_argument("--retrieve", type=Path, help="Retrieve policies for an input JSON snapshot")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        target = None
        if args.output:
            target = args.output.resolve()
            reports = (ROOT / "reports").resolve()
            if not target.is_relative_to(reports):
                raise ValueError("POLICY_OUTPUT_MUST_BE_IN_REPORTS")
        if args.check:
            result = check_setup()
        else:
            readiness = check_setup()
            if not readiness["ready"]:
                raise ValueError("POLICY_SDK_ENVIRONMENT_NOT_READY")
            result = asyncio.run(execute(args))
        if target:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(result, indent=2))
        return 0 if result.get("ready", True) and result.get("status") != "INSUFFICIENT_EVIDENCE" else 2
    except DatabaseNotConfigured as error:
        print(json.dumps({"status": "ERROR", "error_code": error.error_code}), file=sys.stderr)
        return 2
    except Exception as error:
        # No raw DB/SDK exceptions or credential-bearing config reach the user.
        print(json.dumps({"status": "ERROR", "error_type": type(error).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
