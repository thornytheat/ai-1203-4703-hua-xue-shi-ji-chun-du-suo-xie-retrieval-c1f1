"""Unit tests for M4 catalog_matcher (TRAP-53)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from lab_reagent_synonym.catalog_matcher import (
    CatalogMatcherService,
    CatalogReagentItem,
    SingleQueryMatchInput,
)


def _load_seed_catalog() -> list[CatalogReagentItem]:
    seed_path = Path(__file__).resolve().parents[1] / "sample_data" / "reagent_catalog_seed.json"
    raw = json.loads(seed_path.read_text(encoding="utf-8"))
    return [CatalogReagentItem.from_dict(item) for item in raw]


class TestCatalogMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.matcher = CatalogMatcherService(_load_seed_catalog())

    def test_exact_cas_and_sku_match_ranks_top(self) -> None:
        """Exact CAS and SKU matches produce cas_exact_score=1.0 and rank first."""
        q = SingleQueryMatchInput(
            query_id="q-cas",
            term_weights={"乙腈": 1.0, "acn": 0.85},
            cas_targets=("00075-05-8",),
            required_grade="HPLC",
        )
        hits = self.matcher.match_single(q)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0].item.sku_code, "000412")
        self.assertAlmostEqual(hits[0].scores.cas_exact_score, 1.0)
        self.assertAlmostEqual(hits[0].scores.purity_compat_score, 1.0)

    def test_trap53_batch1_equals_mixed_length_batch8_invariance(self) -> None:
        """TRAP-53: Single-query matching produces identical scores and order inside a mixed batch."""
        queries = [
            SingleQueryMatchInput(
                query_id="short_ethanol",
                term_weights={"etoh": 1.0},
                cas_targets=("00064-17-5",),
                required_grade="AR",
            ),
            SingleQueryMatchInput(
                query_id="long_sulfuric_multi_alias",
                term_weights={
                    "浓硫酸": 1.0,
                    "h2so4": 0.92,
                    "优级纯硫酸": 0.80,
                    "硫酸": 0.78,
                    "07664-93-9": 0.95,
                    "额外长查询噪声词一": 0.25,
                    "额外长查询噪声词二": 0.20,
                },
                cas_targets=("07664-93-9",),
                required_grade="GR",
            ),
            SingleQueryMatchInput(
                query_id="acetonitrile_hplc",
                term_weights={"甲基氰": 1.0, "acn": 0.9, "mecn": 0.8},
                required_grade="HPLC",
            ),
            SingleQueryMatchInput(
                query_id="noise_empty_match",
                term_weights={"不存在的办公文具": 1.0},
            ),
        ]

        single_map = {q.query_id: self.matcher.match_single(q) for q in queries}
        batch_resp = self.matcher.match_batch(queries)
        self.assertEqual(batch_resp.batch_size, len(queries))

        for q in queries:
            s_hits = single_map[q.query_id]
            b_hits = batch_resp.results_by_query_id[q.query_id]
            self.assertEqual([h.item.sku_code for h in s_hits], [h.item.sku_code for h in b_hits])
            for s_cand, b_cand in zip(s_hits, b_hits):
                self.assertAlmostEqual(s_cand.scores.lexical_bm25, b_cand.scores.lexical_bm25, places=9)
                self.assertAlmostEqual(s_cand.scores.cas_exact_score, b_cand.scores.cas_exact_score, places=9)
                self.assertAlmostEqual(s_cand.scores.purity_compat_score, b_cand.scores.purity_compat_score, places=9)
                self.assertAlmostEqual(s_cand.scores.query_coverage, b_cand.scores.query_coverage, places=9)

    def test_purity_compatibility_penalizes_under_spec_more_than_over_spec(self) -> None:
        """HPLC reagent substituting AR gets higher purity compatibility than AR substituting HPLC."""
        q_need_ar = SingleQueryMatchInput(
            query_id="need_ar",
            term_weights={"乙醇": 1.0},
            cas_targets=("00064-17-5",),
            required_grade="AR",
        )
        hits_ar = {h.item.purity_grade: h.scores.purity_compat_score for h in self.matcher.match_single(q_need_ar)}
        self.assertAlmostEqual(hits_ar["AR"], 1.0)
        self.assertGreater(hits_ar["HPLC"], 0.65)

        q_need_hplc = SingleQueryMatchInput(
            query_id="need_hplc",
            term_weights={"乙醇": 1.0},
            cas_targets=("00064-17-5",),
            required_grade="HPLC",
        )
        hits_hplc = {h.item.purity_grade: h.scores.purity_compat_score for h in self.matcher.match_single(q_need_hplc)}
        self.assertAlmostEqual(hits_hplc["HPLC"], 1.0)
        self.assertLess(hits_hplc["AR"], 0.30)

    def test_empty_query_returns_empty_tuple(self) -> None:
        """Empty query inputs return empty tuple without division errors."""
        q = SingleQueryMatchInput(query_id="empty", term_weights={})
        self.assertEqual(self.matcher.match_single(q), ())

    def test_top_k_truncation_respected(self) -> None:
        """top_k parameter caps the returned candidate count deterministically."""
        q = SingleQueryMatchInput(
            query_id="cap",
            term_weights={"ar": 1.0, "乙醇": 0.9, "丙酮": 0.9, "甲苯": 0.9},
            top_k=2,
        )
        hits = self.matcher.match_single(q)
        self.assertEqual(len(hits), 2)

    def test_sku_target_preserves_leading_zero_lookup(self) -> None:
        """Direct 6-digit leading-zero SKU lookup hits exact catalog item."""
        q = SingleQueryMatchInput(
            query_id="sku-only",
            term_weights={},
            sku_targets=("000304",),
        )
        hits = self.matcher.match_single(q)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].item.cas_number, "07664-93-9")


if __name__ == "__main__":
    unittest.main()
