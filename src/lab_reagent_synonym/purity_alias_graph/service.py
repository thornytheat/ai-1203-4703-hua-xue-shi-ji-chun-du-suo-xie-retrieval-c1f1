"""Directed acyclic synonym graph with DFS cycle detection and digest-keyed cache."""

from __future__ import annotations

import hashlib
import re
from collections import deque
from typing import Iterable

from ..reagent_lexicon.contracts import LexiconEdgeRecord, LexiconRevisionSnapshot
from .contracts import (
    AliasCycleError,
    ExpandedTermHit,
    GraphCacheStats,
    PurityAliasExpansionResult,
)

CAS_SHAPE_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")


def _norm_node_key(term: str) -> str:
    return term.strip().lower()


def detect_graph_cycle(edges: Iterable[LexiconEdgeRecord]) -> tuple[str, ...] | None:
    """Detect directed cycles or self-loops using three-color DFS and return cycle path."""
    adjacency: dict[str, list[tuple[str, str]]] = {}
    display_name: dict[str, str] = {}
    nodes: set[str] = set()

    for edge in edges:
        src_clean = edge.source.strip()
        dst_clean = edge.target.strip()
        src_key = _norm_node_key(src_clean)
        dst_key = _norm_node_key(dst_clean)
        display_name.setdefault(src_key, src_clean)
        display_name.setdefault(dst_key, dst_clean)
        nodes.add(src_key)
        nodes.add(dst_key)
        if src_key == dst_key:
            return (src_clean, dst_clean)
        adjacency.setdefault(src_key, []).append((dst_key, dst_clean))

    color: dict[str, int] = {node: 0 for node in nodes}
    stack: list[str] = []
    stack_pos: dict[str, int] = {}

    for start in sorted(nodes):
        if color[start] != 0:
            continue
        frames: list[tuple[str, int]] = [(start, 0)]
        color[start] = 1
        stack_pos[start] = len(stack)
        stack.append(start)

        while frames:
            current, next_idx = frames[-1]
            neighbors = adjacency.get(current, [])
            if next_idx >= len(neighbors):
                frames.pop()
                color[current] = 2
                popped = stack.pop()
                stack_pos.pop(popped, None)
                continue

            frames[-1] = (current, next_idx + 1)
            nxt_key, _ = neighbors[next_idx]
            if color[nxt_key] == 1:
                loop_start = stack_pos[nxt_key]
                cycle_keys = stack[loop_start:] + [nxt_key]
                return tuple(display_name[key] for key in cycle_keys)
            if color[nxt_key] == 0:
                color[nxt_key] = 1
                stack_pos[nxt_key] = len(stack)
                stack.append(nxt_key)
                frames.append((nxt_key, 0))
    return None


