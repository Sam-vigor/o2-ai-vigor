"""SQLite-backed build state & job persistence store (Module 6: A-INCR-01, P-TASK-04/10/11/16).

Persists four core object classes with stable IDs across UI/process restarts:
1. rules
2. build_jobs (+ build_job_items & retry_tasks)
3. artifact_versions
4. eval_iter_records
"""

from __future__ import annotations

import datetime
import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any


class BuildJobStore:
    """Thread-safe SQLite store for resumable batch builds and idempotent retries."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _now_iso(self) -> str:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS rules (
                    rule_key TEXT PRIMARY KEY,
                    rule_id TEXT NOT NULL,
                    rule_version TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS build_jobs (
                    job_id TEXT PRIMARY KEY,
                    out_dir TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    meta_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS build_job_items (
                    job_id TEXT NOT NULL,
                    rule_key TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    rule_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    artifact_version TEXT,
                    artifact_sha256 TEXT,
                    trace_path TEXT,
                    shared_capabilities_json TEXT,
                    build_seconds REAL,
                    call_count INTEGER DEFAULT 0,
                    manual_edit_count INTEGER DEFAULT 0,
                    error_code TEXT,
                    error_step TEXT,
                    error_message TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, rule_key)
                );

                CREATE TABLE IF NOT EXISTS retry_tasks (
                    task_id TEXT PRIMARY KEY,
                    job_id TEXT,
                    rule_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    meta_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS artifact_versions (
                    version_id TEXT PRIMARY KEY,
                    build_dir TEXT NOT NULL,
                    root_sha256 TEXT NOT NULL,
                    parent_sha256 TEXT,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    note TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS eval_iter_records (
                    record_id TEXT PRIMARY KEY,
                    record_type TEXT NOT NULL,
                    artifact_version_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def upsert_rules(self, rule_packets: list[dict[str, Any]]) -> None:
        now = self._now_iso()
        with self._lock:
            cur = self._conn.cursor()
            for pkt in rule_packets:
                rid = pkt["rule_id"]
                rver = pkt.get("rule_version") or pkt.get("version")
                rkey = f"{rid}@{rver}"
                cur.execute(
                    """
                    INSERT INTO rules (rule_key, rule_id, rule_version, title, source_sha256, raw_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rule_key) DO UPDATE SET
                        title=excluded.title,
                        source_sha256=excluded.source_sha256,
                        raw_json=excluded.raw_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        rkey,
                        rid,
                        rver,
                        pkt.get("title", ""),
                        pkt["source_sha256"],
                        json.dumps(pkt, ensure_ascii=False),
                        now,
                    ),
                )
            self._conn.commit()

    def create_or_resume_job(
        self,
        job_id: str | None,
        rule_packets: list[dict[str, Any]],
        out_dir: Path,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Create a new build job or resume an interrupted job (skipping built/reused rules)."""
        self.upsert_rules(rule_packets)
        now = self._now_iso()
        out_str = str(Path(out_dir).resolve())

        with self._lock:
            cur = self._conn.cursor()
            if job_id:
                row = cur.execute(
                    "SELECT job_id FROM build_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
            else:
                row = None

            if row is not None:
                # Resume existing job: reset any crashed 'running' items back to 'pending'
                cur.execute(
                    """
                    UPDATE build_job_items
                    SET status = 'pending', updated_at = ?
                    WHERE job_id = ? AND status = 'running'
                    """,
                    (now, job_id),
                )
                cur.execute(
                    "UPDATE build_jobs SET status = 'running', updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
                existing_rows = cur.execute(
                    "SELECT rule_key, status FROM build_job_items WHERE job_id = ?",
                    (job_id,),
                ).fetchall()
                existing_status = {r["rule_key"]: r["status"] for r in existing_rows}

                todo_packets: list[dict[str, Any]] = []
                for pkt in rule_packets:
                    rkey = f"{pkt['rule_id']}@{pkt.get('rule_version') or pkt.get('version')}"
                    st = existing_status.get(rkey)
                    if st in ("built", "reused"):
                        continue
                    if st is None:
                        cur.execute(
                            """
                            INSERT INTO build_job_items (
                                job_id, rule_key, rule_id, rule_version, status, updated_at
                            ) VALUES (?, ?, ?, ?, 'pending', ?)
                            """,
                            (
                                job_id,
                                rkey,
                                pkt["rule_id"],
                                pkt.get("rule_version") or pkt.get("version"),
                                now,
                            ),
                        )
                    todo_packets.append(pkt)
                self._conn.commit()
                return job_id, todo_packets

            new_job_id = job_id or f"job-{uuid.uuid4().hex[:12]}"
            cur.execute(
                """
                INSERT INTO build_jobs (job_id, out_dir, status, created_at, updated_at, meta_json)
                VALUES (?, ?, 'running', ?, ?, '{}')
                """,
                (new_job_id, out_str, now, now),
            )
            for pkt in rule_packets:
                rkey = f"{pkt['rule_id']}@{pkt.get('rule_version') or pkt.get('version')}"
                cur.execute(
                    """
                    INSERT INTO build_job_items (
                        job_id, rule_key, rule_id, rule_version, status, updated_at
                    ) VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        new_job_id,
                        rkey,
                        pkt["rule_id"],
                        pkt.get("rule_version") or pkt.get("version"),
                        now,
                    ),
                )
            self._conn.commit()
            return new_job_id, list(rule_packets)

    def update_rule_state(
        self,
        job_id: str,
        rule_key: str,
        status: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Atomically update a single rule's build status and telemetry."""
        if status not in ("pending", "running", "built", "reused", "failed"):
            raise ValueError(f"非法规则构建状态: {status!r}")
        info = meta or {}
        now = self._now_iso()
        caps_json = (
            json.dumps(info["shared_capabilities"], ensure_ascii=False)
            if "shared_capabilities" in info
            else None
        )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                UPDATE build_job_items
                SET status = ?,
                    artifact_version = COALESCE(?, artifact_version),
                    artifact_sha256 = COALESCE(?, artifact_sha256),
                    trace_path = COALESCE(?, trace_path),
                    shared_capabilities_json = COALESCE(?, shared_capabilities_json),
                    build_seconds = COALESCE(?, build_seconds),
                    call_count = COALESCE(?, call_count),
                    manual_edit_count = COALESCE(?, manual_edit_count),
                    error_code = ?,
                    error_step = ?,
                    error_message = ?,
                    updated_at = ?
                WHERE job_id = ? AND rule_key = ?
                """,
                (
                    status,
                    info.get("artifact_version"),
                    info.get("artifact_sha256"),
                    info.get("trace_path"),
                    caps_json,
                    info.get("build_seconds"),
                    info.get("call_count"),
                    info.get("manual_edit_count"),
                    info.get("error_code"),
                    info.get("error_step"),
                    info.get("error_message"),
                    now,
                    job_id,
                    rule_key,
                ),
            )
            self._conn.commit()

    def finalize_job(self, job_id: str, status: str, meta: dict[str, Any] | None = None) -> None:
        now = self._now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE build_jobs SET status = ?, updated_at = ?, meta_json = ? WHERE job_id = ?",
                (status, now, json.dumps(meta or {}, ensure_ascii=False), job_id),
            )
            self._conn.commit()

    def retry_single_rule(
        self,
        rule_id: str,
        rule_version: str,
        job_id: str | None = None,
    ) -> str:
        """Idempotent single-rule retry: returns existing active running task_id if any,
        otherwise creates one new task_id while preserving previous failed task history.
        """
        rule_key = f"{rule_id}@{rule_version}"
        now = self._now_iso()
        with self._lock:
            cur = self._conn.cursor()
            active = cur.execute(
                """
                SELECT task_id FROM retry_tasks
                WHERE rule_key = ? AND status = 'running'
                ORDER BY created_at DESC LIMIT 1
                """,
                (rule_key,),
            ).fetchone()
            if active is not None:
                return str(active["task_id"])

            task_id = f"retry-{uuid.uuid4().hex[:12]}"
            cur.execute(
                """
                INSERT INTO retry_tasks (task_id, job_id, rule_key, status, created_at, updated_at, meta_json)
                VALUES (?, ?, ?, 'running', ?, ?, '{}')
                """,
                (task_id, job_id, rule_key, now, now),
            )
            self._conn.commit()
            return task_id

    def complete_retry_task(
        self, task_id: str, status: str, meta: dict[str, Any] | None = None
    ) -> None:
        now = self._now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE retry_tasks SET status = ?, updated_at = ?, meta_json = ? WHERE task_id = ?",
                (status, now, json.dumps(meta or {}, ensure_ascii=False), task_id),
            )
            self._conn.commit()

    def get_job_items(self, job_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM build_job_items WHERE job_id = ? ORDER BY rule_key",
                (job_id,),
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for r in rows:
            item = dict(r)
            caps_raw = item.pop("shared_capabilities_json", None)
            item["shared_capabilities"] = json.loads(caps_raw) if caps_raw else []
            result[item["rule_key"]] = item
        return result

    def get_retry_history(self, rule_key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM retry_tasks WHERE rule_key = ? ORDER BY created_at ASC",
                (rule_key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_artifact_version(
        self,
        version_id: str,
        build_dir: Path,
        root_sha256: str,
        parent_sha256: str | None = None,
        is_active: bool = False,
        note: str = "",
    ) -> None:
        now = self._now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if is_active:
                cur.execute("UPDATE artifact_versions SET is_active = 0")
            cur.execute(
                """
                INSERT INTO artifact_versions (version_id, build_dir, root_sha256, parent_sha256, is_active, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version_id) DO UPDATE SET
                    is_active=excluded.is_active,
                    note=excluded.note
                """,
                (
                    version_id,
                    str(Path(build_dir).resolve()),
                    root_sha256,
                    parent_sha256,
                    1 if is_active else 0,
                    note,
                    now,
                ),
            )
            self._conn.commit()

    def record_eval_iter(
        self,
        record_id: str,
        record_type: str,
        artifact_version_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        now = self._now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO eval_iter_records (record_id, record_type, artifact_version_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    payload_json=excluded.payload_json
                """,
                (
                    record_id,
                    record_type,
                    artifact_version_id,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()

    def snapshot_all_objects(self) -> dict[str, list[dict[str, Any]]]:
        """Return all 4 persisted object classes for restart recovery verification (P-TASK-16)."""
        with self._lock:
            cur = self._conn.cursor()
            return {
                "rules": [dict(r) for r in cur.execute("SELECT * FROM rules ORDER BY rule_key").fetchall()],
                "build_jobs": [dict(r) for r in cur.execute("SELECT * FROM build_jobs ORDER BY created_at").fetchall()],
                "artifact_versions": [dict(r) for r in cur.execute("SELECT * FROM artifact_versions ORDER BY created_at").fetchall()],
                "eval_iter_records": [dict(r) for r in cur.execute("SELECT * FROM eval_iter_records ORDER BY created_at").fetchall()],
            }
