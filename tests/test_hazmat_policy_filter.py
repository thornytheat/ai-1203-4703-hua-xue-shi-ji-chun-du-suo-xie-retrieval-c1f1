"""Unit tests for M5 hazmat_policy_filter."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from lab_reagent_synonym.catalog_matcher import (
    CatalogReagentItem,
    ChannelScoreBreakdown,
    MatchCandidate,
)
from lab_reagent_synonym.hazmat_policy_filter import (
    ApplicantContext,
    HazmatPolicyFilterService,
)


def _candidate(sku: str, tier: str, stock: int = 5) -> MatchCandidate:
    item = CatalogReagentItem(
        sku_code=sku,
        cas_number="00064-17-5",
        canonical_name=f"reagent-{sku}",
        english_name=f"Reagent {sku}",
        formula="X",
        purity_grade="AR",
        purity_pct=99.5,
        hazmat_tier=tier,
        pack_volume_ml=500,
        stock_bottles=stock,
    )
    scores = ChannelScoreBreakdown(5.0, 1.0, 1.0, ("reagent",), 1.0)
    return MatchCandidate(item=item, scores=scores)


class TestHazmatPolicyFilter(unittest.TestCase):
    def setUp(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "configs" / "lexicon_policy.json"
        self.policy_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.svc = HazmatPolicyFilterService(self.policy_cfg)

    def test_student_blocked_from_precursor_and_highly_toxic(self) -> None:
        """L1_STUDENT can request FLAMMABLE within cap but is blocked for PRECURSOR_CAT3 and HIGHLY_TOXIC."""
        applicant = ApplicantContext("STU-1", "L1_STUDENT", requested_volume_ml=500)
        allowed, summary = self.svc.filter_candidates(
            [
                _candidate("000108", "FLAMMABLE"),
                _candidate("000215", "PRECURSOR_CAT3"),
                _candidate("000902", "HIGHLY_TOXIC"),
            ],
            applicant,
        )
        self.assertEqual([c.item.sku_code for c in allowed], ["000108"])
        self.assertEqual(len(summary.blocked_decisions), 2)
        self.assertTrue(
            any("INSUFFICIENT_CLEARANCE" in code for code in summary.blocked_decisions[0].block_reason_codes)
        )

    def test_volume_cap_blocks_excessive_precursor_request(self) -> None:
        """Even with L3_PI role, requesting 1500mL of EXPLOSIVE_PRECURSOR exceeds 500mL cap."""
        applicant = ApplicantContext("PI-7", "L3_PI", requested_volume_ml=1500)
        decision = self.svc.evaluate_single(_candidate("000520", "EXPLOSIVE_PRECURSOR"), applicant)
        self.assertFalse(decision.allowed)
        self.assertTrue(any("EXCEEDS_VOLUME_CAP" in c for c in decision.block_reason_codes))

    def test_expired_safety_training_blocks_controlled_reagents(self) -> None:
        """Invalid safety training blocks non-NONE reagents while still allowing NONE tier."""
        applicant = ApplicantContext("STAFF-2", "L3_PI", requested_volume_ml=200, safety_training_valid=False)
        d_flam = self.svc.evaluate_single(_candidate("000108", "FLAMMABLE"), applicant)
        d_none = self.svc.evaluate_single(_candidate("000999", "NONE"), applicant)
        self.assertFalse(d_flam.allowed)
        self.assertIn("EXPIRED_SAFETY_TRAINING", d_flam.block_reason_codes)
        self.assertTrue(d_none.allowed)

    def test_unknown_hazmat_tier_fails_closed(self) -> None:
        """Unrecognized hazmat tier is rejected with UNKNOWN_HAZMAT_TIER and manual safety audit."""
        applicant = ApplicantContext("OFF-1", "L4_SAFETY_OFFICER", requested_volume_ml=50)
        decision = self.svc.evaluate_single(_candidate("000888", "RADIOACTIVE_ALPHA"), applicant)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.block_reason_codes, ("UNKNOWN_HAZMAT_TIER",))

    def test_out_of_stock_item_is_blocked(self) -> None:
        """Zero stock inventory blocks requisition with OUT_OF_STOCK reason."""
        applicant = ApplicantContext("STAFF-1", "L2_LAB_STAFF", requested_volume_ml=500)
        decision = self.svc.evaluate_single(_candidate("000108", "FLAMMABLE", stock=0), applicant)
        self.assertFalse(decision.allowed)
        self.assertIn("OUT_OF_STOCK", decision.block_reason_codes)

    def test_policy_hash_changes_when_tier_threshold_changes(self) -> None:
        """Modifying hazmat policy configuration produces a distinct deterministic policy_hash."""
        mutated = json.loads(json.dumps(self.policy_cfg))
        mutated["hazmat_tiers"]["PRECURSOR_CAT3"]["max_volume_ml"] = 250
        other_svc = HazmatPolicyFilterService(mutated)
        self.assertNotEqual(self.svc.policy_hash, other_svc.policy_hash)


if __name__ == "__main__":
    unittest.main()
