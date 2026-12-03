"""Policy engine enforcing precursor, explosive, and toxic chemical approval rules."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from ..catalog_matcher.contracts import MatchCandidate
from .contracts import ApplicantContext, HazmatCheckDecision, HazmatFilterSummary

DEFAULT_ROLE_CLEARANCE = {
    "L1_STUDENT": 1,
    "L2_LAB_STAFF": 2,
    "L3_PI": 3,
    "L4_SAFETY_OFFICER": 4,
}

DEFAULT_HAZMAT_TIERS: dict[str, dict[str, Any]] = {
    "NONE": {"min_clearance": 1, "max_volume_ml": 50000, "requires_dual_approval": False},
    "CORROSIVE": {"min_clearance": 1, "max_volume_ml": 2500, "requires_dual_approval": False},
    "FLAMMABLE": {"min_clearance": 1, "max_volume_ml": 5000, "requires_dual_approval": False},
    "PRECURSOR_CAT3": {"min_clearance": 2, "max_volume_ml": 1000, "requires_dual_approval": True},
    "PRECURSOR_CAT2": {"min_clearance": 3, "max_volume_ml": 500, "requires_dual_approval": True},
    "EXPLOSIVE_PRECURSOR": {"min_clearance": 3, "max_volume_ml": 500, "requires_dual_approval": True},
    "HIGHLY_TOXIC": {"min_clearance": 4, "max_volume_ml": 100, "requires_dual_approval": True},
}

APPROVAL_LEVEL_NAMES = {
    1: "LAB_SELF_CHECK",
    2: "LAB_MANAGER_REVIEW",
    3: "PI_AND_SAFETY_DUAL_SIGN",
    4: "UNIVERSITY_SECURITY_LOCKBOX",
}


class HazmatPolicyFilterService:
    """Filters retrieved reagent candidates against institutional hazmat clearance rules."""

    def __init__(self, policy_config: dict[str, Any] | None = None) -> None:
        cfg = policy_config or {}
        self._policy_id = str(cfg.get("policy_id", "lab-hazmat-default"))
        self._role_clearance = {
            str(k).upper(): int(v)
            for k, v in (cfg.get("role_clearance_rank") or DEFAULT_ROLE_CLEARANCE).items()
        }
        self._tiers: dict[str, dict[str, Any]] = {
            str(k).upper(): dict(v)
            for k, v in (cfg.get("hazmat_tiers") or DEFAULT_HAZMAT_TIERS).items()
        }
        self._policy_hash = self._compute_policy_hash()

    @property
    def policy_id(self) -> str:
        return self._policy_id

    @property
    def policy_hash(self) -> str:
        return self._policy_hash

    def _compute_policy_hash(self) -> str:
        payload = json.dumps(
            {
                "policy_id": self._policy_id,
                "role_clearance": self._role_clearance,
                "hazmat_tiers": self._tiers,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def resolve_clearance_rank(self, role: str) -> int:
        return self._role_clearance.get(role.strip().upper(), 0)

    def evaluate_single(
        self,
        candidate: MatchCandidate,
        applicant: ApplicantContext,
    ) -> HazmatCheckDecision:
        """Evaluate role clearance, volume cap, training validity, and stock availability."""
        item = candidate.item
        tier_name = item.hazmat_tier.strip().upper()
        tier_rule = self._tiers.get(tier_name)
        block_reasons: list[str] = []

        if tier_rule is None:
            return HazmatCheckDecision(
                sku_code=item.sku_code,
                cas_number=item.cas_number,
                canonical_name=item.canonical_name,
                hazmat_tier=tier_name,
                allowed=False,
                approval_level="MANUAL_SAFETY_AUDIT",
                requires_dual_approval=True,
                block_reason_codes=("UNKNOWN_HAZMAT_TIER",),
                max_allowed_volume_ml=0,
            )

        min_clearance = int(tier_rule["min_clearance"])
        max_volume_ml = int(tier_rule["max_volume_ml"])
        dual_approval = bool(tier_rule["requires_dual_approval"])
        applicant_rank = self.resolve_clearance_rank(applicant.applicant_role)

        if not applicant.safety_training_valid and tier_name != "NONE":
            block_reasons.append("EXPIRED_SAFETY_TRAINING")
        if applicant_rank == 0:
            block_reasons.append(f"UNRECOGNIZED_ROLE:{applicant.applicant_role}")
        elif applicant_rank < min_clearance:
            block_reasons.append(
                f"INSUFFICIENT_CLEARANCE:need_L{min_clearance}_got_L{applicant_rank}"
            )

        req_vol = max(0, int(applicant.requested_volume_ml))
        if req_vol > max_volume_ml:
            block_reasons.append(f"EXCEEDS_VOLUME_CAP:{req_vol}>{max_volume_ml}mL")

        if item.stock_bottles <= 0:
            block_reasons.append("OUT_OF_STOCK")

        approval_level = APPROVAL_LEVEL_NAMES.get(min_clearance, "MANUAL_SAFETY_AUDIT")
        return HazmatCheckDecision(
            sku_code=item.sku_code,
            cas_number=item.cas_number,
            canonical_name=item.canonical_name,
            hazmat_tier=tier_name,
            allowed=(len(block_reasons) == 0),
            approval_level=approval_level,
            requires_dual_approval=dual_approval,
            block_reason_codes=tuple(block_reasons),
            max_allowed_volume_ml=max_volume_ml,
        )

    def filter_candidates(
        self,
        candidates: Iterable[MatchCandidate],
        applicant: ApplicantContext,
    ) -> tuple[tuple[MatchCandidate, ...], HazmatFilterSummary]:
        """Partition candidates into permitted requisitions and blocked items with audit reasons."""
        allowed_candidates: list[MatchCandidate] = []
        allowed_skus: list[str] = []
        blocked_decisions: list[HazmatCheckDecision] = []
        all_decisions: list[HazmatCheckDecision] = []

        for cand in candidates:
            decision = self.evaluate_single(cand, applicant)
            all_decisions.append(decision)
            if decision.allowed:
                allowed_candidates.append(cand)
                allowed_skus.append(cand.item.sku_code)
            else:
                blocked_decisions.append(decision)

        summary = HazmatFilterSummary(
            policy_id=self._policy_id,
            policy_hash=self._policy_hash,
            allowed_skus=tuple(allowed_skus),
            blocked_decisions=tuple(blocked_decisions),
            all_decisions=tuple(all_decisions),
        )
        return tuple(allowed_candidates), summary
