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

                CREATE INDEX IF NOT EXISTS idx_lexicon_edges_ver
                    ON lexicon_edges(version);
                CREATE INDEX IF NOT EXISTS idx_catalog_cas
                    ON reagent_catalog(cas_number);
                CREATE INDEX IF NOT EXISTS idx_journal_created
                    ON requisition_journal(created_at DESC);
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
