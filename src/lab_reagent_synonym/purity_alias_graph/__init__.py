"""M3: Multi-hop reagent synonym expansion graph with cycle detection and versioned cache."""

from .contracts import (
    AliasCycleError,
    ExpandedTermHit,
    GraphCacheStats,
    PurityAliasExpansionResult,
)
from .service import PurityAliasGraphService

__all__ = [
    "AliasCycleError",
    "ExpandedTermHit",
    "GraphCacheStats",
    "PurityAliasExpansionResult",
    "PurityAliasGraphService",
]
