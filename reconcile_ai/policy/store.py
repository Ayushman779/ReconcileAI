"""Explicit Common SDK database operations for the dedicated policy schema."""

from contextlib import asynccontextmanager
import hashlib
import json

from reconcile_ai.policy.database import load_database_settings
from reconcile_ai.policy.embeddings import DIMENSION, validate_vector


TABLE = "RA_POLICY_EMBEDDINGS"
CREATE_TABLE = """
CREATE TABLE RA_POLICY_EMBEDDINGS (
    id VARCHAR2(32) DEFAULT RAWTOHEX(SYS_GUID()) PRIMARY KEY,
    text CLOB NOT NULL,
    preserved_original_text CLOB,
    embedding VECTOR(1024, FLOAT32) NOT NULL,
    metadata CLOB NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT ra_policy_metadata_json CHECK (metadata IS JSON)
)
"""


class PolicyStoreError(RuntimeError):
    pass


@asynccontextmanager
async def policy_database():
    from iat_common.db import OracleDB
    from iat_common.models.database import IATDBConfig
    settings = load_database_settings()
    database = OracleDB(config=IATDBConfig(user=settings.user, password=settings.password, dsn=settings.dsn,
                                          min_pool_size=1, max_pool_size=2), auth_config=None)
    try:
        identity = await database.dql(
            "SELECT USER AS USERNAME, SYS_CONTEXT('USERENV','CON_NAME') AS CONTAINER_NAME FROM dual", {})
        if (identity.empty or identity["USERNAME"].iloc[0] != "RECONCILEAI"
                or identity["CONTAINER_NAME"].iloc[0] != "FREEPDB1"):
            raise PolicyStoreError("UNEXPECTED_DATABASE_IDENTITY")
        yield database
    finally:
        if not await database.close(force=True):
            raise PolicyStoreError("DATABASE_POOL_CLEANUP_FAILED")


async def validate_table(database):
    frame = await database.dql(
        "SELECT column_name, data_type FROM user_tab_columns WHERE table_name = :table_name", {"table_name": TABLE})
    actual = dict(zip(frame["COLUMN_NAME"], frame["DATA_TYPE"]))
    required = {"ID": "VARCHAR2", "TEXT": "CLOB", "PRESERVED_ORIGINAL_TEXT": "CLOB",
                "EMBEDDING": "VECTOR", "METADATA": "CLOB", "CREATED_AT": "TIMESTAMP(6)"}
    if any(actual.get(key) != value for key, value in required.items()):
        raise PolicyStoreError("POLICY_TABLE_SCHEMA_MISMATCH")


async def setup_table():
    async with policy_database() as database:
        frame = await database.dql("SELECT COUNT(*) AS N FROM user_tables WHERE table_name = :name", {"name": TABLE})
        existed = int(frame["N"].iloc[0]) != 0
        if not existed and not await database.dml(CREATE_TABLE, {}):
            raise PolicyStoreError("POLICY_TABLE_CREATION_FAILED")
        await validate_table(database)
    return {"status": "TABLE_VALIDATED" if existed else "TABLE_CREATED", "schema": "RECONCILEAI", "table": TABLE}


def decode_metadata(value):
    if isinstance(value, (str, bytes, bytearray)):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise PolicyStoreError("INVALID_STORED_POLICY_METADATA")
    return value


def stored_chunk_key(text, metadata):
    return (metadata["policy_id"], metadata["version"], metadata["section_id"], metadata["scope_currency"],
            hashlib.sha256(text.encode("utf-8")).hexdigest())


def validate_stored_chunk(text, metadata, expected):
    key = stored_chunk_key(text, metadata)
    if key not in expected:
        raise PolicyStoreError("UNRECOGNIZED_STORED_POLICY_CHUNK")
    chunk = expected[key]
    random_keys = {"chunk_id", "chunk_number", "total_chunks", "chunking_strategy", "document_context"}
    for field, value in chunk.metadata.items():
        if field not in random_keys and (field not in metadata or type(metadata[field]) is not type(value) or metadata[field] != value):
            raise PolicyStoreError("STORED_POLICY_METADATA_DIFFERS_FROM_REVIEWED_CORPUS")
    return key


async def verify_corpus(database=None, expected=None):
    from reconcile_ai.policy.ingestion import preview_chunks
    expected = preview_chunks() if expected is None else expected
    if database is None:
        async with policy_database() as connection:
            return await verify_corpus(connection, expected)
    await validate_table(database)
    frame = await database.dql(
        "SELECT text AS CONTENT, metadata AS METADATA, VECTOR_DIMENSION_COUNT(embedding) AS DIMS, embedding AS VECTOR_DATA "
        "FROM RA_POLICY_EMBEDDINGS", {})
    seen = set()
    for _, row in frame.iterrows():
        metadata = decode_metadata(row["METADATA"])
        key = validate_stored_chunk(row["CONTENT"], metadata, expected)
        if key in seen:
            raise PolicyStoreError("DUPLICATE_STORED_POLICY_CHUNK")
        if int(row["DIMS"]) != DIMENSION:
            raise PolicyStoreError("STORED_POLICY_VECTOR_DIMENSION_MISMATCH")
        validate_vector(list(row["VECTOR_DATA"]))
        seen.add(key)
    if seen != set(expected):
        raise PolicyStoreError("POLICY_CORPUS_INCOMPLETE")
    return {"status": "CORPUS_VERIFIED", "chunks": len(seen), "policies": len({key[:2] for key in seen}),
            "embedding_dimensions": DIMENSION}
