"""Warehouse review sample ledger driving versioned, scope-adjudicated confidence calibration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Iterable

from ..reagent_store import ReagentSQLiteStore, utc_now_iso
from ..requisition_journal.contracts import RequisitionAuditRecord
from .contracts import (
    SAMPLE_STATUS_ACTIVE,
    SCOPE_LEVELS,
    SCOPE_LEVEL_BORROW_DEPTH,
    VALID_REVIEW_VERDICTS,
    CalibrationScope,
    CalibrationVersion,
    CalibrationVersionConflictError,
    ConcurrentCalibrationError,
    PendingCalibrationFit,
    ReviewConflictError,
    ReviewNotFoundError,
    ReviewRecordResult,
    ReviewSampleRecord,
    ScopeCalibrationDecision,
)


def _scope_key(level: str, record: ReviewSampleRecord) -> str:
    if level == "sku":
        return record.sku_code
    if level == "cas":
        return record.cas_number
    if level == "hazmat_tier":
        return record.hazmat_tier
    return "GLOBAL"


def _build_scope(level: str, key: str, records: list[ReviewSampleRecord]) -> CalibrationScope:
    from ..grade_calibrator.service import fit_temperature_scalar

    logits = [rec.raw_logit for rec in records]
    labels = [rec.label for rec in records]
    temperature = fit_temperature_scalar(logits, labels, min_temp=0.5, max_temp=5.0)
    cas_counts: dict[str, int] = {}
    tier_counts: dict[str, int] = {}
    positives = 0
    for rec in records:
        cas_counts[rec.cas_number] = cas_counts.get(rec.cas_number, 0) + 1
        tier_counts[rec.hazmat_tier] = tier_counts.get(rec.hazmat_tier, 0) + 1
        positives += rec.label
    total = len(records)
    return CalibrationScope(
        level=level,
        key=key,
        temperature=temperature,
        sample_count=total,
        positive_count=positives,
        negative_count=total - positives,
        cas_counts=tuple(sorted(cas_counts.items())),
        tier_counts=tuple(sorted(tier_counts.items())),
    )


def compute_calibration_digest(scopes: Iterable[CalibrationScope], sample_revision: int) -> str:
    canonical = json.dumps(
        {
            "sample_revision": sample_revision,
            "scopes": sorted(
                (
                    {
                        "level": s.level,
                        "key": s.key,
                        "temperature": round(s.temperature, 6),
                        "sample_count": s.sample_count,
                        "positive_count": s.positive_count,
                        "negative_count": s.negative_count,
                        "cas_counts": dict(s.cas_counts),
                        "tier_counts": dict(s.tier_counts),
                    }
                    for s in scopes
                ),
                key=lambda item: (item["level"], item["key"]),
            ),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]


class ReviewCalibrationService:
    """Consumes warehouse SKU verification verdicts as calibration ground truth.

    Guarantees:
    * Idempotency: a retried review for the same (journal query, candidate SKU)
      with the same verdict returns the original sample and never counts twice.
    * Withdrawal safety: withdrawing marks the sample WITHDRAWN, bumps the
      ledger revision, and invalidates any in-flight fit computed from the old
      snapshot (stale fits cannot publish / resurrect withdrawn samples).
    * Scope adjudication: a published calibration reports which narrow scope
      may serve each new query based on the *remaining* samples' effective
      support, borrowing a broader scope only when it adds enough independent
      evidence and clamping confidence when it is dominated by common reagents.
    """

    def __init__(
        self,
        store: ReagentSQLiteStore,
        min_scope_samples: int = 4,
        min_scope_positives: int = 1,
        min_scope_negatives: int = 1,
        domain_support_floor: float = 0.10,
        borrowed_confidence_cap: float = 0.90,
    ) -> None:
        self._store = store
        self._min_scope_samples = max(2, int(min_scope_samples))
        self._min_scope_positives = max(1, int(min_scope_positives))
        self._min_scope_negatives = max(1, int(min_scope_negatives))
        self._domain_support_floor = max(0.0, float(domain_support_floor))
        self._borrowed_confidence_cap = min(1.0, max(0.0, float(borrowed_confidence_cap)))

    # ------------------------------------------------------------------
    # Review intake
    # ------------------------------------------------------------------
    def record_review(
        self,
        audit_record: RequisitionAuditRecord,
        sku_code: str,
        verdict: str,
        reviewer: str,
        note: str = "",
        review_id: str = "",
    ) -> ReviewRecordResult:
        """Bind a warehouse verdict to the scored candidate snapshot of a journaled query.

        The raw logit is copied from the stored journal payload so later refits and
        replays use the *original* score the warehouse reviewed, not a recomputed one.
        """
        normalized_verdict = str(verdict).strip().upper()
        if normalized_verdict not in VALID_REVIEW_VERDICTS:
            raise ValueError(
                f"Unsupported review verdict: {verdict!r}; expected one of {sorted(VALID_REVIEW_VERDICTS)}"
            )
        candidate = self._candidate_from_audit(audit_record, sku_code)
        if candidate is None:
            raise ValueError(
                f"Candidate SKU {sku_code!r} is not present in journal {audit_record.journal_id!r}"
            )
        raw_logit = self._raw_logit_of(candidate)
        if raw_logit is None:
            raise ValueError(
                f"Candidate SKU {sku_code!r} in journal {audit_record.journal_id!r} "
                "has no recorded score to calibrate against"
            )

        existing = self._store.get_review_sample_by_candidate(audit_record.journal_id, sku_code)
        if existing is not None:
            if existing["verdict"] != normalized_verdict:
                raise ReviewConflictError(
                    journal_id=audit_record.journal_id,
                    sku_code=sku_code,
                    active_verdict=existing["verdict"],
                    new_verdict=normalized_verdict,
                )
            return ReviewRecordResult(
                sample=ReviewSampleRecord.from_dict(existing),
                duplicate=True,
            )

        created_at = utc_now_iso()
        ledger_before = self._store.get_calibration_ledger()
        provisional = ReviewSampleRecord(
            review_id=review_id or "",
            journal_id=audit_record.journal_id,
            sku_code=sku_code,
            cas_number=str(candidate["cas_number"]),
            hazmat_tier=str(candidate["hazmat_tier"]),
            purity_grade=str(candidate["purity_grade"]),
            raw_logit=float(raw_logit),
            verdict=normalized_verdict,
            reviewer=reviewer.strip() or "warehouse",
            note=note,
            status=SAMPLE_STATUS_ACTIVE,
            sample_revision=int(ledger_before["sample_revision"]) + 1,
            created_at=created_at,
        )
        if not provisional.review_id:
            digest_seed = (
                f"{audit_record.journal_id}|{sku_code}|{normalized_verdict}|"
                f"{provisional.reviewer}|{created_at}"
            )
            provisional = ReviewSampleRecord(
                **{
                    **provisional.__dict__,
                    "review_id": "RVW-" + hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:16].upper(),
                }
            )

        try:
            new_revision = self._store.insert_review_sample(provisional.to_dict())
        except sqlite3.IntegrityError as exc:
            # A racing retry may have won the INSERT; collapse to its sample.
            raced = self._store.get_review_sample_by_candidate(audit_record.journal_id, sku_code)
            if raced is None:
                raise exc
            if raced["verdict"] != normalized_verdict:
                raise ReviewConflictError(
                    journal_id=audit_record.journal_id,
                    sku_code=sku_code,
                    active_verdict=raced["verdict"],
                    new_verdict=normalized_verdict,
                ) from exc
            return ReviewRecordResult(sample=ReviewSampleRecord.from_dict(raced), duplicate=True)

        stored = ReviewSampleRecord.from_dict(
            {**provisional.to_dict(), "sample_revision": new_revision}
        )
        # Persisted payload carried the provisional revision; re-sync the JSON column.
        if new_revision != provisional.sample_revision:
            self._resync_sample_revision(stored)
        return ReviewRecordResult(sample=stored, duplicate=False)

    def _resync_sample_revision(self, record: ReviewSampleRecord) -> None:
        """Align the stored payload's sample_revision with the ledger counter it consumed."""
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE review_samples SET sample_revision = ?, payload_json = ?"
                " WHERE review_id = ?;",
                (
                    record.sample_revision,
                    json.dumps(record.to_dict(), ensure_ascii=False),
                    record.review_id,
                ),
            )

    def withdraw_review(self, review_id: str, reason: str = "") -> ReviewSampleRecord:
        """Withdraw a previously filed review; the sample leaves all future fits."""
        existing = self._store.get_review_sample(review_id)
        if existing is None:
            raise ReviewNotFoundError(review_id)
        withdrawn_at = utc_now_iso()
        new_revision = self._store.withdraw_review_sample(
            review_id,
            withdrawn_at=withdrawn_at,
            reason=reason,
        )
        if new_revision is None:
            # A concurrent withdrawal already won; report the current row.
            refreshed = self._store.get_review_sample(review_id)
            assert refreshed is not None
            return ReviewSampleRecord.from_dict(refreshed)
        refreshed = self._store.get_review_sample(review_id)
        assert refreshed is not None
        if int(refreshed.get("sample_revision", 0)) != new_revision:
            self._resync_sample_revision(ReviewSampleRecord.from_dict(
                {**refreshed, "sample_revision": new_revision}
            ))
            refreshed = self._store.get_review_sample(review_id)
            assert refreshed is not None
        return ReviewSampleRecord.from_dict(refreshed)

    def list_samples(self, status: str | None = None) -> list[ReviewSampleRecord]:
        return [ReviewSampleRecord.from_dict(raw) for raw in self._store.list_review_samples(status)]

    # ------------------------------------------------------------------
    # Fit / publish
    # ------------------------------------------------------------------
    def compute_pending_fit(self, author: str = "", note: str = "") -> PendingCalibrationFit:
        """Fit temperatures across scopes from the current ACTIVE samples only."""
        active = self.list_samples(SAMPLE_STATUS_ACTIVE)
        ledger = self._store.get_calibration_ledger()
        scopes = self._fit_scopes(active)
        return PendingCalibrationFit(
            base_sample_revision=int(ledger["sample_revision"]),
            base_active_version=int(ledger["active_version"]),
            sample_count=len(active),
            author=author.strip() or "calibration_service",
            note=note,
            scopes=tuple(scopes),
        )

    def publish_fit(self, pending: PendingCalibrationFit) -> CalibrationVersion:
        """Publish a pending fit, refusing if reviews/withdrawals or fits raced ahead.

        The pending fit is pinned to the sample revision it was computed from. The
        ledger revision must still equal that pinned revision at publish time, so a
        withdrawal (or new review) that landed after the snapshot makes the fit stale
        and it must be recomputed. Separately, the active calibration version must
        still be the one the fit was based on, so two racing fits do not both publish.
        """
        ledger = self._store.get_calibration_ledger()
        if int(ledger["sample_revision"]) != pending.base_sample_revision:
            raise ConcurrentCalibrationError(
                expected_sample_revision=pending.base_sample_revision,
                actual_sample_revision=int(ledger["sample_revision"]),
            )
        if int(ledger["active_version"]) != pending.base_active_version:
            raise CalibrationVersionConflictError(
                expected_version=pending.base_active_version,
                actual_version=int(ledger["active_version"]),
            )

        digest = compute_calibration_digest(pending.scopes, pending.base_sample_revision)
        created_at = utc_now_iso()
        payload = {
            "base_sample_revision": pending.base_sample_revision,
            "expected_active_version": pending.base_active_version,
            "version": {
                "version": pending.base_active_version + 1,
                "sample_revision": pending.base_sample_revision,
                "sample_count": pending.sample_count,
                "author": pending.author,
                "note": pending.note,
                "created_at": created_at,
                "digest": digest,
                "scopes": [scope.to_dict() for scope in pending.scopes],
            },
        }
        outcome = self._store.insert_calibration_version(payload)
        if outcome.get("stale"):
            raise ConcurrentCalibrationError(
                expected_sample_revision=pending.base_sample_revision,
                actual_sample_revision=int(outcome["sample_revision"]),
            )
        if outcome.get("version_conflict"):
            raise CalibrationVersionConflictError(
                expected_version=pending.base_active_version,
                actual_version=int(outcome["active_version"]),
            )
        return CalibrationVersion.from_dict(outcome["version"])

    def fit_and_publish(self, author: str = "", note: str = "") -> CalibrationVersion:
        """Convenience: snapshot then publish, raising on any concurrent ledger change."""
        pending = self.compute_pending_fit(author=author, note=note)
        return self.publish_fit(pending)

    def active_version(self) -> CalibrationVersion | None:
        payload = self._store.fetch_calibration_version(None)
        return CalibrationVersion.from_dict(payload) if payload else None

    def get_version(self, version: int) -> CalibrationVersion | None:
        payload = self._store.fetch_calibration_version(version)
        return CalibrationVersion.from_dict(payload) if payload else None

    # ------------------------------------------------------------------
    # Scope adjudication for new queries
    # ------------------------------------------------------------------
    def adjudicate_scope(
        self,
        version: CalibrationVersion | None,
        sku_code: str,
        cas_number: str,
        hazmat_tier: str,
    ) -> ScopeCalibrationDecision:
        """Choose the narrowest scope with enough remaining support to calibrate a candidate.

        Raises no exceptions: an uncalibratable candidate yields ``calibrated=False``
        with explicit reason codes so the search pipeline can fall back to raw scores
        and flag the candidate as uncalibrated rather than silently over-confident.
        """
        if version is None:
            return ScopeCalibrationDecision(
                calibrated=False,
                version=0,
                reason_codes=("NO_CALIBRATION_VERSION",),
            )
        if not version.scopes:
            return ScopeCalibrationDecision(
                calibrated=False,
                version=version.version,
                reason_codes=("NO_CALIBRATION_SCOPES",),
            )

        reasons: list[str] = []
        for level in SCOPE_LEVELS:
            key = {
                "sku": sku_code,
                "cas": cas_number,
                "hazmat_tier": hazmat_tier,
                "global": "GLOBAL",
            }[level]
            scope = version.scope_entry(level, key)
            if scope is None:
                reasons.append(f"NO_SCOPE:{level}")
                continue
            if scope.sample_count < self._min_scope_samples:
                reasons.append(f"SCOPE_UNDERSAMPLED:{level}:{scope.sample_count}<{self._min_scope_samples}")
                continue
            if scope.positive_count < self._min_scope_positives:
                reasons.append(f"SCOPE_NO_POSITIVES:{level}")
                continue
            if scope.negative_count < self._min_scope_negatives:
                reasons.append(f"SCOPE_NO_NEGATIVES:{level}")
                continue

            depth = SCOPE_LEVEL_BORROW_DEPTH[level]
            if depth > 0:
                # Borrowed evidence must actually cover the candidate's CAS; otherwise
                # a common-reagent scope would overstate confidence for a rare reagent.
                share = scope.domain_share(cas_number)
                if share < self._domain_support_floor:
                    reasons.append(
                        f"BORROWED_DOMAIN_UNSUPPORTED:{level}:{share:.3f}<{self._domain_support_floor:.3f}"
                    )
                    continue
                return ScopeCalibrationDecision(
                    calibrated=True,
                    version=version.version,
                    scope_level=level,
                    scope_key=key,
                    temperature=scope.temperature,
                    confidence_cap=self._borrowed_confidence_cap,
                    reason_codes=tuple(reasons) + (f"BORROWED_SCOPE:{level}",),
                )

            return ScopeCalibrationDecision(
                calibrated=True,
                version=version.version,
                scope_level=level,
                scope_key=key,
                temperature=scope.temperature,
                confidence_cap=1.0,
                reason_codes=tuple(reasons),
            )

        return ScopeCalibrationDecision(
            calibrated=False,
            version=version.version,
            reason_codes=tuple(reasons) or ("NO_USABLE_SCOPE",),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _fit_scopes(self, active: list[ReviewSampleRecord]) -> list[CalibrationScope]:
        if not active:
            return []
        buckets: dict[tuple[str, str], list[ReviewSampleRecord]] = {}
        for record in active:
            for level in SCOPE_LEVELS:
                buckets.setdefault((level, _scope_key(level, record)), []).append(record)

        scopes: list[CalibrationScope] = []
        for (level, key), records in sorted(buckets.items()):
            # Keep even one-sample scopes so adjudication can report the scope exists
            # but is undersampled, rather than conflating it with "never observed".
            scopes.append(_build_scope(level, key, records))
        return scopes

    @staticmethod
    def _candidate_from_audit(
        audit_record: RequisitionAuditRecord,
        sku_code: str,
    ) -> dict[str, Any] | None:
        for item in audit_record.ranked_candidates:
            if str(item.get("sku_code")) == sku_code:
                return item
        return None

    @staticmethod
    def _raw_logit_of(candidate: dict[str, Any]) -> float | None:
        if "raw_logit" in candidate and candidate["raw_logit"] is not None:
            return float(candidate["raw_logit"])
        raw_conf = candidate.get("raw_confidence")
        if raw_conf is None:
            return None
        # Recover the logit from the stored probability via the inverse sigmoid.
        import math

        prob = min(1.0 - 1e-12, max(1e-12, float(raw_conf)))
        return math.log(prob / (1.0 - prob))

    @property
    def min_scope_samples(self) -> int:
        return self._min_scope_samples

    def fit_scopes_from(self, samples: list[ReviewSampleRecord]) -> list[CalibrationScope]:
        """Public wrapper for fitting scope temperatures from an explicit active sample list."""
        return self._fit_scopes(samples)
