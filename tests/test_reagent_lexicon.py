"""Unit tests for M2 reagent_lexicon (TRAP-26)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_reagent_synonym.reagent_lexicon import (
    LexiconEdgeRecord,
    LexiconPublishRequest,
    ReagentLexiconService,
    StaleLexiconRevisionError,
)
from lab_reagent_synonym.reagent_store import ReagentSQLiteStore


class TestReagentLexicon(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lexicon.sqlite"
        self.store = ReagentSQLiteStore(self.db_path)
        self.svc = ReagentLexiconService(self.store, default_policy_hash="pol-hash-v1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_edges(self) -> tuple[LexiconEdgeRecord, ...]:
        return (
            LexiconEdgeRecord("酒精", "EtOH", "ABBREV", 0.96),
            LexiconEdgeRecord("EtOH", "00064-17-5", "CAS_LINK", 0.99),
        )

    def test_publish_initial_revision_and_wal_persistence(self) -> None:
        """Publishing v1 succeeds in WAL mode and survives reopening SQLite store."""
        snap = self.svc.publish_revision(
            LexiconPublishRequest(
                expected_version=0,
                author="admin_a",
                note="baseline",
                entries=self._base_edges(),
            )
        )
        self.assertEqual(snap.version, 1)
        self.assertEqual(self.store.get_journal_mode(), "wal")

        reopened = ReagentLexiconService(ReagentSQLiteStore(self.db_path))
        loaded = reopened.get_revision()
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.version, 1)
        self.assertEqual(len(loaded.edges), 2)

    def test_trap26_optimistic_lock_rejects_stale_commit(self) -> None:
        """TRAP-26: Stale expected_version publish is rejected without overwriting newer revision."""
        v1 = self.svc.publish_revision(
            LexiconPublishRequest(0, "admin_a", "v1", self._base_edges())
        )
        self.assertEqual(v1.version, 1)

        v2 = self.svc.publish_revision(
            LexiconPublishRequest(
                1,
                "admin_b",
                "v2",
                self._base_edges() + (LexiconEdgeRecord("木精", "MeOH", "ABBREV", 0.93),),
            )
        )
        self.assertEqual(v2.version, 2)

        with self.assertRaises(StaleLexiconRevisionError) as ctx:
            self.svc.publish_revision(
                LexiconPublishRequest(
                    expected_version=1,
                    author="stale_writer",
                    note="should fail",
                    entries=(LexiconEdgeRecord("陈旧词", "OLD", "SYNONYM", 0.5),),
                )
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.current_version, 2)

        latest = self.svc.get_revision()
        assert latest is not None
        self.assertEqual(latest.version, 2)
        self.assertEqual(len(latest.edges), 3)

    def test_incremental_patch_adds_and_removes_edges(self) -> None:
        """Incremental patch carries forward surviving edges and increments version."""
        self.svc.publish_revision(LexiconPublishRequest(0, "admin", "v1", self._base_edges()))
        v2 = self.svc.publish_incremental_patch(
            expected_version=1,
            author="editor",
            note="replace alias",
            add_entries=[LexiconEdgeRecord("无水酒精", "EtOH", "SYNONYM", 0.95)],
            remove_pairs=[("酒精", "EtOH")],
        )
        self.assertEqual(v2.version, 2)
        pairs = {(e.source, e.target) for e in v2.edges}
        self.assertNotIn(("酒精", "EtOH"), pairs)
        self.assertIn(("无水酒精", "EtOH"), pairs)

    def test_edge_validation_rejects_bad_relation_and_weights(self) -> None:
        """Invalid relation labels or out-of-range weights raise ValueError."""
        with self.assertRaises(ValueError):
            self.svc.publish_revision(
                LexiconPublishRequest(0, "u", "bad", (LexiconEdgeRecord("A", "B", "UNKNOWN", 0.8),))
            )
        with self.assertRaises(ValueError):
            self.svc.publish_revision(
                LexiconPublishRequest(0, "u", "bad_w", (LexiconEdgeRecord("A", "B", "SYNONYM", 1.5),))
            )

    def test_duplicate_edge_keeps_highest_weight(self) -> None:
        """Duplicate (source, target, relation) entries collapse to max weight deterministically."""
        snap = self.svc.publish_revision(
            LexiconPublishRequest(
                0,
                "u",
                "dedup",
                (
                    LexiconEdgeRecord("ACN", "MeCN", "SYNONYM", 0.80),
                    LexiconEdgeRecord("ACN", "MeCN", "SYNONYM", 0.97),
                ),
            )
        )
        self.assertEqual(len(snap.edges), 1)
        self.assertAlmostEqual(snap.edges[0].weight, 0.97)

    def test_list_revisions_returns_descending_history(self) -> None:
        """Revision listing preserves full audit history in descending version order."""
        self.svc.publish_revision(LexiconPublishRequest(0, "u1", "first", self._base_edges()))
        self.svc.publish_revision(LexiconPublishRequest(1, "u2", "second", self._base_edges()))
        revs = self.svc.list_revisions()
        self.assertEqual([r["version"] for r in revs], [2, 1])


if __name__ == "__main__":
    unittest.main()
