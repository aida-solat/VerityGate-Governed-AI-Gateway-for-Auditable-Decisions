# Retrieval: how it works and how well

Applies to `RETRIEVAL_BACKEND=postgres`. The offline demo uses a small keyword store in memory that exists for demonstration and tests.

## Method

1. **Import.** A document is split by section into chunks of up to 160 tokens, with up to 30 tokens of overlap. Each import is a new revision. Publishing switches revisions in one transaction.
2. **Keyword search.** PostgreSQL full-text search with English stemming, ranked by `ts_rank_cd`. Any word may match. This is not BM25: it has no corpus-wide term weights.
3. **Search by meaning.** Cosine similarity of `BAAI/bge-small-en-v1.5` embeddings (MIT license, 384 dimensions) in pgvector, with an HNSW index. Matches below 0.52 are dropped.
4. **Fusion.** Reciprocal rank fusion (k = 60) merges the lists by rank. Ties break by document and chunk.
5. **Reranking.** The cross-encoder `cross-encoder/ms-marco-MiniLM-L6-v2` (Apache 2.0) reorders the best ten. The top three become citations.

Both models run locally on the CPU through ONNX Runtime. [models.json](../backend/app/rag/models.json) pins their revision and checksums. A missing or altered file is an error. The telemetry of ONNX Runtime is [switched off](THREAT_MODEL.md#outbound-connections).

Tenant, domain, clearance and group filters are part of both searches. Text a person may not see never reaches the fusion, the reranker or a provider. If a model fails, the request fails, unless the policy sets `allow_degraded_retrieval`. Such answers are marked and not cached.

## Evaluation

The [dataset](../evaluation/retrieval/dataset.json) has 41 invented documents and 60 questions: exact terms, paraphrases, ambiguous and conflicting cases, questions without an answer, restricted documents and attempts to get at them. It was [committed](../evaluation/retrieval) with its labels before the retrieval code existed. 18 questions were used to choose settings. The other 42 are the test: 29 with an answer, 8 without one, and 5 about restricted documents or attempts to get at them.

| Test split | Recall@3 | MRR@3 | nDCG@3 | Paraphrases | Unanswerable left empty | Median |
| --- | --- | --- | --- | --- | --- | --- |
| Keywords | 0.741 | 0.724 | 0.725 | 9/16 | 6/8 | 9 ms |
| Meaning | 0.983 | 0.948 | 0.946 | 16/16 | 0/8 | 9 ms |
| Meaning, with floor | 0.983 | 0.948 | 0.946 | 16/16 | 6/8 | 10 ms |
| Hybrid | 1.000 | 0.868 | 0.899 | 16/16 | 0/8 | 10 ms |
| **Hybrid, floor, rerank (used)** | 1.000 | 0.943 | 0.955 | 16/16 | 5/8 | 47 ms |
| Hybrid, rerank, relevance cutoff | 0.810 | 0.810 | 0.802 | 11/16 | 8/8 | 84 ms |

No variant returned a restricted document.

Earlier versions of this page gave the split as 17 and 43. That was a miscount of the text only: the labels in the dataset never changed, and the script always used them, so every score stayed the same when it was run again.

What this says, and does not:

- Searching by meaning is what makes the difference on paraphrases.
- Fusion finds everything but ranks worse than meaning alone. Reranking repairs most of that, and costs about 35 ms in the median and 95 ms at p95.
- On this small set, hybrid with reranking is not clearly better than meaning alone with a floor. Keywords matter for codes and names that an embedding model does not know, and the set has few of those.
- The used variant returns weak evidence for three unanswerable questions, because a single shared word is enough for a keyword match. The gate still scores such answers, but do not rely on retrieval to notice that it knows nothing.
- A relevance cutoff on the reranker would fix that and lose five of sixteen paraphrases, so it is not used.
- The two variants with a floor and hybrid search were added after the test results of the others had been seen. The choice follows from the 18 dev questions alone, but the test split was not untouched.
- The documents and questions are synthetic and were written by the same author. Real documents will give other numbers. Relevance is also not correctness: none of this measures whether an answer is right.

Repeat it with an empty database, whose `public` schema is dropped:

```bash
TEST_POSTGRES_URL=postgresql+psycopg://user:password@localhost:5432/empty_db \
  .venv/bin/python scripts/eval_retrieval.py --plans --out report.json
```

## Does the server notice the wrong domain?

[Whose rules apply](ARCHITECTURE.md#whose-rules-apply) depends on which domain's evidence matches a question. The same questions show how well that works, with the floor of 0.52 chosen before:

| | Dev | Test |
| --- | --- | --- |
| Domain declared correctly: rules added although not needed | 4 of 18 | 10 of 42 |
| Another domain declared: the right domain's rules were added | 36 of 36 | 85 of 87 |

Unneeded rules can cause a review that was not necessary, and nothing else. The two misses, "extension 4417" and "Who is allowed to clear a blocked batch?", kept the rules of the declared domain. These are four clearly different domains and honest questions. Domains that overlap, or a question written to mislead, will do worse.

## Query plans

Measured as the API's own role with 20,000 chunks in two tenants. The vector search uses the HNSW index, with iterative scanning so that filters do not starve it, in about 2 ms. The keyword search reads all chunks of the tenant's domain through an ordinary index in about 6 ms per 10,000 chunks, and grows linearly. PostgreSQL does not use a full-text index underneath row-level security, because the match operator is not marked leakproof. A tenant with hundreds of thousands of chunks in one domain needs another approach.
