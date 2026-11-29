"""Combine semantic ranks with rarity-weighted lexical matches."""

import math
import re
from collections import Counter

from app.retrieval.schemas import RetrievalHit

RRF_CONSTANT = 60

STOP_WORDS = frozenset(
    """
    a an the and or of to in on at for from with by
    is are was were be been being
    do does did can could would should
    what which who when where why how
    i me my we our you your it its they their
    this that these those
    """.split()
)

ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+.*)?$")


def has_evidence_body(text: str) -> bool:
    """Exclude chunks containing only blank lines and ATX headings."""
    return any(
        line.strip() and not ATX_HEADING.fullmatch(line.rstrip())
        for line in text.splitlines()
    )


def tokenize(text: str) -> set[str]:
    terms = set()
    for token in re.findall(r"[^\W_]+", text.casefold()):
        if token in STOP_WORDS:
            continue
        # Minimal English plural normalization: plans -> plan.
        if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
            token = token[:-1]
        terms.add(token)
    return terms


def rank_hits(
    query: str,
    hits: list[RetrievalHit],
) -> list[RetrievalHit]:
    """Rank eligible evidence; preserve original text and similarity."""
    semantic = sorted(
        (hit for hit in hits if has_evidence_body(hit.text)),
        key=lambda hit: (-hit.similarity, hit.citation.chunk_id),
    )
    if not semantic:
        return []

    query_terms = tokenize(query)
    terms_by_chunk = {
        hit.citation.chunk_id: tokenize(
            " ".join(
                [
                    hit.citation.title,
                    *hit.citation.section_path,
                    hit.text,
                ]
            )
        )
        for hit in semantic
    }

    document_frequency = Counter(
        term for terms in terms_by_chunk.values() for term in terms
    )
    count = len(semantic)
    lexical_scores = {}

    for chunk_id, terms in terms_by_chunk.items():
        lexical_scores[chunk_id] = sum(
            math.log(count / document_frequency[term])
            for term in sorted(query_terms & terms)
        )

    lexical = sorted(
        (hit for hit in semantic if lexical_scores[hit.citation.chunk_id] > 0),
        key=lambda hit: (
            -lexical_scores[hit.citation.chunk_id],
            hit.citation.chunk_id,
        ),
    )

    scores = {
        hit.citation.chunk_id: 1.0 / (RRF_CONSTANT + rank)
        for rank, hit in enumerate(semantic, start=1)
    }
    for rank, hit in enumerate(lexical, start=1):
        scores[hit.citation.chunk_id] += 1.0 / (RRF_CONSTANT + rank)

    ranked = [
        hit.model_copy(update={"ranking_score": scores[hit.citation.chunk_id]})
        for hit in semantic
    ]
    return sorted(
        ranked,
        key=lambda hit: (
            -scores[hit.citation.chunk_id],
            -hit.similarity,
            hit.citation.chunk_id,
        ),
    )
