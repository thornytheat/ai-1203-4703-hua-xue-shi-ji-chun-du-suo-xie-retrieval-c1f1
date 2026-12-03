"""Multi-channel reagent matcher guaranteeing batch=1 and batch=N invariance (TRAP-53)."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    BatchMatchResponse,
    CatalogReagentItem,
    ChannelScoreBreakdown,
    MatchCandidate,
    SingleQueryMatchInput,
)

DEFAULT_PURITY_HIERARCHY = {
    "LC-MS": 6,
    "HPLC": 5,
    "GR": 4,
    "ACS": 4,
    "AR": 3,
    "CP": 2,
    "LR": 1,
    "TECH": 0,
}


def _extract_doc_tokens(item: CatalogReagentItem) -> list[str]:
    bag: list[str] = []
    for raw in (
        item.canonical_name,
        item.english_name,
        item.formula,
        item.purity_grade,
        item.cas_number,
        item.sku_code,
        *item.aliases,
    ):
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        bag.append(cleaned)
        for piece in cleaned.replace("/", " ").replace("(", " ").replace(")", " ").split():
            if piece and piece != cleaned:
                bag.append(piece)
    return bag


class CatalogMatcherService:
    """Stateless-per-query BM25 + CAS exact + purity compatibility catalog retriever."""

    def __init__(
        self,
        catalog_items: Iterable[CatalogReagentItem],
        purity_hierarchy: dict[str, int] | None = None,
        bm25_k1: float = 1.4,
        bm25_b: float = 0.65,
    ) -> None:
        self._items: tuple[CatalogReagentItem, ...] = tuple(
            sorted(catalog_items, key=lambda rec: rec.sku_code)
        )
        self._purity_hierarchy = dict(purity_hierarchy or DEFAULT_PURITY_HIERARCHY)
        self._k1 = float(bm25_k1)
        self._b = float(bm25_b)

        self._doc_term_freqs: list[dict[str, int]] = []
        self._doc_lengths: list[int] = []
        self._doc_freq: dict[str, int] = {}
        self._build_corpus_stats()

    def _build_corpus_stats(self) -> None:
        total_len = 0
        for item in self._items:
            tokens = _extract_doc_tokens(item)
            tf: dict[str, int] = {}
            for tok in tokens:
                tf[tok] = tf.get(tok, 0) + 1
            self._doc_term_freqs.append(tf)
            self._doc_lengths.append(max(1, len(tokens)))
            total_len += len(tokens)
            for unique_tok in tf:
                self._doc_freq[unique_tok] = self._doc_freq.get(unique_tok, 0) + 1
        self._avg_doc_len = (total_len / len(self._items)) if self._items else 1.0

    def _idf(self, term: str) -> float:
        doc_count = len(self._items)
        df = self._doc_freq.get(term, 0)
        return math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))

    def _score_lexical_bm25(
        self,
        doc_idx: int,
        term_weights: dict[str, float],
    ) -> tuple[float, tuple[str, ...], float]:
        tf_map = self._doc_term_freqs[doc_idx]
        doc_len = self._doc_lengths[doc_idx]
        norm_factor = self._k1 * (1.0 - self._b + self._b * (doc_len / self._avg_doc_len))

        score = 0.0
        matched: list[str] = []
        matched_weight_sum = 0.0
        total_query_weight = sum(max(0.0, float(w)) for w in term_weights.values())

        for raw_term, q_weight in sorted(term_weights.items()):
            key = raw_term.strip().lower()
            if not key or q_weight <= 0.0:
                continue
            tf = tf_map.get(key, 0)
            if tf == 0:
                partial_hits = [
                    doc_tok for doc_tok in tf_map
                    if len(key) >= 2 and (key in doc_tok or doc_tok in key) and len(doc_tok) >= 2
                ]
                if partial_hits:
                    tf = 1
                    q_eff = float(q_weight) * 0.72
                else:
                    continue
            else:
                q_eff = float(q_weight)

            idf = self._idf(key)
            bm25_component = idf * ((tf * (self._k1 + 1.0)) / (tf + norm_factor))
            score += q_eff * bm25_component * 4.5
            matched.append(raw_term)
            matched_weight_sum += float(q_weight)

        coverage = (matched_weight_sum / total_query_weight) if total_query_weight > 0.0 else 0.0
        return score, tuple(matched), min(1.0, coverage)

    def _score_cas_and_sku(
        self,
        item: CatalogReagentItem,
        cas_targets: tuple[str, ...],
        sku_targets: tuple[str, ...],
    ) -> float:
        cas_score = 0.0
        if item.cas_number in cas_targets:
            cas_score = max(cas_score, 1.0)
        if item.sku_code in sku_targets:
            cas_score = max(cas_score, 1.0)
        return cas_score

    def _score_purity_compatibility(
        self,
        item_grade: str,
        required_grade: str,
        detected_grades: tuple[str, ...],
    ) -> float:
        target_grade = (required_grade or (detected_grades[0] if detected_grades else "")).strip().upper()
        if not target_grade:
            return 0.55
        req_rank = self._purity_hierarchy.get(target_grade)
        item_rank = self._purity_hierarchy.get(item_grade.upper())
        if req_rank is None or item_rank is None:
            return 0.45
        if item_rank == req_rank:
            return 1.0
        if item_rank > req_rank:
            diff = item_rank - req_rank
            return max(0.60, 0.92 - 0.08 * diff)
        deficit = req_rank - item_rank
        return max(0.05, 0.35 - 0.12 * deficit)

    def match_single(self, query: SingleQueryMatchInput) -> tuple[MatchCandidate, ...]:
        """Score catalog strictly from frozen corpus stats and this single query (batch-invariant)."""
        if not query.term_weights and not query.cas_targets and not query.sku_targets:
            return ()

        candidates: list[MatchCandidate] = []
        for idx, item in enumerate(self._items):
            lexical_score, matched_terms, coverage = self._score_lexical_bm25(idx, query.term_weights)
            cas_exact = self._score_cas_and_sku(item, query.cas_targets, query.sku_targets)
            if lexical_score <= 0.0 and cas_exact <= 0.0:
                continue
            purity_score = self._score_purity_compatibility(
                item.purity_grade,
                query.required_grade,
                query.detected_grades,
            )
            effective_coverage = 1.0 if cas_exact >= 1.0 else coverage
            breakdown = ChannelScoreBreakdown(
                lexical_bm25=lexical_score,
                cas_exact_score=cas_exact,
                purity_compat_score=purity_score,
                matched_terms=matched_terms,
                query_coverage=effective_coverage,
            )
            candidates.append(MatchCandidate(item=item, scores=breakdown))

        candidates.sort(
            key=lambda cand: (
                -cand.scores.cas_exact_score,
                -cand.scores.lexical_bm25,
                -cand.scores.purity_compat_score,
                cand.item.sku_code,
            )
        )
        limit = max(1, int(query.top_k))
        return tuple(candidates[:limit])

    def match_batch(self, queries: Iterable[SingleQueryMatchInput]) -> BatchMatchResponse:
        """Process a mixed-length batch with zero cross-query leakage (TRAP-53)."""
        query_list = list(queries)
        output: dict[str, tuple[MatchCandidate, ...]] = {}
        for single in query_list:
            output[single.query_id] = self.match_single(single)
        return BatchMatchResponse(results_by_query_id=output, batch_size=len(query_list))
