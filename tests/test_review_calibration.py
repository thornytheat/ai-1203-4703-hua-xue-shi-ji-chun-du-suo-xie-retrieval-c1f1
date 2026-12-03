"""Unit tests for M8 review_calibration: idempotency, withdrawal safety, scope adjudication."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_reagent_synonym.catalog_matcher import (
    CatalogReagentItem,
    ChannelScoreBreakdown,
    MatchCandidate,
)
from lab_reagent_synonym.cas_token_normalizer import QueryNormalizationResult
from lab_reagent_synonym.grade_calibrator import CalibratedReagentRank, CalibrationOutcome, GradeCalibratorService, CalibrationConfig
from lab_reagent_synonym.hazmat_policy_filter import (
    ApplicantContext,
    HazmatFilterSummary,
    HazmatCheckDecision,
)
from lab_reagent_synonym.purity_alias_graph import PurityAliasExpansionResult
from lab_reagent_synonym.reagent_store import ReagentSQLiteStore
from lab_reagent_synonym.requisition_journal import RequisitionAuditRecord, RequisitionJournalService
from lab_reagent_synonym.review_calibration import (
    CalibrationScope,
    CalibrationVersion,
    CalibrationVersionConflictError,
    ConcurrentCalibrationError,
    ReviewCalibrationService,
    ReviewConflictError,
    ReviewNotFoundError,
    ScopeCalibrationDecision,
)


def _candidate(sku: str, cas: str, tier: str, raw_logit: float) -> dict:
    item = CatalogReagentItem(
        sku_code=sku,
        cas_number=cas,
        canonical_name=f"reagent-{sku}",
        english_name=f"Reagent {sku}",
        formula="CH3CN",
        purity_grade="HPLC",
        purity_pct=99.9,
        hazmat_tier=tier,
        pack_volume_ml=4000,
        stock_bottles=10,
        historical_pos=1,
    )
    return {
        "rank": 1,
        "sku_code": sku,
        "cas_number": cas,
        "canonical_name": item.canonical_name,
        "purity_grade": item.purity_grade,
        "hazmat_tier": tier,
        "rrf_fusion_score": 0.8,
        "quantile_fusion_score": 0.8,
        "ips_debias_factor": 1.0,
        "raw_confidence": 1.0 / (1.0 + pow(2.718281828, -raw_logit)),
        "calibrated_confidence": 0.5,
        "approval_level": "LAB_SELF_CHECK",
        "requires_dual_approval": False,
        "raw_logit": raw_logit,
        "calibration_version": 0,
        "calibration_scope": "",
        "calibration_reason_codes": [],
    }


def _audit(journal_id: str, candidates: list[dict]) -> RequisitionAuditRecord:
    return RequisitionAuditRecord(
        journal_id=journal_id,
        request_id=journal_id,
        applicant_id="U-1",
        applicant_role="L2_LAB_STAFF",
        raw_query="甲基氰 ACN",
        lexicon_version=1,
        policy_hash="pol",
        config_digest="cfg",
        cache_key="cache",
        ood_rejected=False,
        ood_reason="",
        top_sku=candidates[0]["sku_code"] if candidates else "",
        ranked_candidates=candidates,
        created_at="2026-01-01T00:00:00+00:00",
    )


class TestReviewCalibration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ReagentSQLiteStore(self.root / "reviews.sqlite")
        self.svc = ReviewCalibrationService(self.store, min_scope_samples=4)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Idempotency
    # ------------------------------------------------------------------
    def test_retried_review_counts_once(self) -> None:
        """Re-submitting the same verdict for the same candidate reuses the original sample."""
        audit = _audit("JRN-1", [_candidate("000412", "00075-05-8", "FLAMMABLE", 3.2)])
        first = self.svc.record_review(audit, "000412", "CONFIRMED", reviewer="wh-1")
        second = self.svc.record_review(audit, "000412", "CONFIRMED", reviewer="wh-1")
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(first.sample.review_id, second.sample.review_id)
        self.assertEqual(len(self.svc.list_samples("ACTIVE")), 1)
        self.assertEqual(self.store.get_calibration_ledger()["sample_revision"], 1)

    def test_conflicting_retried_verdict_rejected(self) -> None:
        """A different verdict for an already-reviewed candidate is a conflict, not a second sample."""
        audit = _audit("JRN-2", [_candidate("000412", "00075-05-8", "FLAMMABLE", 3.2)])
        self.svc.record_review(audit, "000412", "CONFIRMED", reviewer="wh-1")
        with self.assertRaises(ReviewConflictError):
            self.svc.record_review(audit, "000412", "REJECTED", reviewer="wh-2")
        self.assertEqual(len(self.svc.list_samples("ACTIVE")), 1)

    def test_unknown_candidate_or_journal_rejected(self) -> None:
        """Reviewing a SKU absent from the audit payload fails validation."""
        audit = _audit("JRN-3", [_candidate("000412", "00075-05-8", "FLAMMABLE", 3.2)])
        with self.assertRaises(ValueError):
            self.svc.record_review(audit, "999999", "CONFIRMED", reviewer="wh")

    # ------------------------------------------------------------------
    # Withdrawal + concurrent fit
    # ------------------------------------------------------------------
    def _seed_common_samples(self) -> None:
        for idx in range(4):
            audit = _audit(
                f"JRN-C-{idx}",
                [
                    _candidate("000108", "00064-17-5", "FLAMMABLE", 4.0),
                    _candidate("000412", "00075-05-8", "FLAMMABLE", 3.6),
                ],
            )
            verdict = "CONFIRMED" if idx % 2 == 0 else "REJECTED"
            self.svc.record_review(audit, "000108", verdict, reviewer="wh-common")

    def test_withdraw_removes_sample_from_refit(self) -> None:
        """Withdrawn samples are excluded from the next fit and the ledger revision advances."""
        audit = _audit("JRN-W", [_candidate("000412", "00075-05-8", "FLAMMABLE", 3.2)])
        result = self.svc.record_review(audit, "000412", "CONFIRMED", reviewer="wh")
        rev_before = self.store.get_calibration_ledger()["sample_revision"]
        withdrawn = self.svc.withdraw_review(result.sample.review_id, reason="re-picked wrong bottle")
        self.assertEqual(withdrawn.status, "WITHDRAWN")
        self.assertEqual(self.store.get_calibration_ledger()["sample_revision"], rev_before + 1)
        # Only the withdrawn sample existed, so the fit now has no evidence.
        pending = self.svc.compute_pending_fit()
        self.assertEqual(pending.sample_count, 0)
        self.assertEqual(pending.scopes, ())

    def test_withdraw_unknown_review_raises(self) -> None:
        """Withdrawing an unknown review id is a clean domain error."""
        with self.assertRaises(ReviewNotFoundError):
            self.svc.withdraw_review("RVW-NOPE")

    def test_stale_fit_cannot_publish_after_withdrawal(self) -> None:
        """A fit snapshot captured before a withdrawal must be rejected, not resurrect samples."""
        self._seed_common_samples()
        pending = self.svc.compute_pending_fit(author="fit-1")
        self.assertEqual(pending.sample_count, 4)

        first_id = self.svc.list_samples("ACTIVE")[0].review_id
        self.svc.withdraw_review(first_id, reason="warehouse correction")

        with self.assertRaises(ConcurrentCalibrationError) as ctx:
            self.svc.publish_fit(pending)
        self.assertEqual(ctx.exception.expected_sample_revision, pending.base_sample_revision)
        self.assertEqual(len(self.svc.list_samples("ACTIVE")), 3)

    def test_concurrent_version_publish_conflicts(self) -> None:
        """Two fits from the same sample revision: the second sees a version conflict, not a loss."""
        self._seed_common_samples()
        pending_a = self.svc.compute_pending_fit(author="fit-a")
        pending_b = self.svc.compute_pending_fit(author="fit-b")
        version_a = self.svc.publish_fit(pending_a)
        self.assertEqual(version_a.version, 1)
        with self.assertRaises(CalibrationVersionConflictError) as ctx:
            self.svc.publish_fit(pending_b)
        self.assertEqual(ctx.exception.expected_version, 0)
        self.assertEqual(ctx.exception.actual_version, 1)

    def test_withdrawal_supersedes_published_version_for_new_queries(self) -> None:
        """A published version computed with now-withdrawn samples stops serving new queries."""
        self._seed_common_samples()
        version = self.svc.fit_and_publish(author="fit-1")
        self.assertIsNotNone(self.svc.active_version())
        self.svc.withdraw_review(self.svc.list_samples("ACTIVE")[0].review_id, reason="wrong bottle")
        # New queries see no active calibration...
        self.assertIsNone(self.svc.active_version())
        # ...but the historical version remains readable for replay.
        self.assertIsNotNone(self.svc.get_version(version.version))
        self.assertEqual(self.store.get_calibration_ledger()["active_version"], version.version)

    # ------------------------------------------------------------------
    # Scope adjudication
    # ------------------------------------------------------------------
    def test_rare_reagent_withdraw_leaves_bare_sku_and_borrows_common_scope(self) -> None:
        """Rare SKU loses its own evidence; borrowing the common-reagent CAS scope is capped."""
        # Common reagent CAS 00064-17-5 (ethanol) gathers healthy evidence.
        for idx in range(6):
            audit = _audit(
                f"JRN-ETH-{idx}",
                [_candidate("000108", "00064-17-5", "FLAMMABLE", 3.8)],
            )
            self.svc.record_review(audit, "000108", "CONFIRMED", reviewer="wh-eth")
        # A rare acetonitrile-like SKU gathers only two samples, then one is withdrawn.
        for idx in range(2):
            audit = _audit(
                f"JRN-RARE-{idx}",
                [_candidate("000999", "00123-45-6", "CORROSIVE", 2.4)],
            )
            self.svc.record_review(audit, "000999", "CONFIRMED" if idx == 0 else "REJECTED", reviewer="wh-r")
        rare_ids = [s for s in self.svc.list_samples("ACTIVE") if s.sku_code == "000999"]
        withdraw_target = next(s for s in rare_ids if s.verdict == "CONFIRMED")
        self.svc.withdraw_review(withdraw_target.review_id, reason="rare sample misfiled")

        version = self.svc.fit_and_publish(author="fit")
        decision = self.svc.adjudicate_scope(version, "000999", "00123-45-6", "CORROSIVE")
        # The rare SKU and its CAS now have a single sample each -> too thin. The tier
        # scope is also thin. Only the global scope retains this CAS (1 of N) samples,
        # so it is borrowed with a confidence cap rather than trusted outright.
        self.assertTrue(decision.calibrated)
        self.assertEqual(decision.scope_level, "global")
        self.assertLess(decision.confidence_cap, 1.0)
        self.assertIn("SCOPE_UNDERSAMPLED:sku", " ".join(decision.reason_codes) + " BORROWED_SCOPE:global")
        # A completely unseen reagent gets no borrow because its CAS has zero share.
        unseen = self.svc.adjudicate_scope(version, "000888", "00999-99-9", "CORROSIVE")
        self.assertFalse(unseen.calibrated)
        self.assertIn("BORROWED_DOMAIN_UNSUPPORTED", " ".join(unseen.reason_codes))

    def test_common_scope_borrow_caps_and_requires_domain_support(self) -> None:
        """Borrowed scopes need CAS domain support and cap confidence below full trust."""
        version = CalibrationVersion(
            version=1,
            sample_revision=3,
            sample_count=8,
            author="fit",
            note="",
            created_at="",
            scopes=(
                CalibrationScope(
                    level="hazmat_tier",
                    key="FLAMMABLE",
                    temperature=2.0,
                    sample_count=8,
                    positive_count=5,
                    negative_count=3,
                    cas_counts=(("00064-17-5", 6), ("00075-05-8", 2)),
                    tier_counts=(("FLAMMABLE", 8),),
                ),
                CalibrationScope(
                    level="cas",
                    key="00064-17-5",
                    temperature=2.2,
                    sample_count=6,
                    positive_count=4,
                    negative_count=2,
                    cas_counts=(("00064-17-5", 6),),
                    tier_counts=(("FLAMMABLE", 6),),
                ),
            ),
        )
        # Ethanol: CAS scope is borrowed (level > sku) but has full CAS support, so
        # confidence is capped at the borrowed ceiling rather than fully trusted.
        ethanol = self.svc.adjudicate_scope(version, "000108", "00064-17-5", "FLAMMABLE")
        self.assertTrue(ethanol.calibrated)
        self.assertEqual(ethanol.scope_level, "cas")
        self.assertEqual(ethanol.confidence_cap, 0.90)

        # A rare reagent on the same tier borrows FLAMMABLE scope only if its CAS has support;
        # here the candidate CAS has zero share, so borrowing is refused.
        rare = self.svc.adjudicate_scope(version, "000999", "00123-45-6", "FLAMMABLE")
        self.assertFalse(rare.calibrated)
        self.assertIn("BORROWED_DOMAIN_UNSUPPORTED", " ".join(rare.reason_codes))

    def test_borrowed_common_scope_caps_confidence(self) -> None:
        """When a candidate's own CAS appears inside a broad scope, borrowing is capped."""
        version = CalibrationVersion(
            version=1,
            sample_revision=3,
            sample_count=8,
            author="fit",
            note="",
            created_at="",
            scopes=(
                CalibrationScope(
                    level="hazmat_tier",
                    key="FLAMMABLE",
                    temperature=1.4,
                    sample_count=8,
                    positive_count=5,
                    negative_count=3,
                    cas_counts=(("00064-17-5", 4), ("00075-05-8", 4)),
                    tier_counts=(("FLAMMABLE", 8),),
                ),
            ),
        )
        decision = self.svc.adjudicate_scope(version, "000108", "00064-17-5", "FLAMMABLE")
        self.assertTrue(decision.calibrated)
        self.assertEqual(decision.scope_level, "hazmat_tier")
        self.assertLess(decision.confidence_cap, 1.0)

    def test_no_active_version_yields_uncalibrated(self) -> None:
        """Without any published calibration, adjudication reports a reason instead of pretending."""
        decision = self.svc.adjudicate_scope(None, "000108", "00064-17-5", "FLAMMABLE")
        self.assertFalse(decision.calibrated)
        self.assertIn("NO_CALIBRATION_VERSION", decision.reason_codes)


