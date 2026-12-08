"""Native IAT ingestion adapters for the synthetic, versioned policy corpus.

Only preview_chunks is offline. Constructing PolicyIngestionPipeline validates
database connections inside the SDK, so it is reserved for explicit ingestion.
"""

import hashlib
import json
from pathlib import Path

from iat_rag_ingestion.components.chunkers.chunker_factory import ChunkerFactory
from iat_rag_ingestion.components.indexers.base import BaseIndexer
from iat_rag_ingestion.components.indexers.oracle_indexer import OracleVectorIndexer
from iat_rag_ingestion.components.parsers.parser_processor import ParserProcessor
from iat_rag_ingestion.core.core import IATIngestionPipeline
from iat_rag_ingestion.core.db_connection_manager import OracleDBConnectionManager
from iat_rag_ingestion.models.document_models import DocumentStructure, ParsedDocument, RawDocument

from reconcile_ai.policy.catalog import PolicyCatalog
from reconcile_ai.policy.embeddings import PolicyEmbeddings


ROOT = Path(__file__).resolve().parents[2]
POLICY_ROOT = ROOT / "policies"
TABLE = "RA_POLICY_EMBEDDINGS"
SOURCE = "reviewed_policies"
RESERVED_METADATA = {"chunk_id", "chunk_number", "total_chunks", "chunking_strategy", "document_context"}


def manifest_hash():
    return hashlib.sha256((POLICY_ROOT / "manifest.json").read_bytes()).hexdigest()


def parse_policy_document(raw):
    catalog = PolicyCatalog(POLICY_ROOT)
    entries = catalog.validate()
    path = Path(raw.metadata["path"]).resolve(strict=True)
    matches = [entry for entry in entries if (POLICY_ROOT / entry["reviewed_file"]).resolve(strict=True) == path]
    if len(matches) != 1:
        raise ValueError("Policy input is not in the validated manifest")
    entry = matches[0]
    content = raw.content.encode("utf-8") if isinstance(raw.content, str) else raw.content
    if hashlib.sha256(content).hexdigest() != entry["reviewed_sha256"]:
        raise ValueError("Policy input differs from its reviewed snapshot")
    reviewed = json.loads(content.decode("utf-8-sig"))
    structures = []
    base = {**entry, "corpus_id": catalog.corpus_id, "corpus_sha256": manifest_hash(),
            "document_id": entry["policy_id"] + "@" + entry["version"],
            "embedding_model": "qwen3-embedding:0.6b", "embedding_dimensions": 1024}
    if set(base) & RESERVED_METADATA:
        raise ValueError("Policy metadata conflicts with native chunk fields")
    for section in reviewed["sections"]:
        approved = catalog.get_section(entry["policy_id"], entry["version"], section["section_id"])
        for currency in entry["currencies"]:
            metadata = {**base, "scope_currency": currency, "section_id": section["section_id"],
                        "section_heading": section["heading"], "source_reference": approved["source_reference"]}
            structures.append(DocumentStructure(
                structure_type="text", content=section["text"], metadata=metadata,
            ))
    return ParsedDocument(id=raw.id, structures=structures, metadata=base)


def chunk_key(chunk):
    metadata = chunk.metadata
    return (metadata["policy_id"], metadata["version"], metadata["section_id"],
            metadata["scope_currency"], hashlib.sha256(chunk.text.encode("utf-8")).hexdigest())


def preview_chunks():
    """Use the real SDK parser models/chunker without pipeline or DB construction."""
    catalog = PolicyCatalog(POLICY_ROOT)
    entries = catalog.validate()
    import yaml
    config = yaml.safe_load((ROOT / "config/policy_ingestion.yaml").read_text(encoding="utf-8"))
    text_config = config["chunking"]["strategies"]["text"]
    chunker = ChunkerFactory.create_chunker("text", "recursive", text_config)
    result = {}
    for entry in entries:
        path = (POLICY_ROOT / entry["reviewed_file"]).resolve(strict=True)
        raw = RawDocument(id=entry["policy_id"] + "@" + entry["version"], content=path.read_bytes(),
                          metadata={"path": str(path)}, format="json")
        parsed = parse_policy_document(raw)
        for structure in parsed.structures:
            for chunk in chunker.chunk_sync(structure, parsed.id):
                if not isinstance(chunk.text, str) or not chunk.text.strip():
                    raise ValueError("Native chunker returned empty policy text")
                key = chunk_key(chunk)
                if key in result:
                    raise ValueError("Duplicate policy chunk fingerprint")
                result[key] = chunk
    if not result:
        raise ValueError("Policy corpus produced no chunks")
    return result


class ReviewedPolicyParser(ParserProcessor):
    def _parse_document(self, raw_doc, config, logging_config=None):
        try:
            return str(raw_doc.id), str(raw_doc.metadata["path"]), parse_policy_document(raw_doc), None
        except Exception as error:
            return str(raw_doc.id), str(raw_doc.metadata["path"]), None, error


class LocalPolicyIndexer(OracleVectorIndexer):
    def __init__(self, config, db_config):
        BaseIndexer.__init__(self)
        if db_config.embeddings_table_name != TABLE:
            raise ValueError("Unexpected policy destination table")
        self.config, self.db_config, self.db_table_name = config, db_config, TABLE
        self.embeddings = PolicyEmbeddings()
        self.lexical_config = None
        self.stats = {"total_chunks": 0, "indexed_chunks": 0, "failed_chunks": 0}

    async def _ensure_table_exists(self):
        # The vendor default creates/alters tables. Our explicit setup owns DDL.
        frame = await OracleDBConnectionManager.dql(self.config.vector_store,
            "SELECT column_name FROM user_tab_columns WHERE table_name = :table_name", {"table_name": TABLE})
        required = {"ID", "TEXT", "PRESERVED_ORIGINAL_TEXT", "EMBEDDING", "METADATA", "CREATED_AT"}
        if not required.issubset(set(frame["COLUMN_NAME"])):
            raise ValueError("Policy table must be explicitly created and validated before ingestion")

    async def _index_detailed(self, chunks):
        if any(not isinstance(chunk.text, str) or not chunk.text.strip() for chunk in chunks):
            raise ValueError("Refusing empty policy chunks")
        return await super()._index_detailed(chunks)

    async def _embed_documents_with_auth_retry(self, texts):
        vectors = await self.embeddings.aembed_documents(texts)
        if len(vectors) != len(texts):
            raise ValueError("Embedding count mismatch")
        return vectors

    def _reload_embeddings_client(self):
        self.embeddings = PolicyEmbeddings()

    async def cleanup(self):
        pass


class PolicyIngestionPipeline(IATIngestionPipeline):
    def with_parser(self):
        self._parser = ReviewedPolicyParser(self.config_manager.parser_config, self.config_manager.validator_config,
            self._source_config, self.config_manager.logging_config)
        return self

    def with_indexer(self):
        config = self.config_manager.indexing_config
        self._indexer = LocalPolicyIndexer(config, self.config_manager.config.databases[config.vector_store])
        return self


def assemble_pipeline(pipeline):
    return pipeline.with_loader(source_name=SOURCE).with_parser().with_chunker().with_indexer()
