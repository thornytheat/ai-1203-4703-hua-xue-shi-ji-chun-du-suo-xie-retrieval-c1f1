"""Data contracts for heterogeneous channel fusion, probability calibration, and OOD gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CalibrationConfig:
    """Parameters governing RRF fusion, position debiasing, temperature scaling, and OOD gating."""

    rrf_k: float = 45.0
    lexical_weight: float = 0.42
    cas_weight: float = 0.35
    purity_weight: float = 0.23
    position_propensity_decay: float = 0.86
    temperature: float = 1.85
    ood_energy_threshold: float = 0.42
    min_coverage_for_in_domain: float = 0.18

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CalibrationConfig":
        weights = raw.get("channel_weights") or {}
        return cls(
            rrf_k=float(raw.get("rrf_k", 45.0)),
            lexical_weight=float(weights.get("lexical", 0.42)),
            cas_weight=float(weights.get("cas_exact", 0.35)),
            purity_weight=float(weights.get("purity_compat", 0.23)),
            position_propensity_decay=float(raw.get("position_propensity_decay", 0.86)),
            temperature=float(raw.get("temperature", 1.85)),
            ood_energy_threshold=float(raw.get("ood_energy_threshold", 0.42)),
            min_coverage_for_in_domain=float(raw.get("min_coverage_for_in_domain", 0.18)),
        )


@dataclass(frozen=True)
class CalibratedReagentRank:
    """Final ranked reagent candidate with scale-invariant fusion and calibrated confidence."""

    rank: int
    sku_code: str
    cas_number: str
    canonical_name: str
    purity_grade: str
    hazmat_tier: str
    rrf_fusion_score: float
    quantile_fusion_score: float
    ips_debias_factor: float
    raw_confidence: float
    calibrated_confidence: float
    approval_level: str
    requires_dual_approval: bool
    raw_logit: float = 0.0
    calibration_version: int = 0
    calibration_scope: str = ""
    calibration_reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sku_code": self.sku_code,
            "cas_number": self.cas_number,
            "canonical_name": self.canonical_name,
            "purity_grade": self.purity_grade,
            "hazmat_tier": self.hazmat_tier,
            "rrf_fusion_score": round(self.rrf_fusion_score, 6),
            "quantile_fusion_score": round(self.quantile_fusion_score, 6),
            "ips_debias_factor": round(self.ips_debias_factor, 6),
            "raw_confidence": round(self.raw_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "approval_level": self.approval_level,
            "requires_dual_approval": self.requires_dual_approval,
            "raw_logit": round(self.raw_logit, 6),
            "calibration_version": self.calibration_version,
            "calibration_scope": self.calibration_scope,
            "calibration_reason_codes": list(self.calibration_reason_codes),
        }


@dataclass(frozen=True)
class CalibrationOutcome:
    """Calibrated ranking output accompanied by OOD rejection status and diagnostics."""

    ranked_items: tuple[CalibratedReagentRank, ...] = field(default_factory=tuple)
    ood_rejected: bool = False
    ood_energy: float = 0.0
    ood_reason: str = ""
    temperature_used: float = 1.0
    calibration_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ood_rejected": self.ood_rejected,
            "ood_energy": round(self.ood_energy, 6),
            "ood_reason": self.ood_reason,
            "temperature_used": round(self.temperature_used, 6),
            "calibration_version": self.calibration_version,
            "ranked_items": [item.to_dict() for item in self.ranked_items],
        }
