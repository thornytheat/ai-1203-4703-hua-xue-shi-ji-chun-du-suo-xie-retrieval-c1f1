"""Standard-library ThreadingHTTPServer REST API for lab_reagent_synonym."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .pipeline import ReagentSearchPipeline
from .purity_alias_graph import AliasCycleError
from .reagent_lexicon import StaleLexiconRevisionError
from .review_calibration import (
    CalibrationVersionConflictError,
    ConcurrentCalibrationError,
    ReviewCalibrationError,
    ReviewConflictError,
    ReviewNotFoundError,
)

REGISTERED_ROUTES = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL status probe"},
    {"method": "GET", "path": "/routes", "summary": "List available API endpoints"},
    {"method": "GET", "path": "/api/v1/lexicon/versions", "summary": "List persisted lexicon revisions"},
    {"method": "POST", "path": "/api/v1/lexicon/publish", "summary": "Publish lexicon revision with optimistic lock"},
    {"method": "POST", "path": "/api/v1/aliases/expand", "summary": "Normalize query and trace synonym graph expansion"},
    {"method": "POST", "path": "/api/v1/requisitions/search", "summary": "Run full reagent requisition search"},
    {"method": "POST", "path": "/api/v1/requisitions/batch", "summary": "Run batch-invariant requisition search"},
    {"method": "GET", "path": "/api/v1/requisitions/journal", "summary": "List recent requisition audit records"},
    {"method": "GET", "path": "/api/v1/requisitions/journal/<id>", "summary": "Fetch specific audit record by journal_id"},
    {"method": "GET", "path": "/api/v1/requisitions/journal/<id>/replay", "summary": "Replay recorded scores and calibration version"},
    {"method": "POST", "path": "/api/v1/requisitions/snapshot", "summary": "Export atomic JSON journal snapshot"},
    {"method": "GET", "path": "/api/v1/reviews", "summary": "List warehouse review samples (active or withdrawn)"},
    {"method": "POST", "path": "/api/v1/reviews", "summary": "Record idempotent warehouse verdict for a journaled candidate"},
    {"method": "POST", "path": "/api/v1/reviews/<id>/withdraw", "summary": "Withdraw a review sample from future calibration"},
    {"method": "GET", "path": "/api/v1/calibration/versions", "summary": "Show active calibration version and scope fit"},
    {"method": "POST", "path": "/api/v1/calibration/fit", "summary": "Fit and publish calibration version from remaining samples"},
)


class ReagentApiServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a shared ReagentSearchPipeline instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: ReagentSearchPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, ReagentRequestHandler)


class ReagentRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler for chemical reagent synonym search endpoints."""

    server: ReagentApiServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _write_json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/healthz":
            self._write_json(HTTPStatus.OK, {"status": "ok", **self.server.pipeline.status_overview()})
            return

        if path == "/routes":
            self._write_json(HTTPStatus.OK, {"routes": list(REGISTERED_ROUTES)})
            return

        if path == "/api/v1/lexicon/versions":
            revisions = self.server.pipeline.lexicon.list_revisions()
            self._write_json(
                HTTPStatus.OK,
                {
                    "active_version": self.server.pipeline.lexicon.current_version,
                    "revisions": revisions,
                },
            )
            return

        if path == "/api/v1/requisitions/journal":
            limit = int(query.get("limit", ["25"])[0])
            records = self.server.pipeline.journal.list_recent(limit=limit)
            self._write_json(HTTPStatus.OK, {"records": records, "count": len(records)})
            return

        if path == "/api/v1/calibration/versions":
            active = self.server.pipeline.reviews.active_version()
            ledger = self.server.pipeline.store.get_calibration_ledger()
            self._write_json(
                HTTPStatus.OK,
                {
                    "sample_revision": ledger["sample_revision"],
                    "active_version": ledger["active_version"],
                    "active": active.to_dict() if active else None,
                },
            )
            return

        if path == "/api/v1/reviews":
            status = query.get("status", [None])[0]
            samples = self.server.pipeline.reviews.list_samples(status)
            self._write_json(
                HTTPStatus.OK,
                {"count": len(samples), "samples": [sample.to_dict() for sample in samples]},
            )
            return

        prefix = "/api/v1/requisitions/journal/"
        if path.startswith(prefix):
            remainder = path[len(prefix):]
            if remainder.endswith("/replay"):
                journal_id = remainder[: -len("/replay")]
                try:
                    replay = self.server.pipeline.replay_journaled_query(journal_id)
                except KeyError:
                    self._write_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "journal_not_found", "journal_id": journal_id},
                    )
                    return
                self._write_json(HTTPStatus.OK, replay)
                return
            journal_id = remainder
            record = self.server.pipeline.journal.get_record(journal_id)
            if record is None:
                self._write_json(HTTPStatus.NOT_FOUND, {"error": "journal_not_found", "journal_id": journal_id})
                return
            self._write_json(HTTPStatus.OK, record.to_dict())
            return

        self._write_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json", "detail": str(exc)})
            return

        try:
            if path == "/api/v1/lexicon/publish":
                snapshot = self.server.pipeline.publish_lexicon_revision(
                    expected_version=int(body["expected_version"]),
                    author=str(body.get("author", "api_user")),
                    note=str(body.get("note", "API lexicon update")),
                    raw_entries=body.get("entries", []),
                )
                self._write_json(HTTPStatus.CREATED, snapshot.to_dict())
                return

            if path == "/api/v1/aliases/expand":
                raw_query = str(body.get("query_text", ""))
                rev = self.server.pipeline.lexicon.get_revision(version=body.get("lexicon_version"))
                if rev is None:
                    self._write_json(HTTPStatus.CONFLICT, {"error": "no_active_lexicon"})
                    return
                norm = self.server.pipeline.normalizer.normalize_query(raw_query)
                exp = self.server.pipeline.alias_graph.expand_terms(
                    norm.normalized_terms(),
                    snapshot=rev,
                    config_digest=self.server.pipeline.settings.combined_config_digest(),
                )
                self._write_json(
                    HTTPStatus.OK,
                    {"normalization": norm.to_dict(), "expansion": exp.to_dict()},
                )
                return

            if path == "/api/v1/requisitions/search":
                rec = self.server.pipeline.search_requisition(
                    query_text=str(body.get("query_text", "")),
                    applicant_id=str(body.get("applicant_id", "U-API")),
                    applicant_role=str(body.get("applicant_role", "L2_LAB_STAFF")),
                    requested_volume_ml=body.get("requested_volume_ml"),
                    required_grade=str(body.get("required_grade", "")),
                    request_id=str(body.get("request_id", "")),
                    safety_training_valid=bool(body.get("safety_training_valid", True)),
                    top_k=body.get("top_k"),
                    lexicon_version=body.get("lexicon_version"),
                )
                self._write_json(HTTPStatus.OK, rec.to_dict())
                return

            if path == "/api/v1/requisitions/batch":
                items = body.get("queries", [])
                if not isinstance(items, list):
                    raise ValueError("'queries' must be a JSON array")
                records = self.server.pipeline.search_batch(items)
                self._write_json(
                    HTTPStatus.OK,
                    {"count": len(records), "results": [rec.to_dict() for rec in records]},
                )
                return

            if path == "/api/v1/requisitions/snapshot":
                filename = str(body.get("filename", "requisition_journal_snapshot.json"))
                manifest = self.server.pipeline.journal.export_atomic_snapshot(filename=filename)
                self._write_json(HTTPStatus.OK, manifest.to_dict())
                return

            if path == "/api/v1/reviews":
                result = self.server.pipeline.record_warehouse_review(
                    journal_id=str(body["journal_id"]),
                    sku_code=str(body["sku_code"]),
                    verdict=str(body["verdict"]),
                    reviewer=str(body.get("reviewer", "warehouse")),
                    note=str(body.get("note", "")),
                    review_id=str(body.get("review_id", "")),
                )
                self._write_json(HTTPStatus.OK, result.to_dict())
                return

            withdraw_prefix = "/api/v1/reviews/"
            if path.startswith(withdraw_prefix) and path.endswith("/withdraw"):
                review_id = path[len(withdraw_prefix): -len("/withdraw")]
                sample = self.server.pipeline.withdraw_warehouse_review(
                    review_id=review_id,
                    reason=str(body.get("reason", "")),
                )
                self._write_json(HTTPStatus.OK, sample)
                return

            if path == "/api/v1/calibration/fit":
                if "base_sample_revision" in body:
                    version = self.server.pipeline.publish_calibration_fit(
                        base_sample_revision=int(body["base_sample_revision"]),
                        base_active_version=int(body.get("base_active_version", 0)),
                        author=str(body.get("author", "calibration_service")),
                        note=str(body.get("note", "")),
                    )
                    self._write_json(HTTPStatus.CREATED, version.to_dict())
                else:
                    preview = self.server.pipeline.compute_calibration_fit(
                        author=str(body.get("author", "calibration_service")),
                        note=str(body.get("note", "")),
                    )
                    self._write_json(HTTPStatus.OK, preview)
                return

            self._write_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path})
        except StaleLexiconRevisionError as exc:
            self._write_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "stale_lexicon_revision",
                    "expected_version": exc.expected_version,
                    "current_version": exc.current_version,
                    "detail": str(exc),
                },
            )
        except AliasCycleError as exc:
            self._write_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "error": "alias_cycle_detected",
                    "cycle_path": list(exc.cycle_path),
                    "detail": str(exc),
                },
            )
        except ConcurrentCalibrationError as exc:
            self._write_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "stale_calibration_snapshot",
                    "expected_sample_revision": exc.expected_sample_revision,
                    "actual_sample_revision": exc.actual_sample_revision,
                    "detail": str(exc),
                },
            )
        except CalibrationVersionConflictError as exc:
            self._write_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "calibration_version_conflict",
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                    "detail": str(exc),
                },
            )
        except ReviewConflictError as exc:
            self._write_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "review_verdict_conflict",
                    "journal_id": exc.journal_id,
                    "sku_code": exc.sku_code,
                    "active_verdict": exc.active_verdict,
                    "new_verdict": exc.new_verdict,
                    "detail": str(exc),
                },
            )
        except ReviewNotFoundError as exc:
            self._write_json(
                HTTPStatus.NOT_FOUND,
                {"error": "review_not_found", "review_id": exc.review_id, "detail": str(exc)},
            )
        except ReviewCalibrationError as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "review_calibration_error", "detail": str(exc)})
        except (KeyError, ValueError, TypeError) as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "validation_error", "detail": str(exc)})


def serve_forever(host: str, port: int, pipeline: ReagentSearchPipeline) -> None:
    """Start multi-threaded standard-library HTTP API server until interrupted."""
    server = ReagentApiServer((host, port), pipeline)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
