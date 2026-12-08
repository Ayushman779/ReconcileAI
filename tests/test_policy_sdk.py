"""Native policy SDK checks that never construct a pipeline or contact services."""

from copy import deepcopy
from importlib import metadata
import json
import math
import unittest
from unittest.mock import patch

from reconcile_ai.policy.embeddings import DIMENSION, validate_vector


def _has_policy_sdks():
    try:
        return all(metadata.version(name) == version for name, version in {
            "iat-rag-ingestion-sdk": "3.0.6",
            "iat-rag-retrieval-sdk": "1.1.22",
            "iat-common-sdk": "1.7.4",
        }.items())
    except metadata.PackageNotFoundError:
        return False


class EmbeddingValidationTests(unittest.TestCase):
    def test_accepts_finite_nonzero_vectors_with_the_required_dimension(self):
        vector = [0.0] * DIMENSION
        vector[0] = -0.25
        self.assertIs(vector, validate_vector(vector))

    def test_rejects_invalid_dimensions_and_numeric_values(self):
        invalid = [None, (), [], [1.0] * (DIMENSION - 1), [0.0] * DIMENSION]
        for value in (True, "1", None, math.nan, math.inf, -math.inf):
            invalid.append([value] + [1.0] * (DIMENSION - 1))
        for vector in invalid:
            with self.subTest(kind=type(vector).__name__), self.assertRaises(ValueError):
                validate_vector(vector)


@unittest.skipUnless(_has_policy_sdks(), "The pinned policy SDKs are unavailable")
class NativePolicySDKTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from reconcile_ai.policy.ingestion import preview_chunks
        from reconcile_ai.policy.retrieval import build_policy_query
        from reconcile_ai.policy.store import PolicyStoreError, validate_stored_chunk
        cls.preview = staticmethod(preview_chunks)
        cls.build_query = staticmethod(build_policy_query)
        cls.validate_stored = staticmethod(validate_stored_chunk)
        cls.StoreError = PolicyStoreError

    def test_native_preview_preserves_scope_and_provenance_without_connections(self):
        blocked = AssertionError("Offline preview attempted a service connection")
        with patch("oracledb.connect", side_effect=blocked), \
                patch("oracledb.connect_async", side_effect=blocked), \
                patch("oracledb.create_pool", side_effect=blocked), \
                patch("oracledb.create_pool_async", side_effect=blocked), \
                patch("socket.create_connection", side_effect=blocked), \
                patch("socket.socket.connect", side_effect=blocked), \
                patch("reconcile_ai.policy.ingestion.IATIngestionPipeline.__init__", side_effect=blocked):
            chunks = self.preview()
        self.assertEqual(15, len(chunks))
        self.assertEqual(5, len({key[:2] for key in chunks}))
        fields = {"corpus_id", "corpus_sha256", "policy_id", "version", "source_sha256",
                  "reviewed_sha256", "section_id", "source_reference", "business_entity",
                  "jurisdiction", "scope_currency", "effective_from", "effective_to",
                  "approval_status", "demo_only", "embedding_model", "embedding_dimensions"}
        for chunk in chunks.values():
            with self.subTest(policy=chunk.metadata["policy_id"], section=chunk.metadata["section_id"]):
                self.assertTrue(fields <= set(chunk.metadata))
                self.assertEqual("INR", chunk.metadata["scope_currency"])
                self.assertEqual("APPROVED_FOR_DEMO", chunk.metadata["approval_status"])
                self.assertIs(True, chunk.metadata["demo_only"])
                self.assertEqual(chunk.chunk_id, chunk.metadata["chunk_id"])
                self.assertEqual("recursive", chunk.metadata["chunking_strategy"])
                self.assertTrue(chunk.text.strip())

    def test_chunk_integrity_does_not_depend_on_random_native_ids(self):
        first, second = self.preview(), self.preview()
        self.assertEqual(set(first), set(second))
        for key, chunk in first.items():
            self.assertEqual(key, self.validate_stored(chunk.text, second[key].metadata, first))
        key, chunk = next(iter(first.items()))
        altered = deepcopy(chunk.metadata)
        altered["business_entity"] = "OTHER_ENTITY"
        with self.assertRaises(self.StoreError):
            self.validate_stored(chunk.text, altered, first)
        with self.assertRaises(self.StoreError):
            self.validate_stored(chunk.text + " changed", chunk.metadata, first)
        for invalid in ({**chunk.metadata, "demo_only": 1},
                        {field: value for field, value in chunk.metadata.items() if field != "effective_to"}):
            with self.assertRaises(self.StoreError):
                self.validate_stored(chunk.text, invalid, first)

    def test_native_query_keeps_scope_filters_before_ranking_and_values_bound(self):
        marker = "unsafe' OR 1=1 --"
        vector = [0.125] * DIMENSION
        config = self.build_query(vector, currency=marker, as_of_date="2026-11-30",
                                  corpus_id="demo-corpus", corpus_sha256="a" * 64,
                                  policy_ids=["PAY-001", marker])
        sql = config.query
        self.assertNotIn(marker, sql)
        self.assertEqual(marker, config.params["currency"])
        self.assertEqual(marker, config.params["policy_1"])
        self.assertEqual(vector, json.loads(config.params["query_vector"]))
        where, order, limit = sql.index("WHERE"), sql.index("ORDER BY"), sql.index("FETCH FIRST")
        self.assertLess(where, order)
        self.assertLess(order, limit)
        for field in ("corpus_id", "corpus_sha256", "business_entity", "jurisdiction", "scope_currency",
                      "approval_status", "demo_only", "embedding_model", "effective_from", "effective_to", "policy_id"):
            self.assertIn("$." + field, sql[where:order])
        self.assertIn("'$.effective_to') > :as_of_date", sql[where:order])
        self.assertEqual("CHUNK_ID", config.id_col)
        self.assertEqual("CONTENT", config.content_col)
        self.assertEqual("SCORE", config.score_col)
        self.assertEqual(["METADATA"], config.additional_metadata_cols)

    def test_query_rejects_empty_policy_scope_and_invalid_query_vectors(self):
        kwargs = dict(currency="INR", as_of_date="2026-11-30", corpus_id="demo-corpus",
                      corpus_sha256="a" * 64, policy_ids=[])
        with self.assertRaises(ValueError):
            self.build_query([1.0] * DIMENSION, **kwargs)
        kwargs["policy_ids"] = ["PAY-001"]
        with self.assertRaises(ValueError):
            self.build_query([0.0] * DIMENSION, **kwargs)


if __name__ == "__main__":
    unittest.main()
