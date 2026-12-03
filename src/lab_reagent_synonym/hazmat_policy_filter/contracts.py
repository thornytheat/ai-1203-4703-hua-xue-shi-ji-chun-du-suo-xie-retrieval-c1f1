"""Data contracts for hazardous reagent compliance filtering and approval gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ApplicantContext:
    """Requisition applicant identity, safety clearance level, and requested quantity."""

    applicant_id: str
    applicant_role: str
    requested_volume_ml: int
    safety_training_valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "applicant_id": self.applicant_id,
            "applicant_role": self.applicant_role,
            "requested_volume_ml": self.requested_volume_ml,
            "safety_training_valid": self.safety_training_valid,
        }


@dataclass(frozen=True)
class HazmatCheckDecision:
    """Compliance evaluation outcome for a single candidate reagent SKU."""

    sku_code: str
    cas_number: str
    canonical_name: str
    hazmat_tier: str
    allowed: bool
    approval_level: str
    requires_dual_approval: bool
    block_reason_codes: tuple[str, ...] = field(default_factory=tuple)
    max_allowed_volume_ml: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "cas_number": self.cas_number,
            "canonical_name": self.canonical_name,
            "hazmat_tier": self.hazmat_tier,
            "allowed": self.allowed,
            "approval_level": self.approval_level,
            "requires_dual_approval": self.requires_dual_approval,
            "block_reason_codes": list(self.block_reason_codes),
            "max_allowed_volume_ml": self.max_allowed_volume_ml,
        }


@dataclass(frozen=True)
class HazmatFilterSummary:
    """Aggregated compliance gate result attached to policy hash."""

    policy_id: str
    policy_hash: str
    allowed_skus: tuple[str, ...]
    blocked_decisions: tuple[HazmatCheckDecision, ...]
    all_decisions: tuple[HazmatCheckDecision, ...]

    def decision_for(self, sku_code: str) -> HazmatCheckDecision | None:
        for item in self.all_decisions:
            if item.sku_code == sku_code:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "policy_hash": self.policy_hash,
            "allowed_skus": list(self.allowed_skus),
            "blocked_decisions": [item.to_dict() for item in self.blocked_decisions],
        }
