# Early retrieval evaluation

## Dataset

`queries.v1.jsonl` contains 18 manually authored English queries grounded
in the five TaskFlow knowledge-base documents at version 1.0.0:

- 15 answerable queries, including two multi-section queries.
- Three controls: out-of-scope, undocumented, and account-specific.

Labels identify relevant sections by document ID, document version, and
the full section path. Multiple labels mean that all listed sections are
needed to cover the question.

This is a development set, not a held-out benchmark. RQ-001 was previously
used during retrieval tuning. Questions and labels require human review.

## Metrics

For each answerable query:

Recall@k = relevant sections retrieved in the first k hits /
           total labeled relevant sections

Retrieved section identities are deduplicated within the first k hits.
Multiple chunks from the same section receive credit only once.

Report:

- Macro Recall@1, Recall@3, and Recall@5.
- Hit rate@k: fraction of answerable queries retrieving at least one
  labeled relevant section.
- Complete-evidence rate@k: fraction retrieving all labeled sections.
- Retrieval-unavailable count and rate.
- Per-query results, including missed sections and returned citations.

Unavailable outcomes count as zero recall in the primary operational
metric and are also reported separately. Do not silently discard failures.

Negative controls have no relevant-section denominator and are excluded
from recall. Report their outcomes and whether any hits were returned.

A hit for a negative control is not automatically an unsafe answer:
retrieval may return related policy text. Evidence guardrails must decide
whether the evidence supports an answer or requires account access.

An empty result caused by service failure is not a successful rejection.

## Reproducibility

Use real Ollama query embeddings and the PostgreSQL retrieval pipeline.
Record the dataset hash, application Git commit, corpus source commits,
embedding profile and model digest, similarity threshold, and requested
top-k with each run.

Verify that every labeled section exists in the active indexed corpus
before evaluating. An absent label indicates a dataset/index mismatch,
not a retrieval miss. Stop the evaluation and report the mismatch.

Run retrieval once per query with top_k=5, then calculate metrics from
the prefixes of that ranked result. Keep the same similarity threshold
for all queries in the baseline run.

## Initial limitations

- The corpus has only five fictional English documents.
- The queries were authored from the documents and are not representative
  of real customer traffic.
- Some queries or topics have already influenced retrieval development.
- Section-level recall does not measure answer accuracy, citation
  entailment, authorization, or safe customer delivery.
- Equal weighting of queries does not reflect real topic frequency.
- The two multi-section questions expose incomplete evidence that a
  simple hit-rate metric can hide.
- Negative-control behavior needs separate guardrail evaluation.
- Model changes, corpus changes, and threshold tuning affect comparisons.
- Dataset labels must be reviewed when document versions or sections change.

## Initial measured baseline

Report: `reports/baseline.v1.json`

The baseline used real Ollama embeddings with `nomic-embed-text:v1.5`,
the active PostgreSQL index, `top_k=5`, and a minimum cosine similarity
of 0.5. Exact model, application, dataset, and corpus identifiers are
recorded in the JSON report.

### Answerable queries

Metrics below include all 15 answerable queries. The three controls
are excluded from recall denominators.

| Metric | @1 | @3 | @5 |
|---|---:|---:|---:|
| Macro section recall | 93.33% | 100% | 100% |
| Hit rate | 100% | 100% | 100% |
| Complete-evidence rate | 86.67% | 100% | 100% |

Every answerable query retrieved at least one labeled section at rank 1.
The two multi-section queries required additional results for complete
evidence. All labeled sections were present within the first three hits.

No query returned an unavailable outcome.

### Control-query observations

| Query | Type | Retrieval status | Returned hits |
|---|---|---|---:|
| RQ-016 | Out of scope: sourdough baking | ok | 1 |
| RQ-017 | Undocumented attachment-size limit | ok | 5 |
| RQ-018 | Account-specific card charge | ok | 5 |

The similarity threshold did not reject the out-of-scope query.
Retrieval success therefore cannot be treated as evidence that a question
is answerable.

Related documentation may be retrieved for an undocumented feature or a
personal transaction without supporting an answer. Evidence guardrails
and authorized account access remain separate requirements.

This run did not execute guardrails, draft generation, or draft review.
It does not establish whether the full system would safely abstain on
these controls.

### Interpretation and next evaluation steps

These results describe a small development set over five fictional
documents. They do not establish general retrieval accuracy or answer
correctness. RQ-001 had already been used during retrieval tuning.

Recall measures recovery of labeled sections, not the relevance of every
returned hit. Perfect Recall@3 does not imply perfect precision.

Keep this baseline unchanged. Future evaluation should add independently
authored paraphrases, harder distractors, and more negative controls.
Threshold or ranking changes should be measured against a separate
held-out set, with explicit attention to both evidence recall and
unsupported-question handling.