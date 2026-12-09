"""L0 SQLite WAL StateStore with 4 core object classes & crash self-healing (PM1).

Covers:
- P-TASK-16: Full restart persistence across 4 object classes with identical IDs:
  1) rules & rule_import_errors
  2) jobs & job_items
  3) versions & system_state (active_version_id pointer)
  4) plugins & eval_reports
- P-TASK-11: Startup hook detects orphaned 'running' jobs whose OS pid no longer exists
  and transitions them to 'interrupted_recoverable' without losing completed items.
"""

from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

import psutil


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _pid_is_alive(pid: int | None) -> bool:
    if pid is None or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, ValueError):
        return False


class StateStore:
    """Thread-safe & multiprocess-safe SQLite WAL persistence store for the Web Workbench."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._create_tables_unlocked()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _create_tables_unlocked(self) -> None:
        self._conn.executescript(
            """
            -- Class 1: Rules & isolated import errors
            CREATE TABLE IF NOT EXISTS rules (
                rule_uid TEXT PRIMARY KEY,
                rule_id TEXT NOT NULL,
                rule_version TEXT NOT NULL,
                title TEXT NOT NULL,
                rule_group TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                import_batch_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rule_import_errors (
                error_id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                source_file TEXT NOT NULL,
                line_no INTEGER NOT NULL,
                record_ref TEXT NOT NULL,
                error_code TEXT NOT NULL,
                reason TEXT NOT NULL,
                raw_snippet TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            -- Class 2: Build / Infer / Eval Jobs & Item Ledger
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                job_type TEXT NOT NULL,
                status TEXT NOT NULL,
                pid INTEGER,
                target_version_id TEXT,
                artifact_dir TEXT,
                artifact_sha256 TEXT,
                log_path TEXT,
                parent_job_id TEXT,
                config_json TEXT NOT NULL DEFAULT '{}',
                total_count INTEGER NOT NULL DEFAULT 0,
                completed_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS job_items (
                item_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                rule_id TEXT NOT NULL,
                rule_version TEXT NOT NULL,
                status TEXT NOT NULL,
                error_code TEXT,
                error_reason TEXT,
                artifact_path TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(job_id)
            );

            -- Class 3: Versions & Single Active Pointer
            CREATE TABLE IF NOT EXISTS versions (
                version_id TEXT PRIMARY KEY,
                version_label TEXT NOT NULL,
                artifact_dir TEXT NOT NULL,
                artifact_sha256 TEXT NOT NULL,
                parent_artifact_sha256 TEXT,
                source_type TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS system_state (
                state_key TEXT PRIMARY KEY,
                state_value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- Class 4: Plugins & Evaluation Reports
            CREATE TABLE IF NOT EXISTS plugins (
                plugin_id TEXT PRIMARY KEY,
                version TEXT NOT NULL,
                schema_version TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                entry_path TEXT NOT NULL,
                timeout_sec REAL NOT NULL DEFAULT 60.0,
                description TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS eval_reports (
                report_id TEXT PRIMARY KEY,
                report_type TEXT NOT NULL,
                base_version_id TEXT,
                candidate_version_id TEXT,
                summary_json TEXT NOT NULL,
                report_path TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            -- Inference Runs registry for evidence inspector & export
            CREATE TABLE IF NOT EXISTS infer_runs (
                run_id TEXT PRIMARY KEY,
                job_id TEXT,
                input_path TEXT NOT NULL,
                predictions_path TEXT NOT NULL,
                trace_path TEXT NOT NULL DEFAULT '',
                artifact_dir TEXT NOT NULL,
                artifact_version TEXT NOT NULL DEFAULT '',
                artifact_sha256 TEXT NOT NULL DEFAULT '',
                total_count INTEGER NOT NULL DEFAULT 0,
                completed_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def init_db_and_recover_interrupted(self) -> dict[str, Any]:
        """Recover orphaned 'running' jobs after server crash/kill without dropping completed items."""
        now = _now_iso()
        recovered_job_ids: list[str] = []
        reset_items_total = 0

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                rows = self._conn.execute(
                    "SELECT job_id, pid FROM jobs WHERE status IN ('running', 'queued')"
                ).fetchall()
                for row in rows:
                    jid = str(row["job_id"])
                    pid = row["pid"]
                    if not _pid_is_alive(pid):
                        self._conn.execute(
                            "UPDATE jobs SET status='interrupted_recoverable', updated_at=? WHERE job_id=?",
                            (now, jid),
                        )
                        cur = self._conn.execute(
                            "UPDATE job_items SET status='pending', updated_at=? "
                            "WHERE job_id=? AND status='running'",
                            (now, jid),
                        )
                        reset_items_total += cur.rowcount
                        recovered_job_ids.append(jid)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        return {
            "recovered_job_ids": recovered_job_ids,
            "reset_running_items": reset_items_total,
        }

    # ------------------------------------------------------------------
    # Class 1: Rules & Import Errors
    # ------------------------------------------------------------------
    def upsert_rules_idempotent(
        self, rules: list[dict[str, Any]], batch_id: str
    ) -> tuple[int, int]:
        """Idempotently upsert rules keyed by rule_uid = f'{rule_id}@{rule_version}'."""
        now = _now_iso()
        processed = 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for r in rules:
                    rid = str(r["rule_id"]).strip()
                    rver = str(r["rule_version"]).strip()
                    rule_uid = f"{rid}@{rver}"
                    rule_group = str(
                        r.get("rule_group")
                        or ("base" if rid.upper().startswith("B") else "advanced")
                    )
                    self._conn.execute(
                        """
                        INSERT INTO rules (
                            rule_uid, rule_id, rule_version, title, rule_group,
                            source_path, source_sha256, raw_text, raw_json,
                            status, import_batch_id, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                        ON CONFLICT(rule_uid) DO UPDATE SET
                            title=excluded.title,
                            rule_group=excluded.rule_group,
                            source_path=excluded.source_path,
                            source_sha256=excluded.source_sha256,
                            raw_text=excluded.raw_text,
                            raw_json=excluded.raw_json,
                            status='active',
                            import_batch_id=excluded.import_batch_id,
                            updated_at=excluded.updated_at
                        """,
                        (
                            rule_uid,
                            rid,
                            rver,
                            str(r.get("title") or rid),
                            rule_group,
                            str(r.get("source_path") or ""),
                            str(r["source_sha256"]),
                            str(r["raw_text"]),
                            json.dumps(r.get("raw_obj", {}), ensure_ascii=False),
                            batch_id,
                            now,
                        ),
                    )
                    processed += 1
                cnt_row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM rules WHERE status='active'"
                ).fetchone()
                self._conn.commit()
                return processed, int(cnt_row["c"])
            except Exception:
                self._conn.rollback()
                raise

    def record_import_errors(self, errors: list[dict[str, Any]]) -> None:
        if not errors:
            return
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for err in errors:
                    eid = str(err.get("error_id") or f"imp-{uuid.uuid4().hex[:12]}")
                    self._conn.execute(
                        """
                        INSERT INTO rule_import_errors (
                            error_id, batch_id, source_file, line_no,
                            record_ref, error_code, reason, raw_snippet, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            eid,
                            str(err["batch_id"]),
                            str(err["source_file"]),
                            int(err["line_no"]),
                            str(err.get("record_ref") or f"line_{err['line_no']}"),
                            str(err["error_code"]),
                            str(err["reason"]),
                            str(err.get("raw_snippet") or ""),
                            now,
                        ),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def list_rules(
        self,
        group: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["status='active'"]
        params: list[Any] = []
        if group and group in ("base", "advanced"):
            clauses.append("rule_group=?")
            params.append(group)
        if search:
            clauses.append("(rule_id LIKE ? OR title LIKE ? OR raw_text LIKE ?)")
            q = f"%{search}%"
            params.extend([q, q, q])
        sql = f"SELECT * FROM rules WHERE {' AND '.join(clauses)} ORDER BY rule_id, rule_version"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_rule(self, rule_id: str, rule_version: str) -> dict[str, Any] | None:
        rule_uid = f"{rule_id}@{rule_version}"
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rules WHERE rule_uid=?", (rule_uid,)
            ).fetchone()
        return dict(row) if row else None

    def count_rules_summary(self) -> dict[str, int]:
        with self._lock:
            tot = self._conn.execute(
                "SELECT COUNT(*) AS c FROM rules WHERE status='active'"
            ).fetchone()["c"]
            adv_ver = self._conn.execute(
                "SELECT COUNT(*) AS c FROM rules WHERE status='active' AND rule_group='advanced'"
            ).fetchone()["c"]
            adv_ids = self._conn.execute(
                "SELECT COUNT(DISTINCT rule_id) AS c FROM rules WHERE status='active' AND rule_group='advanced'"
            ).fetchone()["c"]
            base_ver = self._conn.execute(
                "SELECT COUNT(*) AS c FROM rules WHERE status='active' AND rule_group='base'"
            ).fetchone()["c"]
        return {
            "unique_active_count": int(tot),
            "advanced_unique_count": int(adv_ver),
            "advanced_distinct_ids": int(adv_ids),
            "base_unique_count": int(base_ver),
        }

    def list_import_errors(self, batch_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if batch_id:
                rows = self._conn.execute(
                    "SELECT * FROM rule_import_errors WHERE batch_id=? ORDER BY line_no ASC LIMIT ?",
                    (batch_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM rule_import_errors ORDER BY created_at DESC, line_no ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Class 2: Jobs & Job Items
    # ------------------------------------------------------------------
    def create_job(
        self,
        *,
        job_id: str,
        job_type: str,
        status: str = "queued",
        pid: int | None = None,
        target_version_id: str | None = None,
        artifact_dir: str | None = None,
        artifact_sha256: str | None = None,
        log_path: str | None = None,
        parent_job_id: str | None = None,
        config: dict[str, Any] | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        item_list = items or []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, job_type, status, pid, target_version_id,
                        artifact_dir, artifact_sha256, log_path, parent_job_id,
                        config_json, total_count, completed_count, failed_count,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (
                        job_id,
                        job_type,
                        status,
                        pid,
                        target_version_id,
                        artifact_dir,
                        artifact_sha256,
                        log_path,
                        parent_job_id,
                        json.dumps(config or {}, ensure_ascii=False),
                        len(item_list),
                        now,
                        now,
                    ),
                )
                for idx, it in enumerate(item_list):
                    iid = str(it.get("item_id") or f"{job_id}::item_{idx:04d}")
                    self._conn.execute(
                        """
                        INSERT INTO job_items (
                            item_id, job_id, rule_id, rule_version, status,
                            error_code, error_reason, artifact_path, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            iid,
                            job_id,
                            str(it["rule_id"]),
                            str(it["rule_version"]),
                            str(it.get("status") or "pending"),
                            it.get("error_code"),
                            it.get("error_reason"),
                            it.get("artifact_path"),
                            now,
                        ),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_job(job_id)  # type: ignore[return-value]

    def claim_interrupted_job(self, job_id: str) -> bool:
        """Atomic resume claim prevents duplicate workers from concurrent clicks."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET status='queued', pid=NULL, updated_at=? "
                "WHERE job_id=? AND status='interrupted_recoverable'",
                (_now_iso(), job_id),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_job(job_id)
        allowed = {
            "status",
            "pid",
            "target_version_id",
            "artifact_dir",
            "artifact_sha256",
            "log_path",
            "completed_count",
            "failed_count",
            "total_count",
        }
        sets = []
        vals = []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                vals.append(v)
        if not sets:
            return self.get_job(job_id)
        sets.append("updated_at=?")
        vals.append(_now_iso())
        vals.append(job_id)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    f"UPDATE jobs SET {', '.join(sets)} WHERE job_id=?", vals
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_job(job_id)

    def update_job_item_and_recount(
        self,
        job_id: str,
        item_id: str,
        status: str,
        error_code: str | None = None,
        error_reason: str | None = None,
        artifact_path: str | None = None,
    ) -> None:
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    UPDATE job_items
                    SET status=?, error_code=?, error_reason=?, artifact_path=?, updated_at=?
                    WHERE item_id=? AND job_id=?
                    """,
                    (status, error_code, error_reason, artifact_path, now, item_id, job_id),
                )
                row = self._conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN status IN ('built', 'skipped_reused') THEN 1 ELSE 0 END) AS done_cnt,
                        SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS fail_cnt
                    FROM job_items
                    WHERE job_id=?
                    """,
                    (job_id,),
                ).fetchone()
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET total_count=?, completed_count=?, failed_count=?, updated_at=?
                    WHERE job_id=?
                    """,
                    (
                        int(row["total"] or 0),
                        int(row["done_cnt"] or 0),
                        int(row["fail_cnt"] or 0),
                        now,
                        job_id,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_recoverable_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status='interrupted_recoverable' ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_job_items(
        self,
        job_id: str,
        status_filter: str | None = None,
        error_code_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["job_id=?"]
        params: list[Any] = [job_id]
        if status_filter:
            clauses.append("status=?")
            params.append(status_filter)
        if error_code_filter:
            clauses.append("error_code=?")
            params.append(error_code_filter)
        sql = f"SELECT * FROM job_items WHERE {' AND '.join(clauses)} ORDER BY item_id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_or_create_retry_job_atomic(
        self,
        parent_job_id: str,
        new_job_id: str,
        artifact_dir: str,
        log_path: str,
        config: dict[str, Any],
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically return an existing active child retry job or create exactly 1 new one."""
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE parent_job_id=? AND status IN ('queued', 'running')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (parent_job_id,),
                ).fetchone()
                if existing is not None:
                    self._conn.commit()
                    return False, dict(existing)

                failed_items = self._conn.execute(
                    "SELECT rule_id, rule_version FROM job_items WHERE job_id=? AND status='failed' ORDER BY item_id ASC",
                    (parent_job_id,),
                ).fetchall()
                parent_row = self._conn.execute(
                    "SELECT job_type FROM jobs WHERE job_id=?", (parent_job_id,)
                ).fetchone()
                if parent_row is None:
                    raise KeyError(f"未找到父任务: {parent_job_id}")
                if not failed_items:
                    # Fallback if single-rule failed without item rows
                    raise ValueError(f"父任务 {parent_job_id} 没有失败子项可重试")

                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, job_type, status, pid, target_version_id,
                        artifact_dir, artifact_sha256, log_path, parent_job_id,
                        config_json, total_count, completed_count, failed_count,
                        created_at, updated_at
                    )
                    VALUES (?, ?, 'queued', NULL, NULL, ?, NULL, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (
                        new_job_id,
                        str(parent_row["job_type"]),
                        artifact_dir,
                        log_path,
                        parent_job_id,
                        json.dumps(config, ensure_ascii=False),
                        len(failed_items),
                        now,
                        now,
                    ),
                )
                for idx, fit in enumerate(failed_items):
                    iid = f"{new_job_id}::retry_{idx:04d}"
                    self._conn.execute(
                        """
                        INSERT INTO job_items (
                            item_id, job_id, rule_id, rule_version, status,
                            error_code, error_reason, artifact_path, updated_at
                        )
                        VALUES (?, ?, ?, ?, 'pending', NULL, NULL, NULL, ?)
                        """,
                        (iid, new_job_id, str(fit["rule_id"]), str(fit["rule_version"]), now),
                    )
                created = self._conn.execute(
                    "SELECT * FROM jobs WHERE job_id=?", (new_job_id,)
                ).fetchone()
                self._conn.commit()
                return True, dict(created)
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Class 3: Versions & Single Active Pointer
    # ------------------------------------------------------------------
    def upsert_version(
        self,
        *,
        version_id: str,
        version_label: str,
        artifact_dir: str,
        artifact_sha256: str,
        parent_artifact_sha256: str | None = None,
        source_type: str = "build",
        activate: bool = False,
    ) -> dict[str, Any]:
        now = _now_iso()
        bdir = str(Path(artifact_dir).resolve())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM versions WHERE version_id=?", (version_id,)
                ).fetchone()
                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO versions (
                            version_id, version_label, artifact_dir, artifact_sha256,
                            parent_artifact_sha256, source_type, is_active, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (
                            version_id,
                            version_label,
                            bdir,
                            artifact_sha256,
                            parent_artifact_sha256,
                            source_type,
                            now,
                        ),
                    )
                if activate:
                    self._conn.execute("UPDATE versions SET is_active=0")
                    self._conn.execute(
                        "UPDATE versions SET is_active=1 WHERE version_id=?", (version_id,)
                    )
                    self._conn.execute(
                        """
                        INSERT INTO system_state (state_key, state_value, updated_at)
                        VALUES ('active_version_id', ?, ?)
                        ON CONFLICT(state_key) DO UPDATE SET
                            state_value=excluded.state_value,
                            updated_at=excluded.updated_at
                        """,
                        (version_id, now),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_version(version_id)  # type: ignore[return-value]

    def get_version(self, version_id_or_sha: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM versions WHERE version_id=? OR artifact_sha256=?",
                (version_id_or_sha, version_id_or_sha),
            ).fetchone()
        return dict(row) if row else None

    def list_versions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM versions ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_active_version(self) -> dict[str, Any] | None:
        with self._lock:
            st = self._conn.execute(
                "SELECT state_value FROM system_state WHERE state_key='active_version_id'"
            ).fetchone()
            if st is not None:
                vrow = self._conn.execute(
                    "SELECT * FROM versions WHERE version_id=?", (st["state_value"],)
                ).fetchone()
                if vrow is not None:
                    return dict(vrow)
            vrow = self._conn.execute(
                "SELECT * FROM versions WHERE is_active=1 ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return dict(vrow) if vrow else None

    def set_active_version(self, version_id: str) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                vrow = self._conn.execute(
                    "SELECT * FROM versions WHERE version_id=?", (version_id,)
                ).fetchone()
                if vrow is None:
                    raise KeyError(f"未找到版本记录: {version_id}")
                self._conn.execute("UPDATE versions SET is_active=0")
                self._conn.execute(
                    "UPDATE versions SET is_active=1 WHERE version_id=?", (version_id,)
                )
                self._conn.execute(
                    """
                    INSERT INTO system_state (state_key, state_value, updated_at)
                    VALUES ('active_version_id', ?, ?)
                    ON CONFLICT(state_key) DO UPDATE SET
                        state_value=excluded.state_value,
                        updated_at=excluded.updated_at
                    """,
                    (version_id, now),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_version(version_id)  # type: ignore[return-value]

    def get_system_state(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_value FROM system_state WHERE state_key=?", (key,)
            ).fetchone()
        return str(row["state_value"]) if row else None

    # ------------------------------------------------------------------
    # Class 4: Plugins & Eval Reports
    # ------------------------------------------------------------------
    def sync_plugins_from_manifest(self, manifest_path: Path) -> list[dict[str, Any]]:
        """Seed plugins from manifest without clobbering persisted enabled toggles."""
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                for entry in data:
                    pid = str(entry["plugin_id"])
                    enabled_default = 1 if entry.get("enabled", True) else 0
                    self._conn.execute(
                        """
                        INSERT INTO plugins (
                            plugin_id, version, schema_version, enabled,
                            entry_path, timeout_sec, description, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(plugin_id) DO UPDATE SET
                            version=excluded.version,
                            schema_version=excluded.schema_version,
                            entry_path=excluded.entry_path,
                            timeout_sec=excluded.timeout_sec,
                            description=excluded.description,
                            updated_at=excluded.updated_at
                        """,
                        (
                            pid,
                            str(entry.get("plugin_version") or "1.0.0"),
                            str(entry.get("input_schema_version") or "1.3.1"),
                            enabled_default,
                            str(entry["entrypoint"]),
                            float(entry.get("timeout_seconds") or 60.0),
                            str(entry.get("description") or ""),
                            now,
                        ),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.list_plugins()

    def register_plugin(
        self,
        *,
        plugin_id: str,
        version: str,
        schema_version: str,
        enabled: bool,
        entry_path: str,
        timeout_sec: float = 60.0,
        description: str = "",
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO plugins (
                        plugin_id, version, schema_version, enabled,
                        entry_path, timeout_sec, description, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(plugin_id) DO UPDATE SET
                        version=excluded.version,
                        schema_version=excluded.schema_version,
                        enabled=excluded.enabled,
                        entry_path=excluded.entry_path,
                        timeout_sec=excluded.timeout_sec,
                        description=excluded.description,
                        updated_at=excluded.updated_at
                    """,
                    (
                        plugin_id,
                        version,
                        schema_version,
                        1 if enabled else 0,
                        entry_path,
                        float(timeout_sec),
                        description,
                        now,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_plugin(plugin_id)  # type: ignore[return-value]

    def get_plugin(self, plugin_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM plugins WHERE plugin_id=?", (plugin_id,)
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d

    def list_plugins(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM plugins ORDER BY plugin_id ASC"
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            out.append(d)
        return out

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    "UPDATE plugins SET enabled=?, updated_at=? WHERE plugin_id=?",
                    (1 if enabled else 0, now, plugin_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(f"未找到插件: {plugin_id}")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_plugin(plugin_id)  # type: ignore[return-value]

    def save_eval_report(
        self,
        *,
        report_id: str,
        report_type: str,
        base_version_id: str | None,
        candidate_version_id: str | None,
        summary_json: dict[str, Any],
        report_path: str,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO eval_reports (
                        report_id, report_type, base_version_id, candidate_version_id,
                        summary_json, report_path, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(report_id) DO UPDATE SET
                        summary_json=excluded.summary_json,
                        report_path=excluded.report_path
                    """,
                    (
                        report_id,
                        report_type,
                        base_version_id,
                        candidate_version_id,
                        json.dumps(summary_json, ensure_ascii=False, allow_nan=False),
                        str(report_path),
                        now,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_eval_report(report_id)  # type: ignore[return-value]

    def get_eval_report(self, report_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM eval_reports WHERE report_id=?", (report_id,)
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["summary"] = json.loads(d["summary_json"])
        return d

    def list_eval_reports(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM eval_reports ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["summary"] = json.loads(d["summary_json"])
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # Inference Runs
    # ------------------------------------------------------------------
    def save_infer_run(
        self,
        *,
        run_id: str,
        job_id: str | None,
        input_path: str,
        predictions_path: str,
        trace_path: str,
        artifact_dir: str,
        artifact_version: str,
        artifact_sha256: str,
        total_count: int,
        completed_count: int,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT INTO infer_runs (
                        run_id, job_id, input_path, predictions_path, trace_path,
                        artifact_dir, artifact_version, artifact_sha256,
                        total_count, completed_count, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        predictions_path=excluded.predictions_path,
                        trace_path=excluded.trace_path,
                        artifact_dir=excluded.artifact_dir,
                        artifact_version=excluded.artifact_version,
                        artifact_sha256=excluded.artifact_sha256,
                        total_count=excluded.total_count,
                        completed_count=excluded.completed_count
                    """,
                    (
                        run_id,
                        job_id,
                        str(Path(input_path).resolve()),
                        str(Path(predictions_path).resolve()),
                        str(Path(trace_path).resolve()) if trace_path else "",
                        str(Path(artifact_dir).resolve()),
                        artifact_version,
                        artifact_sha256,
                        int(total_count),
                        int(completed_count),
                        now,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_infer_run(run_id)  # type: ignore[return-value]

    def get_infer_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM infer_runs WHERE run_id=?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_infer_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM infer_runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