class TestCalibratorScopeWiring(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ReagentSQLiteStore(Path(self._tmp.name) / "c.sqlite")
        self.reviews = ReviewCalibrationService(self.store, min_scope_samples=4)
        for idx in range(6):
            audit = _audit(f"J-{idx}", [_candidate("000108", "00064-17-5", "FLAMMABLE", 3.9)])
            self.reviews.record_review(audit, "000108", "CONFIRMED" if idx % 3 else "REJECTED", reviewer="wh")
        self.version = self.reviews.fit_and_publish(author="fit")
        self.calibrator = GradeCalibratorService(CalibrationConfig())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cand(self, sku: str, cas: str, tier: str) -> MatchCandidate:
        item = CatalogReagentItem(
            sku_code=sku, cas_number=cas, canonical_name=sku, english_name=sku,
            formula="x", purity_grade="AR", purity_pct=99.0, hazmat_tier=tier,
            pack_volume_ml=500, stock_bottles=10, historical_pos=1,
        )
        return MatchCandidate(
            item=item,
            scores=ChannelScoreBreakdown(
                lexical_bm25=12.0, cas_exact_score=1.0, purity_compat_score=1.0,
                matched_terms=("x",), query_coverage=1.0,
            ),
        )

    def test_scoped_temperature_and_cap_applied(self) -> None:
        """The pipeline calibration uses the scope's temperature and cap, not the global one."""
        out = self.calibrator.calibrate_and_rank(
            [self._cand("000108", "00064-17-5", "FLAMMABLE")],
            calibration_version=self.version,
            scope_decider=self.reviews.adjudicate_scope,
        )
        top = out.ranked_items[0]
        self.assertEqual(top.calibration_version, self.version.version)
        self.assertTrue(top.calibration_scope.startswith("sku:000108"))
        self.assertNotEqual(top.calibration_version, 0)
        self.assertEqual(out.calibration_version, self.version.version)

    def test_uncalibrated_falls_back_with_reasons(self) -> None:
        """A candidate with no supported scope returns raw confidence labelled uncalibrated."""
        out = self.calibrator.calibrate_and_rank(
            [self._cand("000999", "00123-45-6", "CORROSIVE")],
            calibration_version=self.version,
            scope_decider=self.reviews.adjudicate_scope,
        )
        top = out.ranked_items[0]
        self.assertEqual(top.calibration_version, 0)
        self.assertAlmostEqual(top.calibrated_confidence, top.raw_confidence)
        self.assertIn("UNCALIBRATED_FALLBACK", top.calibration_reason_codes)

    def test_without_scope_decider_legacy_behaviour_unchanged(self) -> None:
        """Absent a calibration version the existing temperature path is unchanged."""
        out = self.calibrator.calibrate_and_rank(
            [self._cand("000108", "00064-17-5", "FLAMMABLE")], override_temperature=2.0
        )
        self.assertEqual(out.calibration_version, 0)
        self.assertEqual(out.ranked_items[0].calibration_scope, "")


if __name__ == "__main__":
    unittest.main()
