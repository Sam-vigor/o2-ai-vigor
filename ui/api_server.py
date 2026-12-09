"""L3 FastAPI Backend, Startup Recovery Hook & Static Workbench Server (PM6).

Routes match docs/product_ui.md Table A and cover P-TASK-01..16 + P-UX-01..04.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ui.build_scheduler import (
    query_job_items,
    resume_interrupted_job,
    retry_failed_job_idempotent,
    start_batch_build,
    start_single_rule_build,
)
from ui.evidence_service import (
    export_results,
    get_evidence_detail,
    list_run_units,
    register_existing_infer_run,
    resolve_safe_image_path,
    run_infer_with_active_version,
    reconcile_infer_jobs,
    resume_infer_job,
)
from ui.rule_import_service import get_rule_text, import_rules_from_source, list_rules
from ui.state_store import StateStore
from ui.version_plugin_service import (
    activate_candidate_version,
    register_build_dir_as_version,
    rollback_to_version,
    run_isolated_evaluation,
    run_version_compare,
    sync_registry_and_store,
    toggle_plugin_enabled,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_MANIFEST_PATH = REPO_ROOT / "eval_framework" / "plugins_manifest.json"
DEFAULT_DEV_PACK_ROOT = (
    REPO_ROOT.parent / "赛题数据" / "O2_AI商品审核官_资料包"
)


_ALLOWED_RULE_IMPORT_SUFFIXES = {".jsonl", ".json", ".csv", ".md"}


def _validate_safe_rule_import_path(raw_path: str) -> Path:
    """Validate local rule path before reading: block OS/system sensitive paths & binary files."""
    raw_str = str(raw_path or "").strip()
    if not raw_str:
        raise HTTPException(status_code=400, detail="请提供非空本地规则路径")
    lower_raw = raw_str.replace("\\", "/").lower()
    forbidden_prefixes = ("/etc/", "/proc/", "/sys/", "/dev/", "/boot/", "/root/.ssh", "c:/windows/", "c:/program files")
    if lower_raw in ("/etc/passwd", "/etc/shadow", "/etc/hosts") or any(
        lower_raw.startswith(pref) for pref in forbidden_prefixes
    ):
        raise HTTPException(status_code=400, detail="安全策略拒绝读取系统敏感路径")
    p = Path(raw_str)
    if p.is_symlink():
        raise HTTPException(status_code=400, detail="不允许按路径导入符号链接文件")
    resolved = p.resolve()
    res_lower = str(resolved).replace("\\", "/").lower()
    if any(res_lower.startswith(pref) for pref in forbidden_prefixes):
        raise HTTPException(status_code=400, detail="安全策略拒绝读取系统敏感路径")
    if not resolved.exists():
        raise FileNotFoundError(f"规则文件或目录不存在: {raw_path}")
    if resolved.is_file() and resolved.suffix.lower() not in _ALLOWED_RULE_IMPORT_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的规则文件扩展名 {resolved.suffix!r}，仅允许目录或 .jsonl/.json/.csv/.md",
        )
    return resolved


class ImportPathRequest(BaseModel):
    path: str


class SingleBuildRequest(BaseModel):
    rule_id: str
    rule_version: str = "3.0"
    prev_build_dir: str | None = None
    step_delay_ms: int = 0
    wait: bool = False


class BatchBuildRequest(BaseModel):
    rule_uids: list[str] | None = None
    prev_build_dir: str | None = None
    step_delay_ms: int = 0
    wait: bool = False


class InferRunRequest(BaseModel):
    input_path: str
    no_vlm: bool = False
    max_workers: int = 2


class VersionCompareRequest(BaseModel):
    base_version_id: str
    candidate_version_id: str
    eval_input: str
    base_outputs: str
    candidate_outputs: str
    references_path: str


class VersionActivateRequest(BaseModel):
    version_id: str


class VersionRollbackRequest(BaseModel):
    target_version_id: str
    expected_sha256: str | None = None


class PluginToggleRequest(BaseModel):
    enabled: bool


class EvaluateRunRequest(BaseModel):
    eval_input: str
    outputs_path: str
    references_path: str
    baseline_outputs: str | None = None
    use_vlm: bool = False


def create_app(
    state_dir: Path | None = None,
    repo_root: Path | None = None,
    seed_defaults: bool = True,
) -> FastAPI:
    """Create configured FastAPI workbench app backed by persistent SQLite WAL."""
    root = Path(repo_root).resolve() if repo_root else REPO_ROOT
    sdir = Path(state_dir or os.environ.get("O2_STATE_DIR") or (root / "state")).resolve()
    sdir.mkdir(parents=True, exist_ok=True)
    db_path = sdir / "o2_console.db"
    builds_root = sdir / "builds"
    infer_root = sdir / "infer_runs"
    reports_dir = sdir / "eval_reports"
    export_dir = sdir / "exports"
    media_cache = sdir / "media_cache"
    runtime_manifest_path = sdir / "runtime_plugins_manifest.json"
    registry_path = sdir / "version_registry.json"

    def _detect_default_paths() -> dict[str, str]:
        pack = root.parent / "赛题数据" / "O2_AI商品审核官_资料包"
        defaults: dict[str, str] = {}
        rules_adv = pack / "01_规则包" / "进阶规则60条.jsonl"
        rules_dir = pack / "01_规则包"
        dev_in = pack / "03_公开开发集" / "inputs" / "audit_inputs.jsonl"
        dev_ref = pack / "03_公开开发集" / "references" / "audit_gold.jsonl"
        base_pred = root / "deliverables" / "dev_predictions.jsonl"
        if not base_pred.is_file():
            base_pred = root / "runs" / "dev_infer_predictions_v6.jsonl"
        base_build = root / "deliverables" / "baseline_build"
        if not base_build.is_dir():
            base_build = root / "runs" / "baseline_build"
        cand_build = root / "deliverables" / "iterate_demo"
        if rules_adv.is_file():
            defaults["rules_60_path"] = str(rules_adv)
        if rules_dir.is_dir():
            defaults["rules_pack_dir"] = str(rules_dir)
        if dev_in.is_file():
            defaults["dev_inputs_path"] = str(dev_in)
        if dev_ref.is_file():
            defaults["dev_references_path"] = str(dev_ref)
        if base_pred.is_file():
            defaults["baseline_predictions_path"] = str(base_pred)
        if base_build.is_dir():
            defaults["baseline_build_dir"] = str(base_build)
        if cand_build.is_dir():
            defaults["candidate_build_dir"] = str(cand_build)
        current_pred = root / 'deliverables/current_release/public_predictions.jsonl'
        if current_pred.is_file():
            defaults['current_predictions_path'] = str(current_pred)
        return defaults

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = StateStore(db_path)
        recovery = store.init_db_and_recover_interrupted()
        reconcile_infer_jobs(store)
        manifest_src = root / "eval_framework" / "plugins_manifest.json"
        if manifest_src.is_file():
            store.sync_plugins_from_manifest(manifest_src)

        if seed_defaults:
            fresh_install = not store.list_versions()
            # Seed existing VersionRegistry if present in runs/
            runs_reg = root / "runs" / "version_registry.json"
            if runs_reg.is_file():
                sync_registry_and_store(runs_reg, store)
            if registry_path.is_file():
                sync_registry_and_store(registry_path, store)

            # Seed baseline_build (prefer tracked deliverables/baseline_build, fallback runs/baseline_build)
            base_build = root / "deliverables" / "baseline_build"
            base_label = "deliverables/baseline_build (已封存基线)"
            if not base_build.is_dir():
                base_build = root / "runs" / "baseline_build"
                base_label = "baseline_build (本地基线)"
            base_ver_rec = None
            if base_build.is_dir():
                try:
                    existing_dirs = {str(Path(v["artifact_dir"]).resolve()) for v in store.list_versions()}
                    if str(base_build.resolve()) not in existing_dirs:
                        base_ver_rec = register_build_dir_as_version(
                            build_dir=base_build,
                            store=store,
                            version_label=base_label,
                            source_type="build",
                            activate=store.get_active_version() is None,
                            registry_path=registry_path,
                        )
                    elif store.get_active_version() is None:
                        first_v = store.list_versions()[-1]
                        store.set_active_version(first_v["version_id"])
                except Exception:
                    pass

            # Seed candidate build from deliverables/iterate_demo so P-TASK-09/13/14 work out of the box
            cand_build = root / "deliverables" / "iterate_demo"
            if cand_build.is_dir() and (cand_build / "artifact_manifest.json").is_file():
                try:
                    existing_dirs = {str(Path(v["artifact_dir"]).resolve()) for v in store.list_versions()}
                    if str(cand_build.resolve()) not in existing_dirs:
                        register_build_dir_as_version(
                            build_dir=cand_build,
                            store=store,
                            version_label="deliverables/iterate_demo (迭代候选)",
                            source_type="iterate",
                            activate=False,
                            parent_sha256=base_ver_rec["artifact_sha256"] if base_ver_rec else None,
                            registry_path=registry_path,
                        )
                except Exception:
                    pass

            # Maintenance releases preserve the old baseline and its historical predictions.
            repaired_build = root / "deliverables" / "repaired_build"
            if (repaired_build / "artifact_manifest.json").is_file():
                existing_dirs = {str(Path(v["artifact_dir"]).resolve()) for v in store.list_versions()}
                if str(repaired_build.resolve()) not in existing_dirs:
                    register_build_dir_as_version(
                        build_dir=repaired_build, store=store,
                        version_label="repaired_build (版本绑定与判断修复)", source_type="build",
                        activate=fresh_install,
                        parent_sha256=base_ver_rec["artifact_sha256"] if base_ver_rec else None,
                        registry_path=registry_path,
                    )

            # Seed baseline infer run if present and matching dev inputs exist
            base_pred = root / "deliverables" / "dev_predictions.jsonl"
            if not base_pred.is_file():
                base_pred = root / "runs" / "dev_infer_predictions_v6.jsonl"
            dev_pack_root = Path(
                os.environ.get("O2_DATA_PACK_DIR")
                or (root.parent / "赛题数据" / "O2_AI商品审核官_资料包")
            )
            dev_in = dev_pack_root / "03_公开开发集" / "inputs" / "audit_inputs.jsonl"
            if base_pred.is_file() and dev_in.is_file() and base_build.is_dir():
                if store.get_infer_run("baseline-dev-v10") is None:
                    try:
                        register_existing_infer_run(
                            run_id="baseline-dev-v10",
                            input_path=dev_in,
                            predictions_path=base_pred,
                            artifact_dir=base_build,
                            store=store,
                        )
                    except Exception:
                        pass

        # Packaged full-run evidence is explicitly historical, with its original runtime trace.
        release_pred = root / 'deliverables/current_release/public_predictions.jsonl'
        release_build = root / 'deliverables/repaired_build'
        release_input = Path(os.environ.get('O2_DATA_PACK_DIR') or
                             (root.parent/'赛题数据/O2_AI商品审核官_资料包'))/'03_公开开发集/inputs/audit_inputs.jsonl'
        if seed_defaults and release_pred.is_file() and release_input.is_file() and release_build.is_dir():
            if store.get_infer_run('repaired-public-c36bb5e') is None:
                register_existing_infer_run(run_id='repaired-public-c36bb5e', input_path=release_input,
                    predictions_path=release_pred, artifact_dir=release_build, store=store)

        app.state.store = store
        app.state.recovery_info = recovery
        app.state.state_dir = sdir
        app.state.builds_root = builds_root
        app.state.infer_root = infer_root
        app.state.reports_dir = reports_dir
        app.state.export_dir = export_dir
        app.state.media_cache = media_cache
        app.state.runtime_manifest_path = runtime_manifest_path
        app.state.registry_path = registry_path
        try:
            yield
        finally:
            store.close()

    app = FastAPI(title="O2 AI 商品审核官 — 产品化工作台", version="1.0.0", lifespan=lifespan)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def serve_index():
        idx = STATIC_DIR / "index.html"
        if not idx.is_file():
            raise HTTPException(status_code=404, detail="index.html not found")
        return HTMLResponse(content=idx.read_text(encoding="utf-8"))

    @app.get("/api/bootstrap")
    def api_bootstrap():
        store: StateStore = app.state.store
        active_ver = store.get_active_version()
        rules_summary = store.count_rules_summary()
        jobs = store.list_jobs(limit=50)
        recoverable = store.list_recoverable_jobs()
        versions = store.list_versions()
        plugins = store.list_plugins()
        eval_reports = store.list_eval_reports(limit=20)
        infer_runs = store.list_infer_runs(limit=20)
        return {
            "active_version": active_ver,
            "recovery_info": app.state.recovery_info,
            "recoverable_jobs": recoverable,
            "counts": {
                **rules_summary,
                "jobs_count": len(jobs),
                "versions_count": len(versions),
                "plugins_count": len(plugins),
                "eval_reports_count": len(eval_reports),
                "infer_runs_count": len(infer_runs),
            },
            "jobs": jobs,
            "versions": versions,
            "plugins": plugins,
            "eval_reports": eval_reports,
            "infer_runs": infer_runs,
            "default_paths": _detect_default_paths(),
        }

    # ------------------------------------------------------------------
    # Class 1: Rules Import & Query
    # ------------------------------------------------------------------
    @app.post("/api/rules/import")
    async def api_import_rules(
        file: UploadFile | None = File(default=None),
        path: str | None = Form(default=None),
    ):
        store: StateStore = app.state.store
        try:
            if file is not None and file.filename:
                raw = await file.read()
                suffix = Path(file.filename).suffix.lower()
                if suffix and suffix not in _ALLOWED_RULE_IMPORT_SUFFIXES:
                    raise HTTPException(
                        status_code=400,
                        detail=f"不支持的规则文件格式 {suffix!r}，仅支持 .jsonl/.json/.csv/.md",
                    )
                res = import_rules_from_source(raw, file.filename, store)
                return res.model_dump()
            if path:
                safe_p = _validate_safe_rule_import_path(path)
                res = import_rules_from_source(safe_p, safe_p.name, store)
                return res.model_dump()
            raise HTTPException(status_code=400, detail="请提供规则文件上传或本地规则路径")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"导入规则失败: {exc}") from exc

    @app.post("/api/rules/import_path")
    def api_import_rules_path(req: ImportPathRequest):
        store: StateStore = app.state.store
        try:
            safe_p = _validate_safe_rule_import_path(req.path)
            res = import_rules_from_source(safe_p, safe_p.name, store)
            return res.model_dump()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"导入规则失败: {exc}") from exc

    @app.get("/api/rules")
    def api_list_rules(
        group: str | None = Query(default=None),
        search: str | None = Query(default=None),
    ):
        return list_rules(app.state.store, group=group, search=search)

    @app.get("/api/rules/import_errors")
    def api_list_import_errors(batch_id: str | None = Query(default=None)):
        return {"errors": app.state.store.list_import_errors(batch_id=batch_id)}

    @app.get("/api/rules/{rule_id}/{rule_version}/text")
    def api_get_rule_text(rule_id: str, rule_version: str):
        try:
            return get_rule_text(app.state.store, rule_id, rule_version)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Class 2: Builds (Single, Batch, Items Filter, Idempotent Retry, Resume)
    # ------------------------------------------------------------------
    @app.get("/api/builds")
    def api_list_builds():
        reconcile_infer_jobs(app.state.store)
        jobs = [dict(j, out_dir=j.get("artifact_dir")) for j in app.state.store.list_jobs(limit=100)]
        return {"jobs": jobs}

    @app.post("/api/builds/single")
    def api_build_single(req: SingleBuildRequest):
        try:
            job = start_single_rule_build(
                rule_id=req.rule_id,
                rule_version=req.rule_version,
                out_root=app.state.builds_root,
                store=app.state.store,
                prev_build_dir=Path(req.prev_build_dir) if req.prev_build_dir else None,
                step_delay_ms=req.step_delay_ms,
                wait=req.wait,
            )
            return {"job": job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/builds/batch")
    def api_build_batch(req: BatchBuildRequest):
        try:
            job = start_batch_build(
                rule_uids=req.rule_uids,
                out_root=app.state.builds_root,
                store=app.state.store,
                prev_build_dir=Path(req.prev_build_dir) if req.prev_build_dir else None,
                step_delay_ms=req.step_delay_ms,
                wait=req.wait,
            )
            return {"job": job}
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/builds/{job_id}/items")
    def api_get_build_items(
        job_id: str,
        status: str | None = Query(default=None),
        error_code: str | None = Query(default=None),
    ):
        try:
            return query_job_items(
                app.state.store,
                job_id,
                status_filter=status,
                error_code_filter=error_code,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/builds/{job_id}/retry")
    def api_retry_build(job_id: str):
        try:
            return retry_failed_job_idempotent(
                job_id=job_id,
                store=app.state.store,
                out_root=app.state.builds_root,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/builds/{job_id}/resume")
    def api_resume_build(job_id: str):
        try:
            existing = app.state.store.get_job(job_id)
            if existing and existing['job_type'] == 'infer_run':
                job = resume_infer_job(job_id, app.state.store)
            else:
                job = resume_interrupted_job(job_id=job_id, store=app.state.store)
            return {"job": job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Class 2b & Evidence Inspector / Export (P-TASK-07, 08, 12, P-UX-02)
    # ------------------------------------------------------------------
    @app.get("/api/infer/runs")
    def api_list_infer_runs():
        return {"runs": app.state.store.list_infer_runs(limit=50)}

    @app.post("/api/infer/run", status_code=202)
    def api_run_infer(req: InferRunRequest):
        try:
            return run_infer_with_active_version(
                input_jsonl=Path(req.input_path),
                out_dir=app.state.infer_root,
                store=app.state.store,
                no_vlm=req.no_vlm,
                max_workers=req.max_workers,
                wait=False,
            )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/infer/runs/{run_id}/units")
    def api_list_run_units(run_id: str):
        try:
            return list_run_units(run_id, app.state.store)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/evidence/{run_id}/{audit_unit_id}")
    def api_get_evidence(run_id: str, audit_unit_id: str):
        try:
            payload = get_evidence_detail(
                run_id, audit_unit_id, app.state.store, app.state.media_cache
            )
            return payload.model_dump()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/media/{run_id}/{material_id}/{page_index}")
    def api_get_media(run_id: str, material_id: str, page_index: int):
        try:
            img_path = resolve_safe_image_path(
                material_id, page_index, run_id, app.state.store, app.state.media_cache
            )
            return FileResponse(path=str(img_path))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (PermissionError, IndexError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/results/{run_id}/export")
    def api_export_results(
        run_id: str,
        fmt: Literal["csv", "jsonl"] = Query(default="csv"),
    ):
        try:
            out_path, meta = export_results(
                run_id, fmt, app.state.store, app.state.export_dir
            )
            media_type = "text/csv; charset=utf-8" if fmt == "csv" else "application/x-ndjson"
            return FileResponse(
                path=str(out_path),
                filename=out_path.name,
                media_type=media_type,
                headers={
                    "X-O2-Row-Count": str(meta["row_count"]),
                    "X-O2-Artifact-Version": str(meta["artifact_version"]),
                    "X-O2-Artifact-SHA256": str(meta["artifact_sha256"]),
                },
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Class 3: Versions (Compare, Activate, Rollback)
    # ------------------------------------------------------------------
    @app.get("/api/versions")
    def api_list_versions():
        store: StateStore = app.state.store
        return {
            "active_version": store.get_active_version(),
            "versions": store.list_versions(),
        }

    @app.post("/api/versions/compare")
    def api_compare_versions(req: VersionCompareRequest):
        try:
            res = run_version_compare(
                base_version_id=req.base_version_id,
                candidate_version_id=req.candidate_version_id,
                eval_input=Path(req.eval_input),
                base_outputs=Path(req.base_outputs),
                candidate_outputs=Path(req.candidate_outputs),
                ref_path=Path(req.references_path),
                store=app.state.store,
                reports_dir=app.state.reports_dir,
            )
            return res.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/versions/activate")
    def api_activate_version(req: VersionActivateRequest):
        try:
            ver = activate_candidate_version(
                req.version_id, app.state.store, registry_path=app.state.registry_path
            )
            return {"active_version": ver}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/versions/rollback")
    def api_rollback_version(req: VersionRollbackRequest):
        try:
            ver = rollback_to_version(
                req.target_version_id,
                req.expected_sha256,
                app.state.store,
                registry_path=app.state.registry_path,
            )
            return {"active_version": ver}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Class 4: Plugins & Isolated Evaluations
    # ------------------------------------------------------------------
    @app.get("/api/plugins")
    def api_list_plugins():
        return {"plugins": app.state.store.list_plugins()}

    @app.post("/api/plugins/{plugin_id}/toggle")
    def api_toggle_plugin(plugin_id: str, req: PluginToggleRequest):
        try:
            updated = toggle_plugin_enabled(
                plugin_id, req.enabled, app.state.store, app.state.runtime_manifest_path
            )
            return {"plugin": updated}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/evaluate/run")
    def api_run_evaluate(req: EvaluateRunRequest):
        try:
            res = run_isolated_evaluation(
                eval_input=Path(req.eval_input),
                outputs_path=Path(req.outputs_path),
                ref_path=Path(req.references_path),
                store=app.state.store,
                reports_dir=app.state.reports_dir,
                runtime_manifest_path=app.state.runtime_manifest_path,
                baseline_outputs=Path(req.baseline_outputs) if req.baseline_outputs else None,
                use_vlm=req.use_vlm,
            )
            return res.model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/evaluate/reports")
    def api_list_eval_reports():
        return {"reports": app.state.store.list_eval_reports(limit=50)}

    return app
