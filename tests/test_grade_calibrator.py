"""Unit tests for M6 grade_calibrator (TRAP-50, TRAP-44)."""

from __future__ import annotations

import unittest

from lab_reagent_synonym.catalog_matcher import (
    CatalogReagentItem,
    ChannelScoreBreakdown,
    MatchCandidate,
)
from lab_reagent_synonym.grade_calibrator import (
    CalibrationConfig,
    GradeCalibratorService,
    compute_expected_calibration_error,
    fit_temperature_scalar,
)


def _cand(
    sku: str,
    lexical: float,
    cas_exact: float,
    purity: float,
    coverage: float,
    hist_pos: int = 1,
) -> MatchCandidate:
    item = CatalogReagentItem(
        sku_code=sku,
        cas_number="00064-17-5",
        canonical_name=f"reagent-{sku}",
        english_name=f"Reagent {sku}",
        formula="C2H5OH",
        purity_grade="AR",
        purity_pct=99.7,
        hazmat_tier="FLAMMABLE",
        pack_volume_ml=500,
        stock_bottles=10,
        historical_pos=hist_pos,
    )
    return MatchCandidate(
        item=item,
        scores=ChannelScoreBreakdown(
            lexical_bm25=lexical,
            cas_exact_score=cas_exact,
            purity_compat_score=purity,
            matched_terms=("etoh",),
            query_coverage=coverage,
        ),
    )


class TestGradeCalibrator(unittest.TestCase):
    def setUp(self) -> None:
        self.calibrator = GradeCalibratorService(CalibrationConfig())

    def test_trap50_channel_constant_scaling_invariance(self) -> None:
        """TRAP-50: Multiplying lexical channel by 1000x does not alter RRF/quantile fused ranking."""
        base_candidates = [
            _cand("000108", lexical=14.2, cas_exact=0.0, purity=0.45, coverage=0.80, hist_pos=1),
            _cand("000109", lexical=10.5, cas_exact=1.0, purity=1.00, coverage=0.95, hist_pos=2),
            _cand("000110", lexical=12.8, cas_exact=0.0, purity=0.90, coverage=0.75, hist_pos=3),
        ]
        scaled_candidates = [
            _cand(
                c.item.sku_code,
                lexical=c.scores.lexical_bm25 * 1000.0,
                cas_exact=c.scores.cas_exact_score,
                purity=c.scores.purity_compat_score,
                coverage=c.scores.query_coverage,
                hist_pos=c.item.historical_pos,
            )
            for c in base_candidates
        ]

        out_base = self.calibrator.calibrate_and_rank(base_candidates)
        out_scaled = self.calibrator.calibrate_and_rank(scaled_candidates)
        self.assertFalse(out_base.ood_rejected)
        self.assertEqual(
            [r.sku_code for r in out_base.ranked_items],
            [r.sku_code for r in out_scaled.ranked_items],
        )
        for rb, rs in zip(out_base.ranked_items, out_scaled.ranked_items):
            self.assertAlmostEqual(rb.rrf_fusion_score, rs.rrf_fusion_score, places=9)
            self.assertAlmostEqual(rb.quantile_fusion_score, rs.quantile_fusion_score, places=9)

    def test_trap50_ips_position_debias_lifts_underexposed_high_quality_item(self) -> None:
        """TRAP-50: IPS debiasing compensates for lower historical exposure slot."""
        tied_pair = [
            _cand("000101", lexical=12.0, cas_exact=1.0, purity=1.0, coverage=0.9, hist_pos=1),
            _cand("000102", lexical=12.0, cas_exact=1.0, purity=1.0, coverage=0.9, hist_pos=6),
        ]
        no_ips = self.calibrator.calibrate_and_rank(tied_pair, enable_ips_debias=False)
        with_ips = self.calibrator.calibrate_and_rank(tied_pair, enable_ips_debias=True)
        self.assertEqual(no_ips.ranked_items[0].sku_code, "000101")
        self.assertEqual(with_ips.ranked_items[0].sku_code, "000102")
        self.assertGreater(with_ips.ranked_items[0].ips_debias_factor, 1.0)

    def test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """TRAP-44: Temperature scaling significantly reduces Expected Calibration Error (ECE)."""
        logits = [4.5, 4.2, 3.8, 3.6, 3.1, 2.9, 2.2, 1.8, -1.5, -2.2, -3.5, -4.1]
        labels = [1, 1, 0, 1, 1, 0, 1, 0, 0, 1, 0, 0]

        import math

        raw_probs = [1.0 / (1.0 + math.exp(-x)) for x in logits]
        raw_ece = compute_expected_calibration_error(raw_probs, labels, num_bins=6)

        best_temp = fit_temperature_scalar(logits, labels)
        self.assertGreater(best_temp, 1.1)
        cal_probs = [1.0 / (1.0 + math.exp(-x / best_temp)) for x in logits]
        cal_ece = compute_expected_calibration_error(cal_probs, labels, num_bins=6)
        self.assertLess(cal_ece, raw_ece)

    def test_trap44_ood_low_coverage_candidate_rejected_not_overconfident(self) -> None:
        """TRAP-44: Synthetic OOD noise with low coverage triggers explicit ood_rejected=True."""
        ood_cand = _cand("000108", lexical=0.4, cas_exact=0.0, purity=0.45, coverage=0.08, hist_pos=1)
        outcome = self.calibrator.calibrate_and_rank([ood_cand])
        self.assertTrue(outcome.ood_rejected)
        self.assertEqual(outcome.ranked_items, ())
        self.assertIn("OOD_LOW_DOMAIN_ENERGY", outcome.ood_reason)

    def test_empty_candidate_list_returns_ood_rejected(self) -> None:
        """Empty candidate input returns clean OOD rejection without raising."""
        outcome = self.calibrator.calibrate_and_rank([])
        self.assertTrue(outcome.ood_rejected)
        self.assertEqual(outcome.ood_reason, "NO_IN_DOMAIN_CANDIDATES")

    def test_calibrated_confidence_softer_than_raw_at_higher_temperature(self) -> None:
        """With temperature > 1.0, positive calibrated confidence is strictly moderated vs raw."""
        strong = _cand("000108", lexical=16.0, cas_exact=1.0, purity=1.0, coverage=1.0, hist_pos=1)
        out = self.calibrator.calibrate_and_rank([strong], override_temperature=2.2)
        self.assertFalse(out.ood_rejected)
        top = out.ranked_items[0]
        self.assertGreater(top.raw_confidence, top.calibrated_confidence)
        self.assertGreater(top.calibrated_confidence, 0.5)


if __name__ == "__main__":
    unittest.main()
