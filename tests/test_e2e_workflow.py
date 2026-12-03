"""End-to-end pipeline, HTTP API, persistence, and CLI workflow tests for lab_reagent_synonym."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from lab_reagent_synonym.cli import main as cli_main
from lab_reagent_synonym.http_api import ReagentApiServer
from lab_reagent_synonym.pipeline import ReagentSearchPipeline
from lab_reagent_synonym.settings import load_runtime_settings


class TestReagentEndToEndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.db_path = self.data_dir / "reagent.sqlite"
        self.settings = load_runtime_settings(data_dir=self.data_dir, db_path=self.db_path)
        self.pipeline = ReagentSearchPipeline(self.settings)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_synonym_search_version_upgrade_and_reload(self) -> None:
        """Full workflow: v1 search -> publish v2 -> cache invalidation -> journal reload after restart."""
        r1 = self.pipeline.search_requisition(
            query_text="申领 酒精（分析纯） 500mL",
            applicant_id="U-CHEM-01",
            applicant_role="L2_LAB_STAFF",
        )
        self.assertFalse(r1.ood_rejected)
        self.assertEqual(r1.top_sku, "000108")
        self.assertEqual(r1.lexicon_version, 1)

        v1_snap = self.pipeline.lexicon.get_revision(1)
        assert v1_snap is not None
        new_entries = [e.to_dict() for e in v1_snap.edges] + [
            {"source": "万能清洗剂", "target": "EtOH", "relation": "SYNONYM", "weight": 0.94}
        ]
        v2 = self.pipeline.publish_lexicon_revision(
            expected_version=1,
            author="chief_admin",
            note="add local lab nickname",
            raw_entries=new_entries,
        )
        self.assertEqual(v2.version, 2)

        r2 = self.pipeline.search_requisition(
            query_text="万能清洗剂 AR 500mL",
            applicant_id="U-CHEM-02",
            applicant_role="L2_LAB_STAFF",
        )
        self.assertEqual(r2.lexicon_version, 2)
        self.assertEqual(r2.top_sku, "000108")
        self.assertNotEqual(r2.cache_key, r1.cache_key)

        # Simulate process restart with new pipeline instance pointing to same SQLite WAL db
        restarted = ReagentSearchPipeline(self.settings)
        self.assertEqual(restarted.lexicon.current_version, 2)
        fetched = restarted.journal.get_record(r2.journal_id)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.top_sku, "000108")

    def test_e2e_http_api_routes_search_conflict_and_cycle_rejection(self) -> None:
        """HTTP server handles /healthz, /routes, /search, 409 stale revision, and 422 alias cycle."""
        server = ReagentApiServer(("127.0.0.1", 0), self.pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["journal_mode"], "wal")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 8)

            req_payload = json.dumps(
                {
                    "query_text": "🧪 Ｈ₂ＳＯ₄ 优级纯 07664-93-9",
                    "applicant_id": "U-PI-1",
                    "applicant_role": "L3_PI",
                    "requested_volume_ml": 500,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/requisitions/search",
                data=req_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["top_sku"], "000304")
                self.assertFalse(body["ood_rejected"])

            # Stale expected_version -> 409 Conflict
            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/lexicon/publish",
                data=json.dumps(
                    {
                        "expected_version": 0,
                        "author": "bad",
                        "note": "stale",
                        "entries": [{"source": "A", "target": "B", "relation": "SYNONYM", "weight": 0.9}],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_stale:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(err_stale.exception.code, 409)

            # Cyclic alias graph -> 422 Unprocessable Entity
            cyc_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/lexicon/publish",
                data=json.dumps(
                    {
                        "expected_version": 1,
                        "author": "bad",
                        "note": "cycle",
                        "entries": [
                            {"source": "X", "target": "Y", "relation": "SYNONYM", "weight": 0.9},
                            {"source": "Y", "target": "X", "relation": "SYNONYM", "weight": 0.9},
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_cyc:
                urllib.request.urlopen(cyc_req, timeout=3)
            self.assertEqual(err_cyc.exception.code, 422)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_e2e_hazmat_blocking_and_ood_rejection(self) -> None:
        """L1 student requesting highly toxic NaCN is blocked; non-reagent query triggers OOD rejection."""
        toxic = self.pipeline.search_requisition(
            query_text="山奈 NaCN 00143-33-9",
            applicant_id="U-STU-9",
            applicant_role="L1_STUDENT",
            requested_volume_ml=100,
        )
        self.assertTrue(toxic.ood_rejected)
        self.assertEqual(len(toxic.blocked_hazmat), 1)
        self.assertEqual(toxic.blocked_hazmat[0]["sku_code"], "000902")

        ood = self.pipeline.search_requisition(
            query_text="篮球场馆周末灯光预约",
            applicant_id="U-STAFF-9",
            applicant_role="L2_LAB_STAFF",
        )
        self.assertTrue(ood.ood_rejected)
        self.assertEqual(ood.ranked_candidates, [])

    def test_e2e_batch_search_matches_single_search_scores(self) -> None:
        """Pipeline batch_search yields identical ranked SKUs and calibrated scores as single search."""
        queries = [
            {"request_id": "B1", "query_text": "酒精 AR 500mL", "applicant_role": "L2_LAB_STAFF"},
            {"request_id": "B2", "query_text": "色谱纯 甲基氰 ACN", "applicant_role": "L2_LAB_STAFF"},
        ]
        singles = [self.pipeline.search_requisition(**q) for q in queries]
        batched = self.pipeline.search_batch(queries)
        for s_rec, b_rec in zip(singles, batched):
            self.assertEqual(s_rec.top_sku, b_rec.top_sku)
            self.assertEqual(s_rec.ranked_candidates, b_rec.ranked_candidates)

    def test_e2e_cli_dirty_demo_and_snapshot_command(self) -> None:
        """CLI demo-dirty and inspect-journal --export-snapshot exit cleanly with code 0."""
        code_dirty = cli_main(
            ["--db-path", str(self.db_path), "--data-dir", str(self.data_dir), "demo-dirty"]
        )
        self.assertEqual(code_dirty, 0)
        code_inspect = cli_main(
            [
                "--db-path",
                str(self.db_path),
                "--data-dir",
                str(self.data_dir),
                "inspect-journal",
                "--export-snapshot",
            ]
        )
        self.assertEqual(code_inspect, 0)
        self.assertTrue((self.data_dir / "snapshots" / "requisition_journal_snapshot.json").is_file())


if __name__ == "__main__":
    unittest.main()
