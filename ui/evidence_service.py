"""L2 Evidence Visualization, Rule Traceability, Active Inference & Consistent Export (PM4).

Covers:
- P-TASK-07: Material + source page + exact pixel bbox mapping without wrong-page/traversal bugs
- P-TASK-08 & P-UX-02: All 5 explainability fields (rule_id/ver, rule quote & text, verdict/reason,
  material/page/bbox localization, artifact_version & 64-char sha256)
- P-TASK-12: UTF-8 CSV/JSONL export matching backend counts, IDs, versions, and metrics 100%
- P-TASK-13/14: Real `infer` v6 subprocess always reading store.get_active_version()
"""

from __future__ import annotations

import csv
import datetime
import json
import subprocess
import sys
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from engine.official import contracts
from engine.official.artifact_hash import path_digest
from ui.schemas import EvidenceDetailPayload, EvidenceItem
from ui.state_store import StateStore
from ui.prediction_provenance import verify_prediction_provenance
from runtime.exceptions import AuditRuntimeError

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_infer_run_records(run: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    pred_path = Path(run["predictions_path"])
    if not pred_path.is_file():
        raise FileNotFoundError(f"预测结果文件不存在: {pred_path}")
    preds = contracts.read_rows(pred_path, missing_ok=False)
    if run.get("artifact_sha256") not in (None, "", "unverified"):
        try:
            verify_prediction_provenance(
                pred_path, Path(run["artifact_dir"]), expected_root=run["artifact_sha256"],
                input_path=Path(run["input_path"]),
            )
        except (ValueError, OSError, RuntimeError, AuditRuntimeError):
            run["artifact_sha256"] = "unverified"
            run["artifact_version"] = "unverified"

    tasks_by_id: dict[str, dict[str, Any]] = {}
    in_path = Path(run["input_path"])
    if in_path.is_file():
        for t in contracts.read_rows(in_path, missing_ok=True):
            if isinstance(t, dict) and "audit_unit_id" in t:
                tasks_by_id[str(t["audit_unit_id"])] = t

    traces_by_id: dict[str, dict[str, Any]] = {}
    tr_str = str(run.get("trace_path") or "")
    tr_path = Path(tr_str) if tr_str else pred_path.with_suffix(".trace.jsonl")
    if tr_path.is_file():
        for tr in contracts.read_rows(tr_path, missing_ok=True):
            if isinstance(tr, dict) and "audit_unit_id" in tr:
                traces_by_id[str(tr["audit_unit_id"])] = tr

    return preds, tasks_by_id, traces_by_id


def _load_rule_text_from_artifact(artifact_dir: str, rule_id: str, rule_version: str) -> str:
    art_file = Path(artifact_dir) / "engine" / "rules" / f"{rule_id}@{rule_version}.json"
    if not art_file.is_file():
        return ""
    try:
        data = json.loads(art_file.read_text(encoding="utf-8"))
        return str(data.get("source_text") or data.get("rule_text") or "")
    except Exception:
        return ""


def register_existing_infer_run(
    *,
    run_id: str,
    input_path: Path,
    predictions_path: Path,
    artifact_dir: Path,
    store: StateStore,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Register an existing verified infer run in SQLite (used for pre-loaded baseline runs)."""
    in_p = Path(input_path).resolve()
    pred_p = Path(predictions_path).resolve()
    art_p = Path(artifact_dir).resolve()
    trace_p = pred_p.with_suffix(".trace.jsonl")

    preds = contracts.read_rows(pred_p, missing_ok=False)
    completed = sum(1 for p in preds if p.get("execution_status") == "completed")

    art_sha = "unverified"
    art_ver = "unverified"
    try:
        bundle = verify_prediction_provenance(pred_p, art_p, input_path=in_p)
        art_sha = bundle["root_sha256"]
        art_ver = f"rel-{art_sha[:12]}"
    except (ValueError, OSError, RuntimeError, AuditRuntimeError):
        # Keep orphaned history viewable, but never certify its source.
        pass

    return store.save_infer_run(
        run_id=run_id,
        job_id=job_id,
        input_path=str(in_p),
        predictions_path=str(pred_p),
        trace_path=str(trace_p) if trace_p.is_file() else "",
        artifact_dir=str(art_p),
        artifact_version=art_ver,
        artifact_sha256=art_sha,
        total_count=len(preds),
        completed_count=completed,
    )


def run_infer_with_active_version(
    input_jsonl: Path,
    out_dir: Path,
    store: StateStore,
    *,
    no_vlm: bool = False,
    max_workers: int = 2,
    run_id: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """Execute real `infer` v6 CLI subprocess bound strictly to store.get_active_version()."""
    active = store.get_active_version()
    if active is None:
        raise ValueError("当前没有已激活的构建版本，请先构建或激活候选版本")

    art_dir = Path(active["artifact_dir"]).resolve()
    if not art_dir.is_dir():
        raise FileNotFoundError(f"当前活动版本产物目录不存在: {art_dir}")
    actual_sha = path_digest(art_dir)
    if actual_sha != active["artifact_sha256"]:
        raise ValueError(
            f"活动版本哈希校验失败：期望 {active['artifact_sha256']}，实际 {actual_sha}"
        )

    in_path = Path(input_jsonl).resolve()
    if not in_path.is_file():
        raise FileNotFoundError(f"推理输入文件不存在: {in_path}")

    out_root = Path(out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    rid = run_id or f"run-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    job_id = f"job-{rid}"
    pred_out = out_root / f"{rid}_predictions.jsonl"
    trace_out = pred_out.with_suffix(".trace.jsonl")
    log_path = out_root / f"{rid}_infer.log"

    tasks = contracts.read_rows(in_path, missing_ok=False)
    if not tasks or any(not isinstance(t, dict) or not isinstance(t.get("audit_unit_id"), str) for t in tasks):
        raise ValueError("输入必须包含非空、有效的审核单元")
    if len({t['audit_unit_id'] for t in tasks}) != len(tasks):
        raise ValueError("输入包含重复 audit_unit_id")
    from runtime.provenance import runtime_source_sha256
    store.create_job(
        job_id=job_id,
        job_type="infer_run",
        status="queued",
        target_version_id=active["version_id"],
        artifact_dir=str(art_dir),
        artifact_sha256=actual_sha,
        log_path=str(log_path),
        config={"input_path": str(in_path), "no_vlm": no_vlm, "run_id": rid,
                "max_workers": max_workers, "input_sha256": path_digest(in_path),
                "runtime_source_sha256": runtime_source_sha256()},
        items=[
            {
                "item_id": f"{job_id}::{t['audit_unit_id']}",
                "rule_id": str(t.get("rule_id", "")),
                "rule_version": str(t.get("rule_version", "")),
                "status": "pending",
            }
            for t in tasks
        ],
    )

    proc = _spawn_infer_worker(store, job_id)
    if wait:  # Compatibility for local callers; HTTP always uses wait=False.
        proc.wait()
        job = store.get_job(job_id)
        if job['status'] not in ('completed', 'partial_failed'):
            raise RuntimeError(f"推理任务失败，请查看 {log_path}")
    return {
        "run": store.get_infer_run(rid), "run_id": rid, "job_id": job_id,
        "pid": proc.pid, "active_version_id": active['version_id'],
        "artifact_sha256": actual_sha, "status": store.get_job(job_id)['status'],
        "predictions_count": len(tasks) if wait else 0,
    }


def _spawn_infer_worker(store, job_id):
    job = store.get_job(job_id)
    try:
        with Path(job['log_path']).open('a', encoding='utf-8') as log_fp:
            proc = subprocess.Popen(
                [sys.executable, '-m', 'ui.infer_worker', '--db', str(store.db_path), '--job-id', job_id],
                cwd=str(REPO_ROOT), stdout=log_fp, stderr=subprocess.STDOUT,
                start_new_session=True,
                creationflags=(subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0),
            )
        # Only set pid: a fast worker may already have finished.
        store.update_job(job_id, pid=proc.pid)
        return proc
    except Exception:
        store.update_job(job_id, status='failed')
        raise


def reconcile_infer_jobs(store):
    from ui.infer_worker import finalize_completed_output
    from ui.state_store import _pid_is_alive
    for job in store.list_jobs(limit=10000):
        if job['job_type'] != 'infer_run' or job['status'] in ('completed', 'partial_failed'):
            continue
        if _pid_is_alive(job.get('pid')):
            continue
        if job['status'] == 'queued':
            age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(job['updated_at'])
            if age.total_seconds() < 10:
                continue
        try:
            if finalize_completed_output(store, job):
                continue
        except (ValueError, OSError, RuntimeError, KeyError, AuditRuntimeError):
            pass  # Invalid output never becomes a certified completed run.
        if job['status'] in ('running', 'queued'):
            store.update_job(job['job_id'], status='interrupted_recoverable')


def resume_infer_job(job_id, store):
    reconcile_infer_jobs(store)
    job = store.get_job(job_id)
    if job is None or job['job_type'] != 'infer_run':
        raise ValueError('未找到审核任务')
    if job['status'] in ('completed', 'partial_failed', 'running', 'queued'):
        return job
    if not store.claim_interrupted_job(job_id):
        raise ValueError('仅支持恢复中断的审核任务')
    _spawn_infer_worker(store, job_id)
    return store.get_job(job_id)


def list_run_units(run_id: str, store: StateStore) -> dict[str, Any]:
    """List audit units & backend metrics summary for one infer run."""
    run = store.get_infer_run(run_id)
    if run is None:
        raise KeyError(f"未找到推理运行记录: {run_id}")
    preds, tasks_by_id, traces_by_id = _load_infer_run_records(run)

    label_counts = Counter(str(p.get("label")) for p in preds)
    app_counts = Counter(str(p.get("applicability")) for p in preds)
    exec_counts = Counter(str(p.get("execution_status")) for p in preds)

    units = []
    for p in preds:
        uid = str(p["audit_unit_id"])
        tr = traces_by_id.get(uid, {})
        task = tasks_by_id.get(uid, {})
        units.append(
            {
                "audit_unit_id": uid,
                "sample_id": task.get("sample_id", ""),
                "rule_id": p.get("rule_id"),
                "rule_version": p.get("rule_version"),
                "execution_status": p.get("execution_status"),
                "label": p.get("label"),
                "applicability": p.get("applicability"),
                "reason_code": p.get("reason_code"),
                "reason": p.get("reason"),
                "evidence_count": len(p.get("evidence") or []),
                "artifact_version": p.get("artifact_version") or run.get("artifact_version", ""),
                "artifact_sha256": tr.get("artifact_sha256") or run.get("artifact_sha256", ""),
            }
        )

    return {
        "run": run,
        "total_count": len(preds),
        "label_counts": dict(label_counts),
        "applicability_counts": dict(app_counts),
        "execution_status_counts": dict(exec_counts),
        "units": units,
    }


def resolve_safe_image_path(
    material_id: str,
    source_page: int,
    run_id: str,
    store: StateStore,
    cache_dir: Path,
) -> Path:
    """Resolve and render a safe material source page without path traversal (P-TASK-07)."""
    if not isinstance(source_page, int) or isinstance(source_page, bool) or source_page < 1:
        raise ValueError(f"非法源页码 source_page={source_page!r}")

    run = store.get_infer_run(run_id)
    if run is None:
        raise KeyError(f"未找到推理运行记录: {run_id}")

    in_path = Path(run["input_path"]).resolve()
    if not in_path.is_file():
        raise FileNotFoundError(f"推理输入文件不存在: {in_path}")
    input_dir = in_path.parent

    tasks = contracts.read_rows(in_path, missing_ok=False)
    target_mat: dict[str, Any] | None = None
    for t in tasks:
        for m in t.get("materials") or []:
            if str(m.get("material_id")) == str(material_id):
                target_mat = m
                break
        if target_mat is not None:
            break

    if target_mat is None:
        raise KeyError(f"在运行 {run_id} 中未找到材料 {material_id}")

    rel_path = str(target_mat.get("relative_path") or "")
    if not contracts.safe_relative(rel_path):
        raise PermissionError(f"拒绝越界或非相对材料路径: {rel_path}")

    resolved = (input_dir / rel_path).resolve()
    try:
        resolved.relative_to(input_dir)
    except ValueError as exc:
        raise PermissionError(f"拒绝目录逃逸路径: {resolved}") from exc

    if resolved.is_symlink() or not resolved.is_file():
        raise FileNotFoundError(f"材料文件缺失或为符号链接: {resolved}")

    media_type = str(target_mat.get("media_type") or "")
    if media_type == "application/pdf" or resolved.suffix.lower() == ".pdf":
        import fitz  # PyMuPDF

        cache_dir = Path(cache_dir).resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_png = cache_dir / f"{run_id}_{material_id}_p{source_page}.png"
        if not out_png.is_file():
            doc = fitz.open(str(resolved))
            try:
                if source_page > len(doc):
                    raise IndexError(
                        f"PDF 页码越界: 请求第 {source_page} 页，总页数 {len(doc)}"
                    )
                page = doc[source_page - 1]
                pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                pix.save(str(out_png))
            finally:
                doc.close()
        return out_png

    if source_page != 1:
        raise IndexError(f"单页图片仅支持第 1 页，请求第 {source_page} 页")
    return resolved


def get_evidence_detail(
    run_id: str,
    audit_unit_id: str,
    store: StateStore,
    cache_dir: Path,
) -> EvidenceDetailPayload:
    """Assemble all 5 P-UX-02 explainability elements with exact pixel bbox mapping (P-TASK-07/08)."""
    run = store.get_infer_run(run_id)
    if run is None:
        raise KeyError(f"未找到推理运行记录: {run_id}")

    preds, tasks_by_id, traces_by_id = _load_infer_run_records(run)
    pred = next((p for p in preds if str(p.get("audit_unit_id")) == str(audit_unit_id)), None)
    if pred is None:
        raise KeyError(f"在运行 {run_id} 中未找到审核单元 {audit_unit_id}")

    rid = str(pred["rule_id"])
    rver = str(pred["rule_version"])
    task = tasks_by_id.get(str(audit_unit_id), {})
    trace = traces_by_id.get(str(audit_unit_id), {})

    rule_row = store.get_rule(rid, rver)
    full_text = str(rule_row["raw_text"]) if rule_row else ""
    if not full_text:
        full_text = _load_rule_text_from_artifact(run["artifact_dir"], rid, rver)

    raw_evs = list(pred.get("evidence") or [])
    quotes = [str(ev.get("rule_quote")).strip() for ev in raw_evs if ev.get("rule_quote")]
    if not quotes and isinstance(trace.get("verdict"), dict):
        quotes = [str(q).strip() for q in trace["verdict"].get("matched_source_quotes") or [] if q]
    rule_excerpt = " | ".join(dict.fromkeys(quotes)) if quotes else (full_text[:280] if full_text else f"{rid}@{rver}")

    mat_index = {str(m.get("material_id")): m for m in (task.get("materials") or []) if m.get("material_id")}
    ev_items: list[EvidenceItem] = []

    for ev in raw_evs:
        mid = str(ev.get("material_id") or "")
        page_idx = int(ev.get("page_index") or 1)
        bbox_norm = ev.get("bbox")
        img_w, img_h = 1440, 1080
        img_url = f"/api/media/{run_id}/{mid}/{page_idx}" if mid in mat_index else ""
        if mid in mat_index:
            try:
                img_path = resolve_safe_image_path(mid, page_idx, run_id, store, cache_dir)
                with Image.open(img_path) as im:
                    img_w, img_h = im.size
            except Exception:
                pass

        bbox_xyxy: list[int] | None = None
        clean_norm: list[float] | None = None
        if (
            isinstance(bbox_norm, (list, tuple))
            and len(bbox_norm) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox_norm)
        ):
            x0, y0, x1, y1 = [max(0.0, min(1.0, float(v))) for v in bbox_norm]
            clean_norm = [x0, y0, x1, y1]
            bbox_xyxy = [
                int(round(x0 * img_w)),
                int(round(y0 * img_h)),
                int(round(x1 * img_w)),
                int(round(y1 * img_h)),
            ]

        ev_items.append(
            EvidenceItem(
                material_id=mid,
                source_page=page_idx,
                image_url=img_url,
                bbox_norm=clean_norm,
                bbox_xyxy=bbox_xyxy,
                image_width=img_w,
                image_height=img_h,
                fact_text=str(ev.get("fact") or ""),
                rule_quote=str(ev.get("rule_quote") or ""),
            )
        )

    # Fallback preview entry if evidence list was empty (e.g. not_applicable short-circuit)
    if not ev_items and task.get("materials"):
        first_m = task["materials"][0]
        mid = str(first_m["material_id"])
        page_idx = int(first_m.get("page_index") or 1)
        img_w, img_h = 1440, 1080
        try:
            img_path = resolve_safe_image_path(mid, page_idx, run_id, store, cache_dir)
            with Image.open(img_path) as im:
                img_w, img_h = im.size
        except Exception:
            pass
        ev_items.append(
            EvidenceItem(
                material_id=mid,
                source_page=page_idx,
                image_url=f"/api/media/{run_id}/{mid}/{page_idx}",
                bbox_norm=None,
                bbox_xyxy=None,
                image_width=img_w,
                image_height=img_h,
                fact_text=str(pred.get("reason") or "规则不适用/无局部坐标框"),
                rule_quote=rule_excerpt,
            )
        )

    art_ver = str(pred.get("artifact_version") or run.get("artifact_version") or "")
    art_sha = (str(trace.get("artifact_sha256") or run["artifact_sha256"])
               if run.get("artifact_sha256") not in (None, "", "unverified") else "unverified")

    return EvidenceDetailPayload(
        audit_unit_id=str(audit_unit_id),
        rule_id=rid,
        rule_version=rver,
        rule_spec_excerpt=rule_excerpt,
        rule_full_text=full_text or rule_excerpt,
        label=pred.get("label"),
        applicability=pred.get("applicability"),
        execution_status=str(pred.get("execution_status") or "completed"),
        reason_code=str(pred.get("reason_code") or ""),
        reason_text=str(pred.get("reason") or ""),
        evidences=ev_items,
        artifact_version=art_ver,
        artifact_sha256=art_sha,
        trace_id=str(pred.get("trace_id") or trace.get("trace_id") or ""),
    )


def export_results(
    run_id: str,
    fmt: Literal["csv", "jsonl"],
    store: StateStore,
    export_dir: Path,
) -> tuple[Path, dict[str, Any]]:
    """Export predictions in CSV or JSONL 100% consistent with backend rows, IDs, versions, metrics."""
    summary = list_run_units(run_id, store)
    run = summary["run"]
    preds, _, traces_by_id = _load_infer_run_records(run)

    export_dir = Path(export_dir).resolve()
    export_dir.mkdir(parents=True, exist_ok=True)
    ext = "csv" if fmt == "csv" else "jsonl"
    out_path = export_dir / f"{run_id}_results.{ext}"

    rows_out: list[dict[str, Any]] = []
    for p in preds:
        uid = str(p["audit_unit_id"])
        tr = traces_by_id.get(uid, {})
        rows_out.append(
            {
                "audit_unit_id": uid,
                "rule_id": str(p.get("rule_id") or ""),
                "rule_version": str(p.get("rule_version") or ""),
                "execution_status": str(p.get("execution_status") or ""),
                "label": "" if p.get("label") is None else str(p.get("label")),
                "applicability": "" if p.get("applicability") is None else str(p.get("applicability")),
                "reason_code": str(p.get("reason_code") or ""),
                "reason": str(p.get("reason") or ""),
                "artifact_version": str(p.get("artifact_version") or run.get("artifact_version") or ""),
                "artifact_sha256": (str(tr.get("artifact_sha256") or run["artifact_sha256"])
                                    if run.get("artifact_sha256") not in (None, "", "unverified") else "unverified"),
                "trace_id": str(p.get("trace_id") or ""),
            }
        )

    if fmt == "jsonl":
        lines = [json.dumps(r, ensure_ascii=False) for r in rows_out]
        out_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    else:
        fieldnames = [
            "audit_unit_id",
            "rule_id",
            "rule_version",
            "execution_status",
            "label",
            "applicability",
            "reason_code",
            "reason",
            "artifact_version",
            "artifact_sha256",
            "trace_id",
        ]
        with out_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows_out)

    meta = {
        "run_id": run_id,
        "format": fmt,
        "row_count": len(rows_out),
        "audit_unit_ids": [r["audit_unit_id"] for r in rows_out],
        "artifact_version": run.get("artifact_version", ""),
        "artifact_sha256": run.get("artifact_sha256", ""),
        "label_counts": summary["label_counts"],
        "applicability_counts": summary["applicability_counts"],
        "execution_status_counts": summary["execution_status_counts"],
    }
    return out_path, meta
