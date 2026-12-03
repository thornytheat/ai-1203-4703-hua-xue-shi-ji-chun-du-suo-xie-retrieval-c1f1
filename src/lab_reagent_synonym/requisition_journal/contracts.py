"""Data contracts for reagent requisition audit logging and atomic snapshot export."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RequisitionAuditRecord:
    """Immutable trace record binding query results to lexicon version and hazmat policy hash."""

    journal_id: str
    request_id: str
    applicant_id: str
    applicant_role: str
    raw_query: str
    lexicon_version: int
    policy_hash: str
    config_digest: str
    cache_key: str
    ood_rejected: bool
    ood_reason: str
    top_sku: str
    expansion_trace: list[dict[str, Any]] = field(default_factory=list)
    ranked_candidates: list[dict[str, Any]] = field(default_factory=list)
    blocked_hazmat: list[dict[str, Any]] = field(default_factory=list)
    token_offsets: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    calibration_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "journal_id": self.journal_id,
            "request_id": self.request_id,
            "applicant_id": self.applicant_id,
            "applicant_role": self.applicant_role,
            "raw_query": self.raw_query,
            "lexicon_version": self.lexicon_version,
            "policy_hash": self.policy_hash,
            "config_digest": self.config_digest,
            "cache_key": self.cache_key,
            "calibration_version": self.calibration_version,
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "top_sku": self.top_sku,
            "expansion_trace": self.expansion_trace,
            "ranked_candidates": self.ranked_candidates,
            "blocked_hazmat": self.blocked_hazmat,
            "token_offsets": self.token_offsets,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class SnapshotExportManifest:
    """Metadata describing an atomically written requisition snapshot file."""

    snapshot_path: str
    record_count: int
    latest_lexicon_version: int
    checksum_sha256: str
    exported_at: str
    latest_calibration_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_path": self.snapshot_path,
            "record_count": self.record_count,
            "latest_lexicon_version": self.latest_lexicon_version,
            "latest_calibration_version": self.latest_calibration_version,
            "checksum_sha256": self.checksum_sha256,
            "exported_at": self.exported_at,
        }
