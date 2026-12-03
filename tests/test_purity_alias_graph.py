"""Unit tests for M3 purity_alias_graph (TRAP-20, TRAP-54)."""

from __future__ import annotations

import unittest

from lab_reagent_synonym.purity_alias_graph import (
    AliasCycleError,
    PurityAliasGraphService,
)
from lab_reagent_synonym.reagent_lexicon import (
    LexiconEdgeRecord,
    LexiconRevisionSnapshot,
)


def _make_snapshot(
    version: int,
    edges: list[tuple[str, str, str, float]],
    digest: str = "dig-1",
    policy_hash: str = "pol-1",
) -> LexiconRevisionSnapshot:
    return LexiconRevisionSnapshot(
        version=version,
        author="tester",
        note=f"v{version}",
        policy_hash=policy_hash,
        entries_digest=digest,
        created_at="2026-12-03T00:00:00+00:00",
        edges=tuple(LexiconEdgeRecord(s, t, r, w) for s, t, r, w in edges),
    )


class TestPurityAliasGraph(unittest.TestCase):
    def setUp(self) -> None:
        self.graph = PurityAliasGraphService(max_hops=4, hop_decay_base=0.85)
        self.v1 = _make_snapshot(
            1,
            [
                ("酒精", "无水乙醇", "SYNONYM", 0.95),
                ("无水乙醇", "EtOH", "ABBREV", 0.96),
                ("EtOH", "00064-17-5", "CAS_LINK", 0.99),
                ("分析纯", "AR", "GRADE_ALIAS", 0.98),
            ],
            digest="dig-v1",
        )

    def test_multi_hop_expansion_reaches_cas_and_records_paths(self) -> None:
        """Expands 酒精 -> 无水乙醇 -> EtOH -> 00064-17-5 with decaying weights and paths."""
        res = self.graph.expand_terms(["酒精", "分析纯"], self.v1, config_digest="cfg-a")
        self.assertFalse(res.cache_hit)
        self.assertIn("00064-17-5", res.expanded_cas)
        self.assertIn("AR", res.expanded_grades)
        cas_hit = next(item for item in res.expanded_terms if item.term == "00064-17-5")
        self.assertEqual(cas_hit.hops, 3)
        self.assertEqual(cas_hit.path, ("酒精", "无水乙醇", "EtOH", "00064-17-5"))

    def test_trap20_cycle_detection_returns_explicit_cycle_path(self) -> None:
        """TRAP-20: Directed cycle A->B->C->A raises AliasCycleError with closed cycle_path."""
        cyclic = _make_snapshot(
            2,
            [
                ("醚醇混液", "乙醚替代液", "SYNONYM", 0.9),
                ("乙醚替代液", "快干溶剂X", "SYNONYM", 0.9),
                ("快干溶剂X", "醚醇混液", "SYNONYM", 0.9),
            ],
            digest="dig-cycle",
        )
        with self.assertRaises(AliasCycleError) as ctx:
            self.graph.expand_terms(["醚醇混液"], cyclic)
        path = ctx.exception.cycle_path
        self.assertGreaterEqual(len(path), 4)
        self.assertEqual(path[0], path[-1])
        self.assertEqual(set(path), {"醚醇混液", "乙醚替代液", "快干溶剂X"})

    def test_trap20_self_loop_rejected_immediately(self) -> None:
        """TRAP-20: Self-referencing alias edge X->X is caught as a 2-element cycle."""
        self_loop = _make_snapshot(3, [("EtOH", "EtOH", "SYNONYM", 0.95)], digest="dig-self")
        with self.assertRaises(AliasCycleError) as ctx:
            self.graph.ensure_graph_loaded(self_loop)
        self.assertEqual(ctx.exception.cycle_path, ("EtOH", "EtOH"))

    def test_trap54_cache_invalidation_on_lexicon_version_change(self) -> None:
        """TRAP-54: Publishing lexicon v2 invalidates v1 expansion cache instead of returning stale hits."""
        first = self.graph.expand_terms(["酒精"], self.v1, config_digest="cfg-a")
        second = self.graph.expand_terms(["酒精"], self.v1, config_digest="cfg-a")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        v2 = _make_snapshot(
            2,
            [
                ("酒精", "变性乙醇", "SYNONYM", 0.95),
                ("变性乙醇", "00064-17-5", "CAS_LINK", 0.98),
            ],
            digest="dig-v2",
        )
        after_upgrade = self.graph.expand_terms(["酒精"], v2, config_digest="cfg-a")
        self.assertFalse(after_upgrade.cache_hit)
        self.assertNotEqual(after_upgrade.cache_key, first.cache_key)
        expanded_names = {h.term for h in after_upgrade.expanded_terms}
        self.assertIn("变性乙醇", expanded_names)
        self.assertNotIn("EtOH", expanded_names)
        self.assertGreaterEqual(self.graph.get_cache_stats().invalidations, 1)

    def test_trap54_cache_invalidation_on_hyperparameter_change(self) -> None:
        """TRAP-54: Changing hop_decay_base or max_hops forces cache key change and recomputation."""
        before = self.graph.expand_terms(["酒精"], self.v1, config_digest="cfg-a")
        self.graph.update_parameters(max_hops=1, hop_decay_base=0.70)
        after = self.graph.expand_terms(["酒精"], self.v1, config_digest="cfg-a")
        self.assertFalse(after.cache_hit)
        self.assertNotEqual(before.cache_key, after.cache_key)
        self.assertNotIn("00064-17-5", after.expanded_cas)

    def test_invalid_decay_parameter_rejected(self) -> None:
        """Out-of-bounds hop_decay_base raises ValueError."""
        with self.assertRaises(ValueError):
            self.graph.update_parameters(hop_decay_base=1.5)


if __name__ == "__main__":
    unittest.main()
