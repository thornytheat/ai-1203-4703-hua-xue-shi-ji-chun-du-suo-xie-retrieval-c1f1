"""SQLite WAL persistence layer and atomic JSON snapshot writer for lab_reagent_synonym."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class OptimisticConcurrencyError(RuntimeError):
    """Raised when an update attempts to overwrite a newer persisted revision."""

    def __init__(self, expected_version: int, actual_version: int, resource: str) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.resource = resource
        super().__init__(
            f"Stale revision on {resource}: expected v{expected_version}, actual v{actual_version}"
        )


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def write_json_atomically(target_path: Path, payload: dict[str, Any]) -> Path:
    """Persist JSON snapshot via temp file + fsync + os.replace to prevent torn reads."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}_",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


class ReagentSQLiteStore:
    """Thread-safe SQLite WAL repository storing lexicon versions, catalog, and journal."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Acquire write lock and run an atomic IMMEDIATE SQLite transaction."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        """Open a short-lived read connection under WAL snapshot semantics."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lexicon_revisions (
                    version INTEGER PRIMARY KEY,
                    author TEXT NOT NULL,
                    note TEXT NOT NULL,
                    policy_hash TEXT NOT NULL,
                    entries_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lexicon_edges (
                    version INTEGER NOT NULL,
                    source_term TEXT NOT NULL,
                    target_term TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    weight REAL NOT NULL,
                    PRIMARY KEY (version, source_term, target_term, relation),
                    FOREIGN KEY (version) REFERENCES lexicon_revisions(version) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS reagent_catalog (
                    sku_code TEXT PRIMARY KEY,
                    cas_number TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    english_name TEXT NOT NULL,
                    formula TEXT NOT NULL,
                    purity_grade TEXT NOT NULL,
                    purity_pct REAL NOT NULL,
                    hazmat_tier TEXT NOT NULL,
                    pack_volume_ml INTEGER NOT NULL,
                    stock_bottles INTEGER NOT NULL,
                    aliases_json TEXT NOT NULL,
                    historical_pos INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS requisition_journal (
                    journal_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    applicant_id TEXT NOT NULL,
                    applicant_role TEXT NOT NULL,
                    raw_query TEXT NOT NULL,
                    lexicon_version INTEGER NOT NULL,
                    policy_hash TEXT NOT NULL,
                    config_digest TEXT NOT NULL,
                    ood_rejected INTEGER NOT NULL,
                    top_sku TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS review_samples (
                    review_id TEXT PRIMARY KEY,
                    journal_id TEXT NOT NULL,
                    sku_code TEXT NOT NULL,
                    cas_number TEXT NOT NULL,
                    hazmat_tier TEXT NOT NULL,
                    purity_grade TEXT NOT NULL,
                    raw_logit REAL NOT NULL,
                    verdict TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    sample_revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    withdrawn_at TEXT NOT NULL DEFAULT '',
                    withdrawn_revision INTEGER NOT NULL DEFAULT 0,
                    withdraw_reason TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calibration_versions (
                    version INTEGER PRIMARY KEY,
                    sample_revision INTEGER NOT NULL,
                    sample_count INTEGER NOT NULL,
                    author TEXT NOT NULL,
                    note TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    superseded INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calibration_ledger (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    sample_revision INTEGER NOT NULL DEFAULT 0,
                    active_version INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_lexicon_edges_ver
                    ON lexicon_edges(version);
                CREATE INDEX IF NOT EXISTS idx_catalog_cas
                    ON reagent_catalog(cas_number);
                CREATE INDEX IF NOT EXISTS idx_journal_created
                    ON requisition_journal(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_review_samples_journal
                    ON review_samples(journal_id, sku_code);
                CREATE INDEX IF NOT EXISTS idx_review_samples_status
                    ON review_samples(status);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_review_samples_active_candidate
                    ON review_samples(journal_id, sku_code) WHERE status = 'ACTIVE';

                INSERT OR IGNORE INTO calibration_ledger (id, sample_revision, active_version)
                    VALUES (1, 0, 0);
                """
                )
            finally:
                conn.close()

    def get_journal_mode(self) -> str:
        with self.readonly() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def get_active_lexicon_version(self) -> int:
        with self.readonly() as conn:
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS ver FROM lexicon_revisions;").fetchone()
            return int(row["ver"]) if row else 0

    def insert_lexicon_revision(
        self,
        expected_version: int,
        author: str,
        note: str,
        policy_hash: str,
        entries_digest: str,
        edges: list[tuple[str, str, str, float]],
    ) -> dict[str, Any]:
        """Atomically publish next lexicon revision with optimistic lock verification."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS current_ver FROM lexicon_revisions;"
            ).fetchone()
            actual_version = int(row["current_ver"]) if row else 0
            if actual_version != expected_version:
                raise OptimisticConcurrencyError(
                    expected_version=expected_version,
                    actual_version=actual_version,
                    resource="lexicon_revisions",
                )
            next_version = actual_version + 1
            created_at = utc_now_iso()
            conn.execute(
                """
                INSERT INTO lexicon_revisions (version, author, note, policy_hash, entries_digest, created_at)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (next_version, author, note, policy_hash, entries_digest, created_at),
            )
            conn.executemany(
                """
                INSERT INTO lexicon_edges (version, source_term, target_term, relation, weight)
                VALUES (?, ?, ?, ?, ?);
                """,
                [(next_version, src, dst, rel, float(wt)) for src, dst, rel, wt in edges],
            )
            return {
                "version": next_version,
                "author": author,
                "note": note,
                "policy_hash": policy_hash,
                "entries_digest": entries_digest,
                "edge_count": len(edges),
                "created_at": created_at,
            }

    def fetch_lexicon_revision(self, version: int | None = None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        with self.readonly() as conn:
            if version is None:
                rev_row = conn.execute(
                    "SELECT * FROM lexicon_revisions ORDER BY version DESC LIMIT 1;"
                ).fetchone()
            else:
                rev_row = conn.execute(
                    "SELECT * FROM lexicon_revisions WHERE version = ?;",
                    (version,),
                ).fetchone()
            if rev_row is None:
                return None, []
            ver_num = int(rev_row["version"])
            edge_rows = conn.execute(
                """
                SELECT source_term, target_term, relation, weight
                FROM lexicon_edges
                WHERE version = ?
                ORDER BY source_term ASC, target_term ASC, relation ASC;
                """,
                (ver_num,),
            ).fetchall()
            return dict(rev_row), [dict(item) for item in edge_rows]

    def list_lexicon_revisions(self) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                """
                SELECT r.version, r.author, r.note, r.policy_hash, r.entries_digest, r.created_at,
                       COUNT(e.source_term) AS edge_count
                FROM lexicon_revisions r
                LEFT JOIN lexicon_edges e ON e.version = r.version
                GROUP BY r.version
                ORDER BY r.version DESC;
                """
            ).fetchall()
            return [dict(item) for item in rows]

    def upsert_catalog_items(self, items: list[dict[str, Any]]) -> int:
        with self.transaction() as conn:
            rows = [
                (
                    str(item["sku_code"]),
                    str(item["cas_number"]),
                    str(item["canonical_name"]),
                    str(item["english_name"]),
                    str(item["formula"]),
                    str(item["purity_grade"]),
                    float(item["purity_pct"]),
                    str(item["hazmat_tier"]),
                    int(item["pack_volume_ml"]),
                    int(item["stock_bottles"]),
                    json.dumps(list(item.get("aliases", [])), ensure_ascii=False),
                    int(item.get("historical_pos", 1)),
                )
                for item in items
            ]
            conn.executemany(
                """
                INSERT INTO reagent_catalog (
                    sku_code, cas_number, canonical_name, english_name, formula,
                    purity_grade, purity_pct, hazmat_tier, pack_volume_ml,
                    stock_bottles, aliases_json, historical_pos
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_code) DO UPDATE SET
                    cas_number=excluded.cas_number,
                    canonical_name=excluded.canonical_name,
                    english_name=excluded.english_name,
                    formula=excluded.formula,
                    purity_grade=excluded.purity_grade,
                    purity_pct=excluded.purity_pct,
                    hazmat_tier=excluded.hazmat_tier,
                    pack_volume_ml=excluded.pack_volume_ml,
                    stock_bottles=excluded.stock_bottles,
                    aliases_json=excluded.aliases_json,
                    historical_pos=excluded.historical_pos;
                """,
                rows,
            )
            return len(rows)

    def list_catalog_items(self) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM reagent_catalog ORDER BY sku_code ASC;"
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                entry = dict(row)
                entry["aliases"] = json.loads(entry.pop("aliases_json"))
                result.append(entry)
            return result

    def save_journal_entry(self, entry: dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO requisition_journal (
                    journal_id, request_id, applicant_id, applicant_role, raw_query,
                    lexicon_version, policy_hash, config_digest, ood_rejected,
                    top_sku, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    entry["journal_id"],
                    entry["request_id"],
                    entry["applicant_id"],
                    entry["applicant_role"],
                    entry["raw_query"],
                    int(entry["lexicon_version"]),
                    entry["policy_hash"],
                    entry["config_digest"],
                    1 if entry["ood_rejected"] else 0,
                    entry["top_sku"],
                    json.dumps(entry["payload"], ensure_ascii=False),
                    entry["created_at"],
                ),
            )

    def fetch_journal_entry(self, journal_id: str) -> dict[str, Any] | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM requisition_journal WHERE journal_id = ?;",
                (journal_id,),
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            record["ood_rejected"] = bool(record["ood_rejected"])
            record["payload"] = json.loads(record.pop("payload_json"))
            return record

    def list_journal_entries(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM requisition_journal ORDER BY created_at DESC, journal_id DESC LIMIT ?;",
                (max(1, int(limit)),),
            ).fetchall()
            records: list[dict[str, Any]] = []
            for row in rows:
                record = dict(row)
                record["ood_rejected"] = bool(record["ood_rejected"])
                record["payload"] = json.loads(record.pop("payload_json"))
                records.append(record)
            return records

    # ------------------------------------------------------------------
    # Warehouse review sample ledger + versioned calibration persistence
    # ------------------------------------------------------------------

    def get_calibration_ledger(self, conn: sqlite3.Connection | None = None) -> dict[str, int]:
        """Read the sample ledger revision and active calibration version.

        The ledger row is monotonic: ``sample_revision`` bumps on every accepted
        review or withdrawal, forcing in-flight fits to notice concurrent edits.
        """
        if conn is not None:
            row = conn.execute(
                "SELECT sample_revision, active_version FROM calibration_ledger WHERE id = 1;"
            ).fetchone()
            return {
                "sample_revision": int(row["sample_revision"]) if row else 0,
                "active_version": int(row["active_version"]) if row else 0,
            }
        with self.readonly() as ro:
            return self.get_calibration_ledger(ro)

    def list_review_samples(
        self,
        status: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return review sample payloads, optionally filtered by ACTIVE/WITHDRAWN status."""
        def _query(cursor: sqlite3.Connection) -> list[dict[str, Any]]:
            if status is None:
                rows = cursor.execute(
                    "SELECT payload_json FROM review_samples ORDER BY created_at ASC, review_id ASC;"
                ).fetchall()
            else:
                rows = cursor.execute(
                    "SELECT payload_json FROM review_samples WHERE status = ?"
                    " ORDER BY created_at ASC, review_id ASC;",
                    (status,),
                ).fetchall()
            return [json.loads(row["payload_json"]) for row in rows]

        if conn is not None:
            return _query(conn)
        with self.readonly() as ro:
            return _query(ro)

    def get_review_sample_by_candidate(
        self,
        journal_id: str,
        sku_code: str,
    ) -> dict[str, Any] | None:
        """Fetch the active review for a (journal query, candidate SKU) pair, if any."""
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT payload_json FROM review_samples"
                " WHERE journal_id = ? AND sku_code = ? AND status = 'ACTIVE';",
                (journal_id, sku_code),
            ).fetchone()
            return json.loads(row["payload_json"]) if row else None

    def get_review_sample(self, review_id: str) -> dict[str, Any] | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT payload_json FROM review_samples WHERE review_id = ?;",
                (review_id,),
            ).fetchone()
            return json.loads(row["payload_json"]) if row else None

    def insert_review_sample(self, payload: dict[str, Any]) -> int:
        """Persist a review sample and bump the ledger revision atomically."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO review_samples (
                    review_id, journal_id, sku_code, cas_number, hazmat_tier,
                    purity_grade, raw_logit, verdict, reviewer, note, status,
                    sample_revision, created_at, withdrawn_at, withdrawn_revision,
                    withdraw_reason, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    payload["review_id"],
                    payload["journal_id"],
                    payload["sku_code"],
                    payload["cas_number"],
                    payload["hazmat_tier"],
                    payload["purity_grade"],
                    float(payload["raw_logit"]),
                    payload["verdict"],
                    payload["reviewer"],
                    payload.get("note", ""),
                    payload["status"],
                    int(payload["sample_revision"]),
                    payload["created_at"],
                    payload.get("withdrawn_at", ""),
                    int(payload.get("withdrawn_revision") or 0),
                    payload.get("withdraw_reason", ""),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            lead = conn.execute(
                "UPDATE calibration_ledger SET sample_revision = sample_revision + 1 WHERE id = 1;"
            )
            if lead.rowcount == 0:
                conn.execute(
                    "INSERT INTO calibration_ledger (id, sample_revision, active_version) VALUES (1, 1, 0);"
                )
            row = conn.execute(
                "SELECT sample_revision FROM calibration_ledger WHERE id = 1;"
            ).fetchone()
            return int(row["sample_revision"])

    def withdraw_review_sample(
        self,
        review_id: str,
        withdrawn_at: str,
        reason: str,
        expected_status: str = "ACTIVE",
    ) -> int | None:
        """Mark an active review WITHDRAWN and bump the ledger revision.

        Returns the new ledger revision, or ``None`` when no matching active
        sample was found (already withdrawn or unknown).
        """
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT review_id FROM review_samples WHERE review_id = ? AND status = ?;",
                (review_id, expected_status),
            ).fetchone()
            if row is None:
                return None
            current = conn.execute(
                "SELECT sample_revision FROM calibration_ledger WHERE id = 1;"
            ).fetchone()
            next_rev = (int(current["sample_revision"]) if current else 0) + 1
            conn.execute(
                """
                UPDATE review_samples
                SET status = 'WITHDRAWN', withdrawn_at = ?, withdrawn_revision = ?,
                    withdraw_reason = ?, payload_json = json_set(payload_json,
                        '$.status', 'WITHDRAWN', '$.withdrawn_at', ?,
                        '$.withdrawn_revision', ?, '$.withdraw_reason', ?)
                WHERE review_id = ?;
                """,
                (
                    withdrawn_at,
                    next_rev,
                    reason,
                    withdrawn_at,
                    next_rev,
                    reason,
                    review_id,
                ),
            )
            conn.execute(
                "UPDATE calibration_ledger SET sample_revision = ? WHERE id = 1;",
                (next_rev,),
            )
            # Any published calibration computed against a sample set that no longer
            # exists must stop serving new queries. It stays readable for replay.
            conn.execute(
                "UPDATE calibration_versions SET superseded = 1 WHERE superseded = 0;"
            )
            return next_rev

    def set_active_calibration_version(
        self,
        expected_version: int,
        next_version: int,
    ) -> bool:
        """Advance the active calibration pointer only from the expected version."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT active_version FROM calibration_ledger WHERE id = 1;"
            ).fetchone()
            actual = int(row["active_version"]) if row else 0
            if actual != expected_version:
                return False
            conn.execute(
                "UPDATE calibration_ledger SET active_version = ? WHERE id = 1;",
                (next_version,),
            )
            return True

    def insert_calibration_version(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Atomically insert a calibration version, verify sample revision, and advance the pointer."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT sample_revision, active_version FROM calibration_ledger WHERE id = 1;"
            ).fetchone()
            sample_revision = int(row["sample_revision"]) if row else 0
            active_version = int(row["active_version"]) if row else 0

            base_sample_revision = int(payload["base_sample_revision"])
            if sample_revision != base_sample_revision:
                return {
                    "stale": True,
                    "sample_revision": sample_revision,
                    "active_version": active_version,
                }
            expected_version = int(payload["expected_active_version"])
            if active_version != expected_version:
                return {
                    "stale": False,
                    "version_conflict": True,
                    "sample_revision": sample_revision,
                    "active_version": active_version,
                }

            next_version = active_version + 1
            stored = dict(payload["version"])
            stored["version"] = next_version
            conn.execute(
                """
                INSERT INTO calibration_versions (
                    version, sample_revision, sample_count, author, note, digest,
                    created_at, superseded, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?);
                """,
                (
                    next_version,
                    int(payload["base_sample_revision"]),
                    int(stored["sample_count"]),
                    str(stored["author"]),
                    str(stored["note"]),
                    str(stored["digest"]),
                    str(stored["created_at"]),
                    json.dumps(stored, ensure_ascii=False),
                ),
            )
            conn.execute(
                "UPDATE calibration_ledger SET active_version = ? WHERE id = 1;",
                (next_version,),
            )
            return {"stale": False, "version_conflict": False, "version": stored}

    def fetch_calibration_version(self, version: int | None = None) -> dict[str, Any] | None:
        """Fetch a calibration version payload.

        ``None`` selects the active version only if it has not been superseded by a
        subsequent withdrawal (superseded versions stay readable for journal replay).
        """
        with self.readonly() as conn:
            if version is None:
                row = conn.execute(
                    "SELECT payload_json FROM calibration_versions cv"
                    " WHERE cv.version = (SELECT active_version FROM calibration_ledger WHERE id = 1)"
                    " AND cv.superseded = 0;"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT payload_json FROM calibration_versions WHERE version = ?;",
                    (version,),
                ).fetchone()
            return json.loads(row["payload_json"]) if row else None

    def is_calibration_superseded(self, version: int) -> bool:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT superseded FROM calibration_versions WHERE version = ?;",
                (version,),
            ).fetchone()
            return bool(row["superseded"]) if row else False
