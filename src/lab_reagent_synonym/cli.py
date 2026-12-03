"""Command-line interface for laboratory reagent synonym search and administration."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .http_api import serve_forever
from .pipeline import ReagentSearchPipeline
from .purity_alias_graph import AliasCycleError
from .reagent_lexicon import StaleLexiconRevisionError
from .review_calibration import (
    CalibrationVersionConflictError,
    ConcurrentCalibrationError,
    ReviewConflictError,
    ReviewNotFoundError,
)
from .settings import load_runtime_settings


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lab-reagent-synonym",
        description="Chemical reagent synonym expansion, purity grading, and hazmat-aware search CLI",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL database path")
    parser.add_argument("--data-dir", default=None, help="Override runtime data directory")
    parser.add_argument("--config-dir", default=None, help="Override JSON config directory")

    sub = parser.add_subparsers(dest="command", required=True)

    serve_cmd = sub.add_parser("serve", help="Run HTTP JSON API server")
    serve_cmd.add_argument("--host", default=None, help="Bind host")
    serve_cmd.add_argument("--port", type=int, default=None, help="Bind port")

    search_cmd = sub.add_parser("search", help="Run a single reagent requisition search")
    search_cmd.add_argument("--query", required=True, help="Reagent query string")
    search_cmd.add_argument("--applicant-id", default="U-ADMIN-001")
    search_cmd.add_argument("--role", default="L2_LAB_STAFF")
    search_cmd.add_argument("--volume-ml", type=int, default=None)
    search_cmd.add_argument("--grade", default="")
    search_cmd.add_argument("--request-id", default="")

    batch_cmd = sub.add_parser("batch-search", help="Run batch queries from a JSON file")
    batch_cmd.add_argument("--input-file", required=True, help="JSON file containing query list")

    pub_cmd = sub.add_parser("publish-lexicon", help="Publish new lexicon revision from JSON")
    pub_cmd.add_argument("--expected-version", type=int, required=True)
    pub_cmd.add_argument("--author", default="cli_admin")
    pub_cmd.add_argument("--note", default="CLI lexicon revision")
    pub_cmd.add_argument("--entries-file", required=True)

    sub.add_parser("demo-dirty", help="Demonstrate dirty input, cycle rejection, OOD and hazmat blocks")

    inspect_cmd = sub.add_parser("inspect-journal", help="Inspect persisted journal or export snapshot")
    inspect_cmd.add_argument("--journal-id", default=None)
    inspect_cmd.add_argument("--limit", type=int, default=10)
    inspect_cmd.add_argument("--export-snapshot", action="store_true")

    review_cmd = sub.add_parser("record-review", help="Record warehouse verdict for a journaled candidate")
    review_cmd.add_argument("--journal-id", required=True)
    review_cmd.add_argument("--sku-code", required=True)
    review_cmd.add_argument("--verdict", required=True, choices=["CONFIRMED", "REJECTED"])
    review_cmd.add_argument("--reviewer", default="warehouse")
    review_cmd.add_argument("--note", default="")

    withdraw_cmd = sub.add_parser("withdraw-review", help="Withdraw a review sample from future fits")
    withdraw_cmd.add_argument("--review-id", required=True)
    withdraw_cmd.add_argument("--reason", default="")

    list_reviews_cmd = sub.add_parser("list-reviews", help="List review samples by status")
    list_reviews_cmd.add_argument("--status", default=None, choices=["ACTIVE", "WITHDRAWN"])

    fit_cmd = sub.add_parser("fit-calibration", help="Fit and publish a calibration version")
    fit_cmd.add_argument("--author", default="calibration_service")
    fit_cmd.add_argument("--note", default="")
    fit_cmd.add_argument("--preview-only", action="store_true", help="Compute fit without publishing")

    replay_cmd = sub.add_parser("replay-journal", help="Replay recorded scores and calibration version")
    replay_cmd.add_argument("--journal-id", required=True)

    return parser


def _run_dirty_demo(pipeline: ReagentSearchPipeline) -> dict[str, object]:
    dirty_path = pipeline.settings.sample_data_dir / "dirty_edge_cases.json"
    fixture = json.loads(dirty_path.read_text(encoding="utf-8"))
    query_outcomes = []
    for case_item in fixture.get("queries", []):
        rec = pipeline.search_requisition(
            query_text=str(case_item["query_text"]),
            applicant_id=f"DEMO-{case_item['case']}",
            applicant_role=str(case_item["applicant_role"]),
            requested_volume_ml=int(case_item["requested_volume_ml"]),
            required_grade=str(case_item.get("required_grade", "")),
            request_id=f"DEMO-{case_item['case']}",
        )
        query_outcomes.append(
            {
                "case": case_item["case"],
                "journal_id": rec.journal_id,
                "ood_rejected": rec.ood_rejected,
                "ood_reason": rec.ood_reason,
                "top_sku": rec.top_sku,
                "blocked_hazmat": rec.blocked_hazmat,
                "token_offsets": rec.token_offsets[:5],
            }
        )

    cycle_report: dict[str, object] = {"detected": False}
    try:
        pipeline.publish_lexicon_revision(
            expected_version=pipeline.lexicon.current_version,
            author="dirty_demo",
            note="Attempt cyclic alias upload",
            raw_entries=fixture.get("cyclic_alias_edges", []),
        )
    except AliasCycleError as exc:
        cycle_report = {"detected": True, "cycle_path": list(exc.cycle_path)}

    stale_report: dict[str, object] = {"rejected": False}
    try:
        pipeline.publish_lexicon_revision(
            expected_version=0,
            author="dirty_demo",
            note="Stale version write attempt",
            raw_entries=[{"source": "醇", "target": "EtOH", "relation": "SYNONYM", "weight": 0.9}],
        )
    except StaleLexiconRevisionError as exc:
        stale_report = {
            "rejected": True,
            "expected_version": exc.expected_version,
            "current_version": exc.current_version,
        }

    return {
        "status": pipeline.status_overview(),
        "dirty_query_outcomes": query_outcomes,
        "cycle_guard": cycle_report,
        "optimistic_lock_guard": stale_report,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    settings = load_runtime_settings(
        config_dir=args.config_dir,
        db_path=args.db_path,
        data_dir=args.data_dir,
    )
    pipeline = ReagentSearchPipeline(settings)

    if args.command == "serve":
        host = args.host or settings.http_host
        port = args.port or settings.http_port
        serve_forever(host, port, pipeline)
        return 0

    if args.command == "search":
        record = pipeline.search_requisition(
            query_text=args.query,
            applicant_id=args.applicant_id,
            applicant_role=args.role,
            requested_volume_ml=args.volume_ml,
            required_grade=args.grade,
            request_id=args.request_id,
        )
        _print_json(record.to_dict())
        return 0

    if args.command == "batch-search":
        raw_items = json.loads(Path(args.input_file).read_text(encoding="utf-8"))
        records = pipeline.search_batch(raw_items)
        _print_json({"count": len(records), "results": [rec.to_dict() for rec in records]})
        return 0

    if args.command == "publish-lexicon":
        raw_data = json.loads(Path(args.entries_file).read_text(encoding="utf-8"))
        entries = raw_data["entries"] if isinstance(raw_data, dict) else raw_data
        snap = pipeline.publish_lexicon_revision(
            expected_version=args.expected_version,
            author=args.author,
            note=args.note,
            raw_entries=entries,
        )
        _print_json(snap.to_dict())
        return 0

    if args.command == "demo-dirty":
        _print_json(_run_dirty_demo(pipeline))
        return 0

    if args.command == "inspect-journal":
        if args.journal_id:
            rec = pipeline.journal.get_record(args.journal_id)
            if rec is None:
                _print_json({"error": "journal_not_found", "journal_id": args.journal_id})
                return 1
            _print_json(rec.to_dict())
            return 0
        result: dict[str, object] = {
            "status": pipeline.status_overview(),
            "recent_records": pipeline.journal.list_recent(limit=args.limit),
        }
        if args.export_snapshot:
            result["snapshot"] = pipeline.journal.export_atomic_snapshot().to_dict()
        _print_json(result)
        return 0

    if args.command == "record-review":
        try:
            result = pipeline.record_warehouse_review(
                journal_id=args.journal_id,
                sku_code=args.sku_code,
                verdict=args.verdict,
                reviewer=args.reviewer,
                note=args.note,
            )
        except KeyError as exc:
            _print_json({"error": "journal_not_found", "detail": str(exc)})
            return 1
        except ReviewConflictError as exc:
            _print_json({"error": "review_verdict_conflict", "detail": str(exc)})
            return 2
        _print_json(result.to_dict())
        return 0

    if args.command == "withdraw-review":
        try:
            sample = pipeline.withdraw_warehouse_review(args.review_id, reason=args.reason)
        except ReviewNotFoundError as exc:
            _print_json({"error": "review_not_found", "detail": str(exc)})
            return 1
        _print_json(sample)
        return 0

    if args.command == "list-reviews":
        samples = pipeline.reviews.list_samples(args.status)
        _print_json({"count": len(samples), "samples": [item.to_dict() for item in samples]})
        return 0

    if args.command == "fit-calibration":
        if args.preview_only:
            _print_json(pipeline.compute_calibration_fit(author=args.author, note=args.note))
            return 0
        try:
            version = pipeline.reviews.fit_and_publish(author=args.author, note=args.note)
        except (ConcurrentCalibrationError, CalibrationVersionConflictError) as exc:
            _print_json({"error": "concurrent_calibration", "detail": str(exc)})
            return 2
        _print_json(version.to_dict())
        return 0

    if args.command == "replay-journal":
        try:
            _print_json(pipeline.replay_journaled_query(args.journal_id))
        except KeyError as exc:
            _print_json({"error": "journal_not_found", "detail": str(exc)})
            return 1
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
