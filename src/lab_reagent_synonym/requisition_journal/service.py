"""Audit journal service persisting requisition lineage to SQLite WAL and atomic JSON files."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from ..cas_token_normalizer.contracts import QueryNormalizationResult
from ..grade_calibrator.contracts import CalibrationOutcome
from ..hazmat_policy_filter.contracts import ApplicantContext, HazmatFilterSummary
from ..purity_alias_graph.contracts import PurityAliasExpansionResult
from ..reagent_store import ReagentSQLiteStore, utc_now_iso, write_json_atomically
from .contracts import RequisitionAuditRecord, SnapshotExportManifest


class RequisitionJournalService:
    """Records full reagent search provenance and exports crash-safe JSON snapshots."""

    def __init__(self, store: ReagentSQLiteStore, snapshot_dir: str | Path) -> None:
        self._store = store
        self._snapshot_dir = Path(snapshot_dir)
        self._snapshot_dir.mkdir(parents=True, exist_ok=True)

    def record_requisition(
        self,
        request_id: str,
        applicant: ApplicantContext,
        normalization: QueryNormalizationResult,
        expansion: PurityAliasExpansionResult,
        hazmat_summary: HazmatFilterSummary,
        calibration: CalibrationOutcome,
        config_digest: str,
    ) -> RequisitionAuditRecord:
        """Persist a complete requisition audit entry bound to active version and policy hash."""
        journal_id = f"JRN-{uuid.uuid4().hex[:12].upper()}"
        created_at = utc_now_iso()
        top_sku = calibration.ranked_items[0].sku_code if calibration.ranked_items else ""

        record = RequisitionAuditRecord(
            journal_id=journal_id,
            request_id=request_id or journal_id,
            applicant_id=applicant.applicant_id,
            applicant_role=applicant.applicant_role,
            raw_query=normalization.original_text,
            lexicon_version=expansion.lexicon_version,
            policy_hash=hazmat_summary.policy_hash,
            config_digest=config_digest,
            cache_key=expansion.cache_key,
            ood_rejected=calibration.ood_rejected,
            ood_reason=calibration.ood_reason,
            top_sku=top_sku,
            expansion_trace=[hit.to_dict() for hit in expansion.expanded_terms],
            ranked_candidates=[item.to_dict() for item in calibration.ranked_items],
            blocked_hazmat=[blk.to_dict() for blk in hazmat_summary.blocked_decisions],
            token_offsets=[tok.to_dict() for tok in normalization.tokens],
            created_at=created_at,
            calibration_version=calibration.calibration_version,
        )

        self._store.save_journal_entry(
            {
                "journal_id": record.journal_id,
                "request_id": record.request_id,
                "applicant_id": record.applicant_id,
                "applicant_role": record.applicant_role,
                "raw_query": record.raw_query,
                "lexicon_version": record.lexicon_version,
                "policy_hash": record.policy_hash,
                "config_digest": record.config_digest,
                "ood_rejected": record.ood_rejected,
                "top_sku": record.top_sku,
                "payload": record.to_dict(),
                "created_at": record.created_at,
            }
        )
        return record

    def get_record(self, journal_id: str) -> RequisitionAuditRecord | None:
        raw = self._store.fetch_journal_entry(journal_id)
        if raw is None:
            return None
        payload = raw["payload"]
        return RequisitionAuditRecord(
            journal_id=str(payload["journal_id"]),
            request_id=str(payload["request_id"]),
            applicant_id=str(payload["applicant_id"]),
            applicant_role=str(payload["applicant_role"]),
            raw_query=str(payload["raw_query"]),
            lexicon_version=int(payload["lexicon_version"]),
            policy_hash=str(payload["policy_hash"]),
            config_digest=str(payload["config_digest"]),
            cache_key=str(payload["cache_key"]),
            ood_rejected=bool(payload["ood_rejected"]),
            ood_reason=str(payload["ood_reason"]),
            top_sku=str(payload["top_sku"]),
            expansion_trace=list(payload.get("expansion_trace", [])),
            ranked_candidates=list(payload.get("ranked_candidates", [])),
            blocked_hazmat=list(payload.get("blocked_hazmat", [])),
            token_offsets=list(payload.get("token_offsets", [])),
            created_at=str(payload.get("created_at", raw["created_at"])),
            calibration_version=int(payload.get("calibration_version", 0)),
        )

    def list_recent(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._store.list_journal_entries(limit=limit)
        summaries: list[dict[str, Any]] = []
        for row in rows:
            payload = row["payload"]
            summaries.append(
                {
                    "journal_id": row["journal_id"],
                    "request_id": row["request_id"],
                    "applicant_id": row["applicant_id"],
                    "applicant_role": row["applicant_role"],
                    "raw_query": row["raw_query"],
                    "lexicon_version": row["lexicon_version"],
                    "policy_hash": row["policy_hash"],
                    "calibration_version": int(payload.get("calibration_version", 0)),
                    "ood_rejected": row["ood_rejected"],
                    "top_sku": row["top_sku"],
                    "candidate_count": len(payload.get("ranked_candidates", [])),
                    "blocked_count": len(payload.get("blocked_hazmat", [])),
                    "created_at": row["created_at"],
                }
            )
        return summaries

    def export_atomic_snapshot(
        self,
        filename: str = "requisition_journal_snapshot.json",
        limit: int = 200,
    ) -> SnapshotExportManifest:
        """Write a crash-safe JSON snapshot via tempfile + os.replace and return manifest."""
        entries = self._store.list_journal_entries(limit=limit)
        latest_ver = self._store.get_active_lexicon_version()
        latest_cal = int(self._store.get_calibration_ledger()["active_version"])
        exported_at = utc_now_iso()
        body = {
            "exported_at": exported_at,
            "latest_lexicon_version": latest_ver,
            "latest_calibration_version": latest_cal,
            "record_count": len(entries),
            "records": [row["payload"] for row in entries],
        }
        canonical_bytes = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
        checksum = hashlib.sha256(canonical_bytes).hexdigest()
        body["checksum_sha256"] = checksum
        target = self._snapshot_dir / filename
        write_json_atomically(target, body)
        return SnapshotExportManifest(
            snapshot_path=str(target),
            record_count=len(entries),
            latest_lexicon_version=latest_ver,
            checksum_sha256=checksum,
            exported_at=exported_at,
            latest_calibration_version=latest_cal,
        )
