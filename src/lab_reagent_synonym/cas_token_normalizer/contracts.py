"""Data contracts for chemical token normalization and character-offset alignment."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class NormalizedTokenSpan:
    """Single normalized token with exact [start, end) character offsets in original query."""

    normalized: str
    raw_slice: str
    start_offset: int
    end_offset: int
    token_kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "normalized": self.normalized,
            "raw_slice": self.raw_slice,
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "token_kind": self.token_kind,
        }


@dataclass(frozen=True)
class CasIdentifierMatch:
    """Detected CAS Registry Number preserving exact leading zeros as string."""

    cas_string: str
    raw_slice: str
    start_offset: int
    end_offset: int
    checksum_valid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cas_string": self.cas_string,
            "raw_slice": self.raw_slice,
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "checksum_valid": self.checksum_valid,
        }


@dataclass(frozen=True)
class SkuCodeMatch:
    """Detected laboratory inventory SKU code preserving leading zeros."""

    sku_code: str
    raw_slice: str
    start_offset: int
    end_offset: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_code": self.sku_code,
            "raw_slice": self.raw_slice,
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
        }


@dataclass(frozen=True)
class QueryNormalizationResult:
    """Full normalization output linking normalized tokens back to exact original slices."""

    original_text: str
    normalized_text: str
    tokens: tuple[NormalizedTokenSpan, ...] = field(default_factory=tuple)
    cas_matches: tuple[CasIdentifierMatch, ...] = field(default_factory=tuple)
    sku_matches: tuple[SkuCodeMatch, ...] = field(default_factory=tuple)
    detected_grades: tuple[str, ...] = field(default_factory=tuple)
    detected_volume_ml: int | None = None
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def normalized_terms(self) -> list[str]:
        return [tok.normalized for tok in self.tokens if tok.token_kind != "PUNCT"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_text": self.original_text,
            "normalized_text": self.normalized_text,
            "tokens": [tok.to_dict() for tok in self.tokens],
            "cas_matches": [item.to_dict() for item in self.cas_matches],
            "sku_matches": [item.to_dict() for item in self.sku_matches],
            "detected_grades": list(self.detected_grades),
            "detected_volume_ml": self.detected_volume_ml,
            "diagnostics": list(self.diagnostics),
        }
