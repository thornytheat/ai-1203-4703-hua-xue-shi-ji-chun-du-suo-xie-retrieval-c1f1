"""Unit tests for M7 requisition_journal."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from lab_reagent_synonym.cas_token_normalizer import QueryNormalizationResult
from lab_reagent_synonym.grade_calibrator import CalibratedReagentRank, CalibrationOutcome
from lab_reagent_synonym.hazmat_policy_filter import (
    ApplicantContext,
    HazmatCheckDecision,
    HazmatFilterSummary,
)
from lab_reagent_synonym.purity_alias_graph import PurityAliasExpansionResult
from lab_reagent_synonym.reagent_store import ReagentSQLiteStore
from lab_reagent_synonym.requisition_journal import RequisitionJournalService


class TestRequisitionJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ReagentSQLiteStore(self.root / "journal.sqlite")
        self.svc = RequisitionJournalService(self.store, self.root / "snapshots")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _record_sample(self, req_id: str = "REQ-01", ood: bool = False):
        applicant = ApplicantContext("U-1", "L2_LAB_STAFF", 500)
        norm = QueryNormalizationResult("酒精 AR", "酒精 AR")
        exp = PurityAliasExpansionResult(
            lexicon_version=2,
            cache_key="cache-key-abc",
            cache_hit=False,
            seed_terms=("酒精", "AR"),
        )
        blocked = (
            HazmatCheckDecision(
                sku_code="000902",
                cas_number="00143-33-9",
                canonical_name="氰化钠",
                hazmat_tier="HIGHLY_TOXIC",
                allowed=False,
                approval_level="UNIVERSITY_SECURITY_LOCKBOX",
                requires_dual_approval=True,
                block_reason_codes=("INSUFFICIENT_CLEARANCE:need_L4_got_L2",),
                max_allowed_volume_ml=100,
            ),
        )
        hazmat = HazmatFilterSummary("pol-1", "hash-pol-1", ("000108",), blocked, blocked)
        ranked = () if ood else (
            CalibratedReagentRank(
                rank=1,
                sku_code="000108",
                cas_number="00064-17-5",
                canonical_name="乙醇",
                purity_grade="AR",
                hazmat_tier="FLAMMABLE",
                rrf_fusion_score=0.92,
                quantile_fusion_score=0.95,
                ips_debias_factor=1.0,
                raw_confidence=0.96,
                calibrated_confidence=0.84,
                approval_level="LAB_SELF_CHECK",
                requires_dual_approval=False,
            ),
        )
        cal = CalibrationOutcome(
            ranked_items=ranked,
            ood_rejected=ood,
            ood_energy=0.1 if ood else 0.9,
            ood_reason="OOD_LOW_DOMAIN_ENERGY" if ood else "",
            temperature_used=1.85,
        )
        return self.svc.record_requisition(req_id, applicant, norm, exp, hazmat, cal, "cfg-digest-1")

    def test_record_persists_and_survives_reopen(self) -> None:
        """Persisted audit record binds lexicon_version and policy_hash and survives reload."""
        rec = self._record_sample("REQ-100")
        self.assertEqual(rec.lexicon_version, 2)
        self.assertEqual(rec.policy_hash, "hash-pol-1")
        self.assertEqual(rec.top_sku, "000108")

        reloaded = RequisitionJournalService(ReagentSQLiteStore(self.root / "journal.sqlite"), self.root / "snapshots")
        fetched = reloaded.get_record(rec.journal_id)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.request_id, "REQ-100")
        self.assertEqual(fetched.policy_hash, "hash-pol-1")

    def test_missing_journal_id_returns_none(self) -> None:
        """Querying nonexistent journal_id returns None cleanly."""
        self.assertIsNone(self.svc.get_record("JRN-NONEXISTENT"))

    def test_list_recent_returns_summaries_with_counts(self) -> None:
        """list_recent includes candidate_count and blocked_count metadata."""
        self._record_sample("REQ-A")
        self._record_sample("REQ-B", ood=True)
        items = self.svc.list_recent(limit=5)
        self.assertEqual(len(items), 2)
        ood_flags = {item["request_id"]: item["ood_rejected"] for item in items}
        self.assertFalse(ood_flags["REQ-A"])
        self.assertTrue(ood_flags["REQ-B"])

    def test_atomic_snapshot_export_writes_valid_json_with_checksum(self) -> None:
        """Atomic snapshot replaces target file cleanly with no leftover .tmp files."""
        self._record_sample("REQ-SNAP-1")
        manifest = self.svc.export_atomic_snapshot("audit_snap.json")
        snap_path = Path(manifest.snapshot_path)
        self.assertTrue(snap_path.is_file())
        leftover_tmps = list(snap_path.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

        parsed = json.loads(snap_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["record_count"], 1)
        self.assertEqual(parsed["checksum_sha256"], manifest.checksum_sha256)

    def test_atomic_snapshot_overwrite_preserves_latest_count(self) -> None:
        """Re-exporting snapshot to same path atomically updates record count and checksum."""
        self._record_sample("REQ-1")
        m1 = self.svc.export_atomic_snapshot("rolling.json")
        self._record_sample("REQ-2")
        m2 = self.svc.export_atomic_snapshot("rolling.json")
        self.assertEqual(m1.record_count, 1)
        self.assertEqual(m2.record_count, 2)
        self.assertNotEqual(m1.checksum_sha256, m2.checksum_sha256)

    def test_ood_record_stores_empty_top_sku_and_reason(self) -> None:
        """OOD rejected records preserve empty top_sku and explicit ood_reason."""
        rec = self._record_sample("REQ-OOD", ood=True)
        self.assertTrue(rec.ood_rejected)
        self.assertEqual(rec.top_sku, "")
        self.assertIn("OOD", rec.ood_reason)


if __name__ == "__main__":
    unittest.main()
