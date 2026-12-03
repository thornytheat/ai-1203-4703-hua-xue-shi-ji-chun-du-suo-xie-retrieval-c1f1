"""Data contracts for versioned reagent synonym lexicon storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StaleLexiconRevisionError(RuntimeError):
    """Raised when a lexicon publish attempt carries an outdated expected_version."""

    def __init__(self, expected_version: int, current_version: int) -> None:
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"Rejected stale lexicon commit: expected_version={expected_version}, "
            f"current_version={current_version}"
        )


@dataclass(frozen=True)
class LexiconEdgeRecord:
    """Directed synonym, abbreviation, formula, grade, or CAS link entry."""

    source: str
    target: str
    relation: str
    weight: float = 0.95

    def normalized_pair(self) -> tuple[str, str, str, float]:
        return (
            self.source.strip(),
            self.target.strip(),
            self.relation.strip().upper(),
            round(float(self.weight), 6),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "weight": self.weight,
        }


@dataclass(frozen=True)
class LexiconPublishRequest:
    """Request payload for atomically publishing a new lexicon revision."""

    expected_version: int
    author: str
    note: str
    entries: tuple[LexiconEdgeRecord, ...]
    policy_hash: str = ""


@dataclass(frozen=True)
class LexiconRevisionSnapshot:
    """Immutable view of a persisted lexicon revision and all its synonym edges."""

    version: int
    author: str
    note: str
    policy_hash: str
    entries_digest: str
    created_at: str
    edges: tuple[LexiconEdgeRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "author": self.author,
            "note": self.note,
            "policy_hash": self.policy_hash,
            "entries_digest": self.entries_digest,
            "created_at": self.created_at,
            "edge_count": len(self.edges),
            "edges": [edge.to_dict() for edge in self.edges],
        }
