"""Data contracts for multi-channel catalog retrieval and batch-invariant matching."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CatalogReagentItem:
    """Single laboratory reagent SKU record loaded from SQLite catalog."""

    sku_code: str
    cas_number: str
    canonical_name: str
    english_name: str
    formula: str
    purity_grade: str
    purity_pct: float
    hazmat_tier: str
    pack_volume_ml: int
    stock_bottles: int
    aliases: tuple[str, ...] = field(default_factory=tuple)
    historical_pos: int = 1

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CatalogReagentItem":
        return cls(
            sku_code=str(raw["sku_code"]),
            cas_number=str(raw["cas_number"]),
            canonical_name=str(raw["canonical_name"]),
            english_name=str(raw["english_name"]),
            formula=str(raw["formula"]),
            purity_grade=str(raw["purity_grade"]).upper(),
            purity_pct=float(raw["purity_pct"]),
            hazmat_tier=str(raw["hazmat_tier"]).upper(),
            pack_volume_ml=int(raw["pack_volume_ml"]),
            stock_bottles=int(raw["stock_bottles"]),
            aliases=tuple(str(item) for item in raw.get("aliases", [])),
            historical_pos=int(raw.get("historical_pos", 1)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "cas_number": self.cas_number,
            "canonical_name": self.canonical_name,
            "english_name": self.english_name,
            "formula": self.formula,
            "purity_grade": self.purity_grade,
            "purity_pct": self.purity_pct,
            "hazmat_tier": self.hazmat_tier,
            "pack_volume_ml": self.pack_volume_ml,
            "stock_bottles": self.stock_bottles,
            "aliases": list(self.aliases),
            "historical_pos": self.historical_pos,
        }


@dataclass(frozen=True)
class SingleQueryMatchInput:
    """Normalized and expanded query descriptor for one requisition search."""

    query_id: str
    term_weights: dict[str, float]
    cas_targets: tuple[str, ...] = field(default_factory=tuple)
    sku_targets: tuple[str, ...] = field(default_factory=tuple)
    required_grade: str = ""
    detected_grades: tuple[str, ...] = field(default_factory=tuple)
    top_k: int = 8


@dataclass(frozen=True)
class ChannelScoreBreakdown:
    """Raw heterogeneous channel scores prior to RRF / quantile fusion."""

    lexical_bm25: float
    cas_exact_score: float
    purity_compat_score: float
    matched_terms: tuple[str, ...]
    query_coverage: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lexical_bm25": round(self.lexical_bm25, 6),
            "cas_exact_score": round(self.cas_exact_score, 6),
            "purity_compat_score": round(self.purity_compat_score, 6),
            "matched_terms": list(self.matched_terms),
            "query_coverage": round(self.query_coverage, 6),
        }


@dataclass(frozen=True)
class MatchCandidate:
    """Retrieved catalog item with raw multi-channel scores."""

    item: CatalogReagentItem
    scores: ChannelScoreBreakdown

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.item.sku_code,
            "cas_number": self.item.cas_number,
            "canonical_name": self.item.canonical_name,
            "purity_grade": self.item.purity_grade,
            "hazmat_tier": self.item.hazmat_tier,
            "historical_pos": self.item.historical_pos,
            "scores": self.scores.to_dict(),
        }


@dataclass(frozen=True)
class BatchMatchResponse:
    """Ordered retrieval results for a batch of queries."""

    results_by_query_id: dict[str, tuple[MatchCandidate, ...]]
    batch_size: int
