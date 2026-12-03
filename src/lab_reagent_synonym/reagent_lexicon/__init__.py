"""M2: Versioned chemical reagent synonym and purity-grade lexicon with optimistic locking."""

from .contracts import (
    LexiconEdgeRecord,
    LexiconPublishRequest,
    LexiconRevisionSnapshot,
    StaleLexiconRevisionError,
)
from .service import ReagentLexiconService

__all__ = [
    "LexiconEdgeRecord",
    "LexiconPublishRequest",
    "LexiconRevisionSnapshot",
    "ReagentLexiconService",
    "StaleLexiconRevisionError",
]