class PurityAliasGraphService:
    """Compiles versioned lexicon snapshots into an acyclic expansion graph with cache invalidation."""

    def __init__(self, max_hops: int = 4, hop_decay_base: float = 0.84) -> None:
        self._max_hops = max(1, int(max_hops))
        self._hop_decay_base = float(hop_decay_base)
        self._active_cache_key: str = ""
        self._adjacency: dict[str, list[LexiconEdgeRecord]] = {}
        self._expansion_cache: dict[tuple[str, ...], PurityAliasExpansionResult] = {}
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        self._invalidations: int = 0

    def update_parameters(self, max_hops: int | None = None, hop_decay_base: float | None = None) -> None:
        """Update traversal parameters; cache fingerprint changes immediately on next query."""
        if max_hops is not None:
            self._max_hops = max(1, int(max_hops))
        if hop_decay_base is not None:
            if not (0.1 <= float(hop_decay_base) <= 1.0):
                raise ValueError("hop_decay_base must lie within [0.1, 1.0]")
            self._hop_decay_base = float(hop_decay_base)

    def build_cache_key(self, snapshot: LexiconRevisionSnapshot, config_digest: str = "") -> str:
        """Compose version + entries digest + parameter fingerprint for TRAP-54 invalidation."""
        raw = (
            f"v{snapshot.version}|{snapshot.entries_digest}|{snapshot.policy_hash}|"
            f"hops={self._max_hops}|decay={self._hop_decay_base:.4f}|cfg={config_digest}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def ensure_graph_loaded(self, snapshot: LexiconRevisionSnapshot, config_digest: str = "") -> str:
        """Validate DAG acyclicity (TRAP-20) and invalidate stale cache on version/config change (TRAP-54)."""
        target_key = self.build_cache_key(snapshot, config_digest=config_digest)
        if target_key == self._active_cache_key and self._adjacency:
            return target_key

        cycle = detect_graph_cycle(snapshot.edges)
        if cycle is not None:
            raise AliasCycleError(cycle)

        compiled: dict[str, list[LexiconEdgeRecord]] = {}
        for edge in snapshot.edges:
            key = _norm_node_key(edge.source)
            compiled.setdefault(key, []).append(edge)
        for key in compiled:
            compiled[key].sort(key=lambda item: (-item.weight, item.target, item.relation))

        if self._active_cache_key and self._active_cache_key != target_key:
            self._invalidations += 1
        self._adjacency = compiled
        self._expansion_cache.clear()
        self._active_cache_key = target_key
        return target_key

    def expand_terms(
        self,
        seed_terms: Iterable[str],
        snapshot: LexiconRevisionSnapshot,
        config_digest: str = "",
    ) -> PurityAliasExpansionResult:
        """Expand query seed terms along verified acyclic synonym graph with hop decay."""
        cache_key = self.ensure_graph_loaded(snapshot, config_digest=config_digest)
        cleaned_seeds = tuple(dict.fromkeys(term.strip() for term in seed_terms if term and term.strip()))
        if cleaned_seeds in self._expansion_cache:
            self._cache_hits += 1
            cached = self._expansion_cache[cleaned_seeds]
            return PurityAliasExpansionResult(
                lexicon_version=cached.lexicon_version,
                cache_key=cached.cache_key,
                cache_hit=True,
                seed_terms=cached.seed_terms,
                expanded_terms=cached.expanded_terms,
                expanded_cas=cached.expanded_cas,
                expanded_grades=cached.expanded_grades,
            )

        self._cache_misses += 1
        best_hits: dict[str, ExpandedTermHit] = {}
        expanded_cas: list[str] = []
        expanded_grades: list[str] = []
        seen_cas: set[str] = set()
        seen_grades: set[str] = set()

        for seed in cleaned_seeds:
            seed_key = _norm_node_key(seed)
            seed_hit = ExpandedTermHit(
                term=seed,
                origin_term=seed,
                hops=0,
                accumulated_weight=1.0,
                path=(seed,),
                relations=(),
            )
            self._record_best_hit(best_hits, seed_hit)
            if CAS_SHAPE_RE.match(seed) and seed not in seen_cas:
                seen_cas.add(seed)
                expanded_cas.append(seed)

            queue: deque[tuple[str, float, int, tuple[str, ...], tuple[str, ...]]] = deque(
                [(seed_key, 1.0, 0, (seed,), ())]
            )
            visited_best: dict[str, float] = {seed_key: 1.0}

            while queue:
                curr_key, curr_weight, curr_hops, curr_path, curr_rels = queue.popleft()
                if curr_hops >= self._max_hops:
                    continue
                for edge in self._adjacency.get(curr_key, ()):
                    nxt_term = edge.target.strip()
                    nxt_key = _norm_node_key(nxt_term)
                    nxt_hops = curr_hops + 1
                    nxt_weight = curr_weight * edge.weight * (self._hop_decay_base ** nxt_hops)
                    if visited_best.get(nxt_key, 0.0) >= nxt_weight:
                        continue
                    visited_best[nxt_key] = nxt_weight
                    nxt_path = curr_path + (nxt_term,)
                    nxt_rels = curr_rels + (edge.relation,)
                    hit = ExpandedTermHit(
                        term=nxt_term,
                        origin_term=seed,
                        hops=nxt_hops,
                        accumulated_weight=nxt_weight,
                        path=nxt_path,
                        relations=nxt_rels,
                    )
                    self._record_best_hit(best_hits, hit)
                    if edge.relation == "CAS_LINK" or CAS_SHAPE_RE.match(nxt_term):
                        if nxt_term not in seen_cas:
                            seen_cas.add(nxt_term)
                            expanded_cas.append(nxt_term)
                    if edge.relation == "GRADE_ALIAS":
                        grade_code = nxt_term.upper()
                        if grade_code not in seen_grades:
                            seen_grades.add(grade_code)
                            expanded_grades.append(grade_code)
                    queue.append((nxt_key, nxt_weight, nxt_hops, nxt_path, nxt_rels))

        ordered_hits = tuple(
            sorted(
                best_hits.values(),
                key=lambda item: (-item.accumulated_weight, item.hops, item.term),
            )
        )
        result = PurityAliasExpansionResult(
            lexicon_version=snapshot.version,
            cache_key=cache_key,
            cache_hit=False,
            seed_terms=cleaned_seeds,
            expanded_terms=ordered_hits,
            expanded_cas=tuple(expanded_cas),
            expanded_grades=tuple(expanded_grades),
        )
        self._expansion_cache[cleaned_seeds] = result
        return result

    def _record_best_hit(self, bucket: dict[str, ExpandedTermHit], candidate: ExpandedTermHit) -> None:
        key = _norm_node_key(candidate.term)
        prev = bucket.get(key)
        if prev is None or candidate.accumulated_weight > prev.accumulated_weight:
            bucket[key] = candidate

    def get_cache_stats(self) -> GraphCacheStats:
        return GraphCacheStats(
            cache_key=self._active_cache_key,
            cache_hits=self._cache_hits,
            cache_misses=self._cache_misses,
            invalidations=self._invalidations,
        )
