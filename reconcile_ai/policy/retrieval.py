"""Scoped native IAT retrieval of synthetic demo financial policy evidence."""

import asyncio
from collections import defaultdict
import hashlib
import json
import math

from reconcile_ai.policy.catalog import PolicyCatalog
from reconcile_ai.policy.embeddings import MODEL, PolicyEmbeddings, validate_vector
from reconcile_ai.policy.search_questions import generate_search_questions, receipt_search_question
from reconcile_ai.policy.store import decode_metadata, policy_database, validate_stored_chunk, validate_table


BUSINESS_ENTITY = "DEMO_ENTITY"
JURISDICTION = "DEMO_ONLY"
MAX_PASSAGES = 8
RECOVERY_TOPIC = "SCOPED_RECEIPT_FALLBACK"


def build_policy_query(vector, *, currency, as_of_date, corpus_id, corpus_sha256, policy_ids):
    from iat_rag_retrieval.models import RetrievalQueryConfig
    validate_vector(vector)
    if not policy_ids:
        raise ValueError("A scoped policy query requires eligible policy IDs")
    placeholders = ", ".join(":policy_" + str(index) for index in range(len(policy_ids)))
    sql = """
        SELECT id AS CHUNK_ID, text AS CONTENT,
            1 - VECTOR_DISTANCE(embedding, TO_VECTOR(:query_vector,1024,FLOAT32), COSINE) AS SCORE,
            metadata AS METADATA
        FROM RA_POLICY_EMBEDDINGS
        WHERE JSON_VALUE(metadata,'$.corpus_id') = :corpus_id
          AND JSON_VALUE(metadata,'$.corpus_sha256') = :corpus_sha256
          AND JSON_VALUE(metadata,'$.business_entity') = :business_entity
          AND JSON_VALUE(metadata,'$.jurisdiction') = :jurisdiction
          AND JSON_VALUE(metadata,'$.scope_currency') = :currency
          AND JSON_VALUE(metadata,'$.approval_status') = 'APPROVED_FOR_DEMO'
          AND JSON_VALUE(metadata,'$.demo_only') = 'true'
          AND JSON_VALUE(metadata,'$.embedding_model') = :embedding_model
          AND JSON_VALUE(metadata,'$.effective_from') <= :as_of_date
          AND (JSON_VALUE(metadata,'$.effective_to') IS NULL
               OR JSON_VALUE(metadata,'$.effective_to') > :as_of_date)
          AND JSON_VALUE(metadata,'$.policy_id') IN (""" + placeholders + """)
        ORDER BY SCORE DESC, CHUNK_ID
        FETCH FIRST 1 ROWS ONLY
    """
    params = {"query_vector": json.dumps(vector), "currency": currency, "as_of_date": as_of_date,
              "corpus_id": corpus_id, "corpus_sha256": corpus_sha256, "business_entity": BUSINESS_ENTITY,
              "jurisdiction": JURISDICTION, "embedding_model": MODEL}
    params.update({"policy_" + str(index): identifier for index, identifier in enumerate(policy_ids)})
    return RetrievalQueryConfig(query=sql, params=params, id_col="CHUNK_ID", content_col="CONTENT",
        score_col="SCORE", additional_metadata_cols=["METADATA"], retrieval_source="reconcileai_demo_policy_oracle",
        retrieval_method="semantic")


