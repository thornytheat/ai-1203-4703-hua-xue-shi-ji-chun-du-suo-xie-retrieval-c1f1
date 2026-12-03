"""M4: Multi-channel reagent catalog matching with strict batch=1 vs batch=N invariance."""

from .contracts import (
    BatchMatchResponse,
    CatalogReagentItem,
    ChannelScoreBreakdown,
    MatchCandidate,
    SingleQueryMatchInput,
)
from .service import CatalogMatcherService

__all__ = [
    "BatchMatchResponse",
    "CatalogMatcherService",
    "CatalogReagentItem",
    "ChannelScoreBreakdown",
    "MatchCandidate",
    "SingleQueryMatchInput",
]
