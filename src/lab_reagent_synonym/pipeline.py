"""End-to-end reagent search pipeline coordinating M1 through M7."""

from __future__ import annotations

import json
from typing import Any, Iterable

from .cas_token_normalizer import CasTokenNormalizerService
from .catalog_matcher import (
    CatalogMatcherService,
    CatalogReagentItem,
    SingleQueryMatchInput,
)
from .grade_calibrator import CalibrationConfig, GradeCalibratorService
from .hazmat_policy_filter import ApplicantContext, HazmatPolicyFilterService
from .purity_alias_graph import PurityAliasGraphService
from .reagent_lexicon import (
    LexiconEdgeRecord,
    LexiconPublishRequest,
    LexiconRevisionSnapshot,
    ReagentLexiconService,
)
from .reagent_store import ReagentSQLiteStore
from .requisition_journal import RequisitionAuditRecord, RequisitionJournalService
from .review_calibration import CalibrationVersion, ReviewCalibrationService, ReviewRecordResult
from .settings import ReagentRuntimeSettings, load_runtime_settings


class ReagentSearchPipeline:
    """Stateful application facade wiring all seven reagent search subsystems."""

    def __init__(self, settings: ReagentRuntimeSettings | None = None) -> None:
        self.settings = settings or load_runtime_settings()
        self.store = ReagentSQLiteStore(self.settings.db_path)
        self.normalizer = CasTokenNormalizerService()
        self.hazmat_filter = HazmatPolicyFilterService(self.settings.lexicon_policy)
        self.lexicon = ReagentLexiconService(
            store=self.store,
            default_policy_hash=self.hazmat_filter.policy_hash,
        )
        self.alias_graph = PurityAliasGraphService(
            max_hops=int(self.settings.lexicon_policy.get("default_max_alias_hops", 4)),
            hop_decay_base=float(self.settings.calibration_rules.get("hop_decay_base", 0.84)),
        )
        self.calibrator = GradeCalibratorService(
            CalibrationConfig.from_dict(self.settings.calibration_rules)
        )
        review_cfg = self.settings.calibration_rules.get("review_calibration") or {}
        self.reviews = ReviewCalibrationService(
            store=self.store,
            min_scope_samples=int(review_cfg.get("min_scope_samples", 4)),
            min_scope_positives=int(review_cfg.get("min_scope_positives", 1)),
            min_scope_negatives=int(review_cfg.get("min_scope_negatives", 1)),
            domain_support_floor=float(review_cfg.get("domain_support_floor", 0.10)),
            borrowed_confidence_cap=float(review_cfg.get("borrowed_confidence_cap", 0.90)),
        )
        self.journal = RequisitionJournalService(
            store=self.store,
            snapshot_dir=self.settings.data_dir / "snapshots",
        )
        self._bootstrap_seed_data()
        self.matcher = self._build_matcher()

    def _bootstrap_seed_data(self) -> None:
        catalog_seed = self.settings.sample_data_dir / "reagent_catalog_seed.json"
        if not self.store.list_catalog_items() and catalog_seed.is_file():
            records = json.loads(catalog_seed.read_text(encoding="utf-8"))
            self.store.upsert_catalog_items(records)

        lexicon_seed = self.settings.sample_data_dir / "lexicon_v1_baseline.json"
        if self.lexicon.current_version == 0 and lexicon_seed.is_file():
            self.lexicon.seed_from_json_if_empty(
                lexicon_seed,
                policy_hash=self.hazmat_filter.policy_hash,
            )

    def _build_matcher(self) -> CatalogMatcherService:
        items = [CatalogReagentItem.from_dict(row) for row in self.store.list_catalog_items()]
        hierarchy = self.settings.lexicon_policy.get("purity_hierarchy")
        return CatalogMatcherService(items, purity_hierarchy=hierarchy)

    def publish_lexicon_revision(
        self,
        expected_version: int,
        author: str,
        note: str,
        raw_entries: Iterable[dict[str, Any]],
    ) -> LexiconRevisionSnapshot:
        """Validate acyclicity and publish next lexicon revision with optimistic locking."""
        edges = tuple(
            LexiconEdgeRecord(
                source=str(item["source"]),
                target=str(item["target"]),
                relation=str(item.get("relation", "SYNONYM")),
                weight=float(item.get("weight", 0.95)),
            )
            for item in raw_entries
        )
        probe_snapshot = LexiconRevisionSnapshot(
            version=expected_version + 1,
            author=author,
            note=note,
            policy_hash=self.hazmat_filter.policy_hash,
            entries_digest="probe",
            created_at="",
            edges=edges,
        )
        self.alias_graph.ensure_graph_loaded(
            probe_snapshot,
            config_digest=f"probe-{expected_version + 1}",
        )
        published = self.lexicon.publish_revision(
            LexiconPublishRequest(
                expected_version=expected_version,
                author=author,
                note=note,
                entries=edges,
                policy_hash=self.hazmat_filter.policy_hash,
            )
        )
        self.alias_graph.ensure_graph_loaded(
            published,
            config_digest=self.settings.combined_config_digest(),
        )
        return published

    def search_requisition(
        self,
        query_text: str,
        applicant_id: str = "U-ADMIN-001",
        applicant_role: str = "L2_LAB_STAFF",
        requested_volume_ml: int | None = None,
        required_grade: str = "",
        request_id: str = "",
        safety_training_valid: bool = True,
        top_k: int | None = None,
        lexicon_version: int | None = None,
        calibration_version: int | None = None,
    ) -> RequisitionAuditRecord:
        """Execute single reagent search end-to-end and persist full audit lineage."""
        snapshot = self.lexicon.get_revision(version=lexicon_version)
        if snapshot is None:
            raise RuntimeError("Active reagent lexicon is empty; publish or seed a revision first")

        active_calibration = (
            self.reviews.get_version(calibration_version)
            if calibration_version is not None
            else self.reviews.active_version()
        )

        norm = self.normalizer.normalize_query(query_text)
        expansion = self.alias_graph.expand_terms(
            seed_terms=norm.normalized_terms(),
            snapshot=snapshot,
            config_digest=self.settings.combined_config_digest(),
        )

        effective_vol = (
            int(requested_volume_ml)
            if requested_volume_ml is not None
            else (norm.detected_volume_ml or 500)
        )
        effective_grade = (
            required_grade.strip().upper()
            if required_grade
            else (
                norm.detected_grades[0]
                if norm.detected_grades
                else (expansion.expanded_grades[0] if expansion.expanded_grades else "")
            )
        )

        cas_targets = tuple(
            dict.fromkeys(
                [item.cas_string for item in norm.cas_matches] + list(expansion.expanded_cas)
            )
        )
        sku_targets = tuple(item.sku_code for item in norm.sku_matches)

        match_input = SingleQueryMatchInput(
            query_id=request_id or "single",
            term_weights=expansion.weight_map(),
            cas_targets=cas_targets,
            sku_targets=sku_targets,
            required_grade=effective_grade,
            detected_grades=norm.detected_grades or expansion.expanded_grades,
            top_k=int(top_k or self.settings.calibration_rules.get("top_k_default", 8)),
        )
        raw_candidates = self.matcher.match_single(match_input)

        applicant = ApplicantContext(
            applicant_id=applicant_id,
            applicant_role=applicant_role,
            requested_volume_ml=effective_vol,
            safety_training_valid=safety_training_valid,
        )
        allowed_candidates, hazmat_summary = self.hazmat_filter.filter_candidates(
            raw_candidates, applicant
        )
        calibration = self.calibrator.calibrate_and_rank(
            allowed_candidates,
            hazmat_summary=hazmat_summary,
            calibration_version=active_calibration,
            scope_decider=self.reviews.adjudicate_scope,
        )
        return self.journal.record_requisition(
            request_id=request_id,
            applicant=applicant,
            normalization=norm,
            expansion=expansion,
            hazmat_summary=hazmat_summary,
            calibration=calibration,
            config_digest=self.settings.combined_config_digest(),
        )

    def search_batch(self, requests: Iterable[dict[str, Any]]) -> list[RequisitionAuditRecord]:
        """Run batch requisition search with guaranteed per-query batch invariance."""
        results: list[RequisitionAuditRecord] = []
        for idx, item in enumerate(requests, start=1):
            rec = self.search_requisition(
                query_text=str(item.get("query_text", "")),
                applicant_id=str(item.get("applicant_id", f"BATCH-{idx}")),
                applicant_role=str(item.get("applicant_role", "L2_LAB_STAFF")),
                requested_volume_ml=item.get("requested_volume_ml"),
                required_grade=str(item.get("required_grade", "")),
                request_id=str(item.get("request_id", f"BATCH-REQ-{idx}")),
                safety_training_valid=bool(item.get("safety_training_valid", True)),
                top_k=item.get("top_k"),
                lexicon_version=item.get("lexicon_version"),
                calibration_version=item.get("calibration_version"),
            )
            results.append(rec)
        return results

    # ------------------------------------------------------------------
    # Warehouse review -> calibration feedback loop
    # ------------------------------------------------------------------
    def record_warehouse_review(
        self,
        journal_id: str,
        sku_code: str,
        verdict: str,
        reviewer: str,
        note: str = "",
        review_id: str = "",
    ) -> ReviewRecordResult:
        """Attach a warehouse verification verdict to a previously journaled query result."""
        record = self.journal.get_record(journal_id)
        if record is None:
            raise KeyError(f"Unknown journal_id: {journal_id}")
        return self.reviews.record_review(
            audit_record=record,
            sku_code=sku_code,
            verdict=verdict,
            reviewer=reviewer,
            note=note,
            review_id=review_id,
        )

    def withdraw_warehouse_review(self, review_id: str, reason: str = "") -> dict[str, Any]:
        """Withdraw a review sample so it no longer contributes to any calibration fit."""
        sample = self.reviews.withdraw_review(review_id, reason=reason)
        return sample.to_dict()

    def compute_calibration_fit(self, author: str = "", note: str = "") -> dict[str, Any]:
        """Compute an unpublished fit snapshot (remaining ACTIVE samples only)."""
        pending = self.reviews.compute_pending_fit(author=author, note=note)
        return {
            "base_sample_revision": pending.base_sample_revision,
            "base_active_version": pending.base_active_version,
            "sample_count": pending.sample_count,
            "scopes": [scope.to_dict() for scope in pending.scopes],
        }

    def publish_calibration_fit(
        self,
        base_sample_revision: int,
        base_active_version: int,
        author: str = "",
        note: str = "",
    ) -> CalibrationVersion:
        """Refit from the pinned sample revision and publish, or fail on concurrent change."""
        from .review_calibration import ConcurrentCalibrationError, PendingCalibrationFit

        ledger = self.store.get_calibration_ledger()
        if int(ledger["sample_revision"]) != int(base_sample_revision):
            raise ConcurrentCalibrationError(
                expected_sample_revision=int(base_sample_revision),
                actual_sample_revision=int(ledger["sample_revision"]),
            )
        active_samples = self.reviews.list_samples("ACTIVE")
        scopes = self.reviews.fit_scopes_from(active_samples)
        pending = PendingCalibrationFit(
            base_sample_revision=int(base_sample_revision),
            base_active_version=int(base_active_version),
            sample_count=len(active_samples),
            author=author.strip() or "calibration_service",
            note=note,
            scopes=tuple(scopes),
        )
        return self.reviews.publish_fit(pending)

    def replay_journaled_query(self, journal_id: str) -> dict[str, Any]:
        """Reproduce the exact scores and calibration version recorded at query time.

        Replay reads the immutable journal payload rather than recomputing, so later
        lexicon/calibration publications cannot rewrite historical confidence numbers.
        """
        record = self.journal.get_record(journal_id)
        if record is None:
            raise KeyError(f"Unknown journal_id: {journal_id}")
        version_present = (
            self.reviews.get_version(record.calibration_version) is not None
            if record.calibration_version
            else True
        )
        return {
            "journal_id": record.journal_id,
            "request_id": record.request_id,
            "raw_query": record.raw_query,
            "lexicon_version": record.lexicon_version,
            "calibration_version": record.calibration_version,
            "calibration_version_available": version_present,
            "ood_rejected": record.ood_rejected,
            "top_sku": record.top_sku,
            "created_at": record.created_at,
            "ranked_candidates": record.ranked_candidates,
        }

    def status_overview(self) -> dict[str, Any]:
        return {
            "service": "lab_reagent_synonym",
            "journal_mode": self.store.get_journal_mode(),
            "active_lexicon_version": self.lexicon.current_version,
            "catalog_size": len(self.store.list_catalog_items()),
            "policy_id": self.hazmat_filter.policy_id,
            "policy_hash": self.hazmat_filter.policy_hash,
            "config_digest": self.settings.combined_config_digest(),
            "graph_cache": self.alias_graph.get_cache_stats().to_dict(),
        }