async def retrieve_for_receipt(receipt):
    from iat_rag_retrieval.retriever import IATRAGRetriever
    from reconcile_ai.policy.ingestion import POLICY_ROOT, manifest_hash, preview_chunks
    catalog = PolicyCatalog(POLICY_ROOT)
    catalog.validate()
    expected = preview_chunks()
    corpus_sha = manifest_hash()
    eligible_by_currency = {
        currency: catalog.eligible(receipt["as_of_date"], BUSINESS_ENTITY, JURISDICTION, currency)
        for currency in sorted(receipt["currency_totals"])
    }
    eligible_topics = defaultdict(list)
    for currency, eligible in eligible_by_currency.items():
        for entry in eligible:
            for topic in entry["topics"]:
                eligible_topics[currency, topic].append(entry)
    questions = await asyncio.to_thread(generate_search_questions, receipt, eligible_topics, limit=MAX_PASSAGES)
    covered_currencies = {currency for currency, _ in questions}
    missing, fallback = [], {}
    for currency, eligible in eligible_by_currency.items():
        if currency in covered_currencies:
            continue
        if not eligible:
            missing.append({"currency": currency, "topic": "NO_ELIGIBLE_POLICY"})
            continue
        scope = (currency, RECOVERY_TOPIC)
        fallback[scope] = receipt_search_question(receipt, currency)
        eligible_topics[scope] = eligible
    searches = {**fallback, **questions}
    if len(searches) > MAX_PASSAGES:
        first_by_currency = {}
        for scope in searches:
            first_by_currency.setdefault(scope[0], scope)
        ordered = dict.fromkeys((*first_by_currency.values(), *searches))
        searches = {scope: searches[scope] for scope in list(ordered)[:MAX_PASSAGES]}
    passages, seen, used_questions = [], {}, {}
    # The agent supplies text for embedding; filter values come from the receipt and catalog.
    async with policy_database() as database:
        await validate_table(database)
        retriever = IATRAGRetriever(db=database)
        vectors = await PolicyEmbeddings().aembed_queries(list(searches.values()))
        for ((currency, topic), question), vector in zip(searches.items(), vectors, strict=True):
            entries = eligible_topics[currency, topic]
            used_questions[f"{currency}/{topic}"] = question
            query = build_policy_query(vector, currency=currency, as_of_date=receipt["as_of_date"],
                corpus_id=catalog.corpus_id, corpus_sha256=corpus_sha,
                policy_ids=sorted({entry["policy_id"] for entry in entries}))
            results = await retriever.fetch_result_single_retrieval(query)
            if not results:
                missing.append({"currency": currency, "topic": topic})
                continue
            result = results[0]
            metadata = decode_metadata(result.result_metadata["METADATA"])
            key = validate_stored_chunk(result.content, metadata, expected)
            if not math.isfinite(float(result.score)):
                raise ValueError("Policy similarity score is invalid")
            allowed = {(entry["policy_id"], entry["version"]) for entry in entries}
            if ((metadata["policy_id"], metadata["version"]) not in allowed or metadata["scope_currency"] != currency
                    or metadata["corpus_sha256"] != corpus_sha):
                raise ValueError("Retrieved policy is outside the requested scope")
            if key in seen:
                passages[seen[key]]["topics"].append(topic)
                continue
            seen[key] = len(passages)
            passages.append({field: metadata[field] for field in (
                "policy_id", "version", "section_id", "title", "source_reference", "source_sha256",
                "reviewed_sha256", "effective_from", "effective_to", "scope_currency",
            )} | {"text": result.content, "similarity_score": float(result.score), "topic": topic, "topics": [topic]})
    snapshot = {"run_id": receipt["run_id"], "corpus_sha256": corpus_sha, "search_questions": used_questions,
                "selected": [(p["source_reference"], p["scope_currency"], p["text"], p["topics"]) for p in passages], "missing": missing}
    retrieval_id = "policy-" + hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return {"status": "RETRIEVED_DEMO_POLICIES" if passages and not missing else "INSUFFICIENT_EVIDENCE",
            "run_id": receipt["run_id"], "policy_retrieval_id": retrieval_id,
            "as_of_date": receipt["as_of_date"], "demo_only": True,
            "business_entity": BUSINESS_ENTITY, "jurisdiction": JURISDICTION,
            "corpus_id": catalog.corpus_id, "corpus_sha256": corpus_sha,
            "passages": passages, "missing_topics": missing, "search_questions": used_questions,
            "external_actions_executed": []}
