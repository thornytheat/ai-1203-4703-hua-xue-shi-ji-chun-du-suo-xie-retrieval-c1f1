"""Lexicon repository service backed by SQLite WAL with optimistic concurrency control."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable

from ..reagent_store import OptimisticConcurrencyError, ReagentSQLiteStore
from .contracts import (
    LexiconEdgeRecord,
    LexiconPublishRequest,
    LexiconRevisionSnapshot,
    StaleLexiconRevisionError,
)

VALID_RELATIONS = {"SYNONYM", "ABBREV", "CAS_LINK", "FORMULA", "GRADE_ALIAS"}


def compute_edges_digest(edges: Iterable[LexiconEdgeRecord]) -> str:
    """Calculate deterministic SHA-256 digest of a lexicon edge set."""
    canonical = sorted(edge.normalized_pair() for edge in edges)
    raw = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


class ReagentLexiconService:
    """Manages chemical synonym and purity-grade lexicon revisions in SQLite WAL."""

    def __init__(self, store: ReagentSQLiteStore, default_policy_hash: str = "default-policy") -> None:
        self._store = store
        self._default_policy_hash = default_policy_hash

    @property
    def current_version(self) -> int:
        return self._store.get_active_lexicon_version()

    def validate_edges(self, edges: Iterable[LexiconEdgeRecord]) -> list[tuple[str, str, str, float]]:
        """Validate edge schema, relation domain, weight bounds, and deduplicate entries."""
        dedup: dict[tuple[str, str, str], float] = {}
        for item in edges:
            src, dst, rel, wt = item.normalized_pair()
            if not src or not dst:
                raise ValueError("Lexicon edge source and target must be non-empty strings")
            if rel not in VALID_RELATIONS:
                raise ValueError(f"Unsupported lexicon relation: {rel}")
            if not (0.0 < wt <= 1.0):
                raise ValueError(f"Lexicon edge weight must be within (0, 1], got {wt}")
            key = (src, dst, rel)
            if key not in dedup or wt > dedup[key]:
                dedup[key] = wt
        if not dedup:
            raise ValueError("Cannot publish an empty lexicon revision")
        return sorted((src, dst, rel, wt) for (src, dst, rel), wt in dedup.items())

    def publish_revision(self, request: LexiconPublishRequest) -> LexiconRevisionSnapshot:
        """Persist a new lexicon version guarded by optimistic version lock (TRAP-26)."""
        validated = self.validate_edges(request.entries)
        records = tuple(
            LexiconEdgeRecord(source=s, target=t, relation=r, weight=w)
            for s, t, r, w in validated
        )
        entries_digest = compute_edges_digest(records)
        policy_hash = request.policy_hash or self._default_policy_hash
        try:
            meta = self._store.insert_lexicon_revision(
                expected_version=request.expected_version,
                author=request.author.strip() or "system",
                note=request.note.strip() or "lexicon update",
                policy_hash=policy_hash,
                entries_digest=entries_digest,
                edges=validated,
            )
        except OptimisticConcurrencyError as exc:
            raise StaleLexiconRevisionError(
                expected_version=exc.expected_version,
                current_version=exc.actual_version,
            ) from exc

        return LexiconRevisionSnapshot(
            version=int(meta["version"]),
            author=str(meta["author"]),
            note=str(meta["note"]),
            policy_hash=str(meta["policy_hash"]),
            entries_digest=str(meta["entries_digest"]),
            created_at=str(meta["created_at"]),
            edges=records,
        )

    def publish_incremental_patch(
        self,
        expected_version: int,
        author: str,
        note: str,
        add_entries: Iterable[LexiconEdgeRecord],
        remove_pairs: Iterable[tuple[str, str]] = (),
        policy_hash: str = "",
    ) -> LexiconRevisionSnapshot:
        """Merge incremental additions/removals onto the expected revision and publish."""
        active = self.get_revision(expected_version)
        if active is None and expected_version != 0:
            raise StaleLexiconRevisionError(
                expected_version=expected_version,
                current_version=self.current_version,
            )
        drop_set = {(s.strip(), t.strip()) for s, t in remove_pairs}
        merged: list[LexiconEdgeRecord] = []
        if active is not None:
            for edge in active.edges:
                if (edge.source.strip(), edge.target.strip()) not in drop_set:
                    merged.append(edge)
        merged.extend(add_entries)
        return self.publish_revision(
            LexiconPublishRequest(
                expected_version=expected_version,
                author=author,
                note=note,
                entries=tuple(merged),
                policy_hash=policy_hash or self._default_policy_hash,
            )
        )

    def get_revision(self, version: int | None = None) -> LexiconRevisionSnapshot | None:
        meta, edge_rows = self._store.fetch_lexicon_revision(version=version)
        if meta is None:
            return None
        edges = tuple(
            LexiconEdgeRecord(
                source=str(row["source_term"]),
                target=str(row["target_term"]),
                relation=str(row["relation"]),
                weight=float(row["weight"]),
            )
            for row in edge_rows
        )
        return LexiconRevisionSnapshot(
            version=int(meta["version"]),
            author=str(meta["author"]),
            note=str(meta["note"]),
            policy_hash=str(meta["policy_hash"]),
            entries_digest=str(meta["entries_digest"]),
            created_at=str(meta["created_at"]),
            edges=edges,
        )

    def list_revisions(self) -> list[dict[str, object]]:
        return self._store.list_lexicon_revisions()

    def seed_from_json_if_empty(self, json_path: str | Path, policy_hash: str = "") -> LexiconRevisionSnapshot:
        """Load baseline lexicon from JSON file when database has no revisions yet."""
        existing = self.get_revision()
        if existing is not None:
            return existing
        path = Path(json_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = tuple(
            LexiconEdgeRecord(
                source=str(item["source"]),
                target=str(item["target"]),
                relation=str(item["relation"]),
                weight=float(item.get("weight", 0.95)),
            )
            for item in payload.get("entries", [])
        )
        return self.publish_revision(
            LexiconPublishRequest(
                expected_version=0,
                author=str(payload.get("author", "seed_loader")),
                note=str(payload.get("note", "Initial baseline lexicon")),
                entries=entries,
                policy_hash=policy_hash or self._default_policy_hash,
            )
        )
