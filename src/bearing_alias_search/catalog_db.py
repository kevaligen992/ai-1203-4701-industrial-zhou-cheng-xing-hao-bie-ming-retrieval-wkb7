"""SQLite WAL persistence layer and atomic JSON snapshot helpers for bearing catalog."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS lexicon_families (
        family TEXT PRIMARY KEY,
        active_version_tag TEXT NOT NULL,
        revision_lock INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lexicon_versions (
        version_id INTEGER PRIMARY KEY AUTOINCREMENT,
        family TEXT NOT NULL,
        version_tag TEXT NOT NULL UNIQUE,
        effective_from TEXT NOT NULL,
        effective_to TEXT NOT NULL,
        author TEXT NOT NULL,
        status TEXT NOT NULL,
        conflict_flag TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL,
        revision_lock INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lexicon_entries (
        entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
        version_tag TEXT NOT NULL,
        alias_token TEXT NOT NULL,
        canonical_token TEXT NOT NULL,
        standard TEXT NOT NULL,
        category TEXT NOT NULL,
        UNIQUE(version_tag, alias_token, standard)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bearing_skus (
        sku_id TEXT PRIMARY KEY,
        canonical_code TEXT NOT NULL,
        base_series TEXT NOT NULL,
        standard TEXT NOT NULL,
        brand TEXT NOT NULL,
        bearing_type TEXT NOT NULL,
        bore_mm REAL NOT NULL,
        outer_mm REAL NOT NULL,
        width_mm REAL NOT NULL,
        dynamic_load_kn REAL NOT NULL,
        static_load_kn REAL NOT NULL,
        max_temp_c INTEGER NOT NULL,
        precision_grade TEXT NOT NULL,
        seal TEXT NOT NULL,
        clearance TEXT NOT NULL,
        cage TEXT NOT NULL,
        aliases_json TEXT NOT NULL,
        hist_avg_position INTEGER NOT NULL,
        hist_clicks INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS banned_swap_rules (
        rule_key TEXT PRIMARY KEY,
        source_code TEXT NOT NULL,
        target_code TEXT NOT NULL,
        scene TEXT NOT NULL,
        decision TEXT NOT NULL,
        max_temp_c INTEGER NOT NULL,
        standard TEXT NOT NULL,
        reason TEXT NOT NULL,
        arbitration_note TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE',
        effective_from TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z',
        effective_to TEXT NOT NULL DEFAULT '9999-12-31T23:59:59Z',
        evidence_ref TEXT NOT NULL DEFAULT '',
        issued_at TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z',
        batch_id TEXT NOT NULL DEFAULT 'SEED',
        withdrawn_at TEXT,
        withdrawal_reason TEXT,
        withdrawal_ref TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS banned_swap_conflicts (
        conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_key TEXT NOT NULL,
        kept_standard TEXT NOT NULL,
        kept_decision TEXT NOT NULL,
        dropped_standard TEXT NOT NULL,
        dropped_decision TEXT NOT NULL,
        resolution_reason TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    # Append-only event ledger: once written, a ruling (ISSUED) can never be
    # overwritten by later evidence; only a WITHDRAWN event retires it, and
    # quarantined evidence stays out of the active rule set (TRAP-61/62/63).
    """
    CREATE TABLE IF NOT EXISTS swap_rule_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        rule_key TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        event_time TEXT NOT NULL,
        UNIQUE(batch_id, rule_key, event_type, evidence_ref)
    )
    """,
    # Idempotency ledger: a retried batch short-circuits on its deterministic
    # payload hash without re-posting any already-booked ruling (TRAP-62).
    """
    CREATE TABLE IF NOT EXISTS swap_rule_batches (
        batch_id TEXT PRIMARY KEY,
        payload_hash TEXT NOT NULL,
        status TEXT NOT NULL,
        total_count INTEGER NOT NULL,
        issued_count INTEGER NOT NULL,
        conflict_count INTEGER NOT NULL,
        quarantined_count INTEGER NOT NULL,
        skipped_duplicate_count INTEGER NOT NULL,
        replayed_count INTEGER NOT NULL DEFAULT 0,
        received_at TEXT NOT NULL,
        completed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS swap_rule_quarantine (
        quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_key TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        reason_detail TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        recorded_at TEXT NOT NULL,
        reviewed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS query_trace_records (
        trace_id TEXT PRIMARY KEY,
        raw_query TEXT NOT NULL,
        normalized_query TEXT NOT NULL,
        scene TEXT NOT NULL,
        lexicon_version TEXT NOT NULL,
        lexicon_hash TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        status_code TEXT NOT NULL,
        candidate_count INTEGER NOT NULL,
        blocked_count INTEGER NOT NULL,
        trace_payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)


# Columns added after the initial release; applied as idempotent guarded
# ALTER TABLE statements so databases created by older snapshots still boot.
LEGACY_RULE_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("status", "TEXT NOT NULL DEFAULT 'ACTIVE'"),
    ("effective_from", "TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z'"),
    ("effective_to", "TEXT NOT NULL DEFAULT '9999-12-31T23:59:59Z'"),
    ("evidence_ref", "TEXT NOT NULL DEFAULT ''"),
    ("issued_at", "TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z'"),
    ("batch_id", "TEXT NOT NULL DEFAULT 'SEED'"),
    ("withdrawn_at", "TEXT"),
    ("withdrawal_reason", "TEXT"),
    ("withdrawal_ref", "TEXT"),
)


def stable_digest(payload: Any) -> str:
    """Compute deterministic SHA-256 hex digest over JSON-serializable payloads."""
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def atomic_write_json(target_path: Path, payload: Any) -> Path:
    """Atomically write JSON file using temporary sibling file and os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, temp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target_path)
    except Exception:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise
    return target_path


class BearingCatalogDB:
    """SQLite WAL connection factory and schema bootstrapper for bearing search state."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        with self.transaction() as conn:
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(banned_swap_rules)").fetchall()
            }
            for column_name, column_ddl in LEGACY_RULE_COLUMN_MIGRATIONS:
                if column_name not in existing_cols:
                    conn.execute(
                        f"ALTER TABLE banned_swap_rules ADD COLUMN {column_name} {column_ddl}"
                    )

    def journal_mode(self) -> str:
        with self.transaction() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else "unknown"

    def table_counts(self) -> dict[str, int]:
        tables = (
            "lexicon_families",
            "lexicon_versions",
            "lexicon_entries",
            "bearing_skus",
            "banned_swap_rules",
            "banned_swap_conflicts",
            "swap_rule_events",
            "swap_rule_batches",
            "swap_rule_quarantine",
            "query_trace_records",
        )
        counts: dict[str, int] = {}
        with self.transaction() as conn:
            for table_name in tables:
                row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table_name}").fetchone()
                counts[table_name] = int(row["cnt"]) if row else 0
        return counts

    def load_config_bundle(self, config_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any], str]:
        cfg_root = Path(config_dir)
        matrix_path = cfg_root / "standards_matrix.json"
        scoring_path = cfg_root / "scoring_policy.json"
        standards_matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
        scoring_policy = json.loads(scoring_path.read_text(encoding="utf-8"))
        combined_hash = stable_digest(
            {"standards_matrix": standards_matrix, "scoring_policy": scoring_policy}
        )
        return standards_matrix, scoring_policy, combined_hash
