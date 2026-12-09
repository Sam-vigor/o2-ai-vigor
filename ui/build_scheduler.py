"""L1 Real Subprocess Build Scheduler, Idempotent Retry & Crash Resume (PM3).

Covers:
- P-TASK-04: Single-rule real build bound to real OS pid & disk artifact
- P-TASK-05: 60-rule batch build status distribution summing to total_count
- P-TASK-06: Failed-item filtering matching exact count, reason & error_code
- P-TASK-10: Idempotent retry (preserves parent record, spawns at most 1 active child)
- P-TASK-11: Resuming interrupted_recoverable jobs skipping built items
- P-UX-03 Scene 2: ActionableErrorCard for build failures
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from ui.schemas import ActionableErrorCard, NextAction
from ui.state_store import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent
_SPAWNED_PROCS: dict[str, subprocess.Popen[Any]] = {}


def _spawn_worker_process(
    *,
    store: StateStore,
    job_id: str,
    out_dir: Path,
    log_path: Path,
    prev_build_dir: Path | None = None,
    step_delay_ms: int = 0,
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "ui.build_worker",
        "--db",
        str(store.db_path),
        "--job-id",
        job_id,
        "--out-dir",
        str(out_dir.resolve()),
    ]
    if prev_build_dir is not None and Path(prev_build_dir).is_dir():
        cmd.extend(["--prev-build", str(Path(prev_build_dir).resolve())])
    if step_delay_ms > 0:
        cmd.extend(["--step-delay-ms", str(int(step_delay_ms))])

    log_fp = log_path.open("a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        # Parent closes its handle; child retains inherited fd
        log_fp.close()

    _SPAWNED_PROCS[job_id] = proc
    store.update_job(job_id, pid=proc.pid, status="running")
    return proc.pid


def wait_for_job_completion(
    store: StateStore, job_id: str, timeout_sec: float = 120.0
) -> dict[str, Any]:
    """Poll SQLite until job reaches a terminal state and its OS worker has exited."""
    import psutil

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        proc_obj = _SPAWNED_PROCS.get(job_id)
        if proc_obj is not None:
            proc_obj.poll()
        job = store.get_job(job_id)
        if job and job["status"] in (
            "completed",
            "partial_failed",
            "failed",
            "interrupted_recoverable",
        ):
            if proc_obj is not None:
                try:
                    proc_obj.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
                _SPAWNED_PROCS.pop(job_id, None)
            pid = job.get("pid")
            if isinstance(pid, int) and pid > 0:
                try:
                    psutil.Process(pid).wait(timeout=5.0)
                except (psutil.NoSuchProcess, psutil.TimeoutExpired, psutil.AccessDenied):
                    pass
            return job
        time.sleep(0.1)
    raise TimeoutError(f"等待构建任务 {job_id} 超时（>{timeout_sec}s）")


def _build_default_prev_dir(store: StateStore) -> Path | None:
    active = store.get_active_version()
    if active and Path(active["artifact_dir"]).is_dir():
        return Path(active["artifact_dir"])
    candidate = REPO_ROOT / "runs" / "baseline_build"
    if candidate.is_dir():
        return candidate
    return None


def start_single_rule_build(
    rule_id: str,
    rule_version: str,
    out_root: Path,
    store: StateStore,
    prev_build_dir: Path | None = None,
    step_delay_ms: int = 0,
    wait: bool = False,
) -> dict[str, Any]:
    """Start a real single-rule build subprocess and persist job/pid/artifact_dir."""
    rule_row = store.get_rule(rule_id, rule_version)
    if rule_row is None:
        raise KeyError(f"规则库中不存在 {rule_id}@{rule_version}，请先导入规则")

    prev_dir = prev_build_dir
    job_id = f"job-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job_out = Path(out_root).resolve() / job_id
    log_path = job_out / "worker.log"

    store.create_job(
        job_id=job_id,
        job_type="build_single",
        status="queued",
        artifact_dir=str(job_out),
        log_path=str(log_path),
        config={
            "prev_build_dir": str(prev_dir) if prev_dir else None,
            "step_delay_ms": step_delay_ms,
        },
        items=[{"rule_id": rule_id, "rule_version": rule_version, "status": "pending"}],
    )
    _spawn_worker_process(
        store=store,
        job_id=job_id,
        out_dir=job_out,
        log_path=log_path,
        prev_build_dir=prev_dir,
        step_delay_ms=step_delay_ms,
    )
    if wait:
        wait_for_job_completion(store, job_id)
    job_obj = dict(store.get_job(job_id) or {})
    job_obj["out_dir"] = job_obj.get("artifact_dir")
    return job_obj


def start_batch_build(
    rule_uids: list[str] | None,
    out_root: Path,
    store: StateStore,
    prev_build_dir: Path | None = None,
    step_delay_ms: int = 0,
    wait: bool = False,
) -> dict[str, Any]:
    """Start a real batch build subprocess over specified rules (defaults to all R001-R060 advanced rules)."""
    if rule_uids:
        items_input = []
        for uid in rule_uids:
            if "@" not in uid:
                raise ValueError(f"非法 rule_uid 格式（应为 rule_id@version）: {uid}")
            rid, rver = uid.split("@", 1)
            row = store.get_rule(rid, rver)
            if row is None:
                raise KeyError(f"规则库中不存在 {uid}")
            items_input.append({"rule_id": rid, "rule_version": rver, "status": "pending"})
    else:
        adv_rules = store.list_rules(group="advanced")
        if not adv_rules:
            adv_rules = store.list_rules()
        if not adv_rules:
            raise ValueError("当前规则库为空，请先导入规则")
        items_input = [
            {"rule_id": r["rule_id"], "rule_version": r["rule_version"], "status": "pending"}
            for r in adv_rules
        ]

    prev_dir = prev_build_dir
    job_id = f"job-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job_out = Path(out_root).resolve() / job_id
    log_path = job_out / "worker.log"

    store.create_job(
        job_id=job_id,
        job_type="build_batch",
        status="queued",
        artifact_dir=str(job_out),
        log_path=str(log_path),
        config={
            "prev_build_dir": str(prev_dir) if prev_dir else None,
            "step_delay_ms": step_delay_ms,
        },
        items=items_input,
    )
    _spawn_worker_process(
        store=store,
        job_id=job_id,
        out_dir=job_out,
        log_path=log_path,
        prev_build_dir=prev_dir,
        step_delay_ms=step_delay_ms,
    )
    if wait:
        wait_for_job_completion(store, job_id)
    job_obj = dict(store.get_job(job_id) or {})
    job_obj["out_dir"] = job_obj.get("artifact_dir")
    return job_obj


def retry_failed_job_idempotent(
    job_id: str,
    store: StateStore,
    out_root: Path,
    prev_build_dir: Path | None = None,
    step_delay_ms: int = 0,
    wait: bool = False,
) -> dict[str, Any]:
    """Idempotently retry failed items: preserve parent job and ensure at most 1 active child."""
    parent = store.get_job(job_id)
    if parent is None:
        raise KeyError(f"未找到构建任务: {job_id}")
    if str(parent.get("job_type") or "") == "infer_run":
        raise ValueError(
            f"任务 {job_id} 属于审核任务 (infer_run)，不能调用构建重试接口；请在「审核证据」视图中为目标版本重新发起审核"
        )

    prev_dir = prev_build_dir
    if prev_dir is None:
        cfg = json.loads(parent.get("config_json") or "{}")
        if cfg.get("prev_build_dir"):
            prev_dir = Path(cfg["prev_build_dir"])
        else:
            prev_dir = _build_default_prev_dir(store)

    new_job_id = f"job-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    new_out = Path(out_root).resolve() / new_job_id
    new_log = new_out / "worker.log"

    created_new, child_job = store.get_or_create_retry_job_atomic(
        parent_job_id=job_id,
        new_job_id=new_job_id,
        artifact_dir=str(new_out),
        log_path=str(new_log),
        config={
            "prev_build_dir": str(prev_dir) if prev_dir else None,
            "step_delay_ms": step_delay_ms,
        },
    )
    if created_new:
        _spawn_worker_process(
            store=store,
            job_id=child_job["job_id"],
            out_dir=Path(child_job["artifact_dir"]),
            log_path=Path(child_job["log_path"]),
            prev_build_dir=prev_dir,
            step_delay_ms=step_delay_ms,
        )
        if wait:
            wait_for_job_completion(store, child_job["job_id"])
        child_job = store.get_job(child_job["job_id"])  # type: ignore[assignment]

    return {
        "created_new": created_new,
        "parent_job_id": job_id,
        "retry_job": child_job,
    }


def resume_interrupted_job(
    job_id: str,
    store: StateStore,
    prev_build_dir: Path | None = None,
    step_delay_ms: int = 0,
    wait: bool = False,
) -> dict[str, Any]:
    """Resume an interrupted_recoverable job without dropping already-built items (P-TASK-11)."""
    job = store.get_job(job_id)
    if job is None:
        raise KeyError(f"未找到任务: {job_id}")
    if job["status"] != "interrupted_recoverable":
        raise ValueError(
            f"任务 {job_id} 当前状态为 {job['status']}，仅支持续跑 interrupted_recoverable 任务"
        )

    cfg = json.loads(job.get("config_json") or "{}")
    prev_dir = prev_build_dir or (
        Path(cfg["prev_build_dir"]) if cfg.get("prev_build_dir") else _build_default_prev_dir(store)
    )
    eff_delay = step_delay_ms if step_delay_ms > 0 else int(cfg.get("step_delay_ms") or 0)
    out_dir = Path(job["artifact_dir"])
    log_path = Path(job.get("log_path") or (out_dir / "worker.log"))

    _spawn_worker_process(
        store=store,
        job_id=job_id,
        out_dir=out_dir,
        log_path=log_path,
        prev_build_dir=prev_dir,
        step_delay_ms=eff_delay,
    )
    if wait:
        wait_for_job_completion(store, job_id)
    job_obj = dict(store.get_job(job_id) or {})
    job_obj["out_dir"] = job_obj.get("artifact_dir")
    return job_obj


def query_job_items(
    store: StateStore,
    job_id: str,
    status_filter: str | None = None,
    error_code_filter: str | None = None,
) -> dict[str, Any]:
    """Return exact status distribution summing to total_count + filtered items + error card."""
    job = store.get_job(job_id)
    if job is None:
        raise KeyError(f"未找到构建任务: {job_id}")

    all_items = store.get_job_items(job_id)
    counts = {
        "pending": 0,
        "running": 0,
        "built": 0,
        "skipped_reused": 0,
        "failed": 0,
    }
    failed_all = []
    for it in all_items:
        st = str(it["status"])
        counts[st] = counts.get(st, 0) + 1
        if st == "failed":
            failed_all.append(it)

    filtered = store.get_job_items(
        job_id, status_filter=status_filter, error_code_filter=error_code_filter
    )
    filtered_enriched = [dict(it, error_message=it.get("error_reason")) for it in filtered]

    error_card = None
    if failed_all:
        first = failed_all[0]
        target_label = (
            f"规则 {first['rule_id']}@{first['rule_version']} 构建子任务"
            if len(failed_all) == 1
            else f"任务 {job_id} 共 {len(failed_all)} 个失败规则（如 {first['rule_id']}@{first['rule_version']}）"
        )
        error_card = ActionableErrorCard(
            scene="build_failure",
            failed_target=target_label,
            error_code=str(first.get("error_code") or "BUILD_COMPILE_ERROR"),
            reason=str(first.get("error_reason") or "规则构建校验未通过"),
            next_actions=[
                NextAction(
                    label="幂等重试失败项（保留历史记录）",
                    action_type="retry_failed_job",
                    payload={"job_id": job_id},
                ),
                NextAction(
                    label=f"仅过滤查看全部失败项 ({len(failed_all)})",
                    action_type="filter_failed_items",
                    payload={"job_id": job_id, "status_filter": "failed"},
                ),
            ],
        ).model_dump()

    job_out = dict(job)
    job_out["out_dir"] = job_out.get("artifact_dir")
    return {
        "job": job_out,
        "status_counts": counts,
        "total_count": len(all_items),
        "items": filtered_enriched,
        "error_card": error_card,
    }
