"""Data contracts for multi-hop synonym graph expansion and cycle diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class AliasCycleError(ValueError):
    """Raised when the synonym expansion graph contains a directed cycle or self-loop."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        rendered = " -> ".join(cycle_path)
        super().__init__(f"Cyclic dependency detected in reagent alias graph: {rendered}")


@dataclass(frozen=True)
class ExpandedTermHit:
    """Single expanded term reachable from a seed query token."""

    term: str
    origin_term: str
    hops: int
    accumulated_weight: float
    path: tuple[str, ...]
    relations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "term": self.term,
            "origin_term": self.origin_term,
            "hops": self.hops,
            "accumulated_weight": round(self.accumulated_weight, 6),
            "path": list(self.path),
            "relations": list(self.relations),
        }


@dataclass(frozen=True)
class GraphCacheStats:
    """Observability snapshot of graph cache invalidation behavior."""

    cache_key: str
    cache_hits: int
    cache_misses: int
    invalidations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "invalidations": self.invalidations,
        }


@dataclass(frozen=True)
class PurityAliasExpansionResult:
    """Traceable multi-hop synonym expansion outcome bound to lexicon version and cache key."""

    lexicon_version: int
    cache_key: str
    cache_hit: bool
    seed_terms: tuple[str, ...]
    expanded_terms: tuple[ExpandedTermHit, ...] = field(default_factory=tuple)
    expanded_cas: tuple[str, ...] = field(default_factory=tuple)
    expanded_grades: tuple[str, ...] = field(default_factory=tuple)

    def weight_map(self) -> dict[str, float]:
        best: dict[str, float] = {}
        for item in self.expanded_terms:
            key = item.term.lower()
            if key not in best or item.accumulated_weight > best[key]:
                best[key] = item.accumulated_weight
        return best

    def to_dict(self) -> dict[str, Any]:
        return {
            "lexicon_version": self.lexicon_version,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "seed_terms": list(self.seed_terms),
            "expanded_terms": [item.to_dict() for item in self.expanded_terms],
            "expanded_cas": list(self.expanded_cas),
            "expanded_grades": list(self.expanded_grades),
        }
