"""L2 Version Comparison, Candidate Activation/Rollback & Isolated Plugin Control (PM5).

Covers:
- P-TASK-09: Version compare delegating strictly to isolated `evaluate` (`version_compare`)
- P-TASK-13: Candidate activation verifying directory digest and updating active pointer
- P-TASK-14: Baseline rollback verifying expected SHA256 & restoring active pointer
- P-TASK-15: Plugin enable/disable persisted to SQLite & runtime manifest (disabled = 0 calls)
- P-UX-03 Scene 3: Structured ActionableErrorCard when any plugin crashes/times out
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from builder.version_manager import VersionRegistry
from engine.official import contracts
from engine.official.artifact_hash import path_digest
from runtime.loader import load_and_verify_build_dir
from ui.schemas import ActionableErrorCard, EvalRunResponse, NextAction, VersionComparePayload
from ui.state_store import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent


def _verify_build_dir_loadable(bdir: Path) -> dict[str, Any]:
    """Strictly verify BUILD_DIR manifest, rule hashes, and capability hashes via runtime loader (C01/C02)."""
    try:
        return load_and_verify_build_dir(bdir)
    except Exception as exc:
        raise ValueError(f"产物目录校验失败，不可执行 ({bdir.name}): {exc}") from exc


def _verify_predictions_belong_to_version(
    outputs_path: Path,
    ver: dict[str, Any] | None,
    role_label: str,
) -> None:
    """Verify prediction rows actually belong to the selected version's compiled rules & artifact_version (C03)."""
    if ver is None:
        raise ValueError(f"拒绝比较：{role_label}版本未注册，无法验证预测文件归属")
    bdir = Path(ver["artifact_dir"]).resolve()
    loaded = _verify_build_dir_loadable(bdir)
    compiled_rules = loaded.get("rules_by_key") or {}
    rule_versions: dict[str, str] = {}
    for rk, art in compiled_rules.items():
        if isinstance(art, dict):
            key_str = f"{rk[0]}@{rk[1]}" if isinstance(rk, tuple) and len(rk) == 2 else str(rk)
            rule_versions[key_str] = str(art.get("artifact_version") or "")

    rows = contracts.read_rows(outputs_path, missing_ok=False)
    if not rows:
        raise ValueError(f"拒绝比较：{role_label}预测文件为空 ({outputs_path})")

    missing_rules: set[str] = set()
    version_mismatches: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("rule_id") or "")
        rver = str(row.get("rule_version") or "")
        rk = f"{rid}@{rver}"
        if rk not in rule_versions:
            missing_rules.add(rk)
            continue
        row_av = str(row.get("artifact_version") or "").strip()
        exp_av = rule_versions[rk].strip()
        if row_av and row_av != "unloaded" and exp_av and row_av != exp_av:
            if len(version_mismatches) < 3:
                version_mismatches.append(f"{rk}(预测={row_av}, 版本={exp_av})")

    if missing_rules:
        sample = ", ".join(sorted(missing_rules)[:5])
        raise ValueError(
            f"拒绝比较：{role_label}版本 {ver['version_id']} 不包含预测中的规则 ({sample} 等共 {len(missing_rules)} 项)"
        )
    if version_mismatches:
        raise ValueError(
            f"拒绝比较：{role_label}预测文件 artifact_version 与所选版本 {ver['version_id']} 不匹配: {'; '.join(version_mismatches)}"
        )


def sync_registry_and_store(registry_path: Path, store: StateStore) -> None:
    """Synchronize existing VersionRegistry releases into SQLite without clobbering active state."""
    reg_file = Path(registry_path)
    if not reg_file.is_file():
        return
    registry = VersionRegistry(reg_file)
    data = registry._load()
    existing_active = store.get_active_version()

    for vid, entry in sorted((data.get("releases") or {}).items()):
        bdir = str(entry.get("build_dir") or "")
        if not bdir or not Path(bdir).is_dir():
            continue
        try:
            _verify_build_dir_loadable(Path(bdir))
        except ValueError:
            # C02: Never register or activate an unloadable/corrupted artifact dir
            continue
        sha = str(entry.get("root_sha256") or "")
        source_type = "iterate" if "iter" in str(entry.get("note") or "").lower() else "build"
        should_activate = (existing_active is None) and (vid == data.get("active_version_id"))
        store.upsert_version(
            version_id=vid,
            version_label=f"{vid} ({entry.get('note') or source_type})",
            artifact_dir=bdir,
            artifact_sha256=sha,
            parent_artifact_sha256=entry.get("parent_sha256"),
            source_type=source_type,
            activate=should_activate,
        )


def register_build_dir_as_version(
    *,
    build_dir: Path,
    store: StateStore,
    version_label: str = "",
    source_type: str = "build",
    activate: bool = False,
    parent_sha256: str | None = None,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """Verify sealed BUILD_DIR root digest and register into SQLite (+ optional VersionRegistry)."""
    bdir = Path(build_dir).resolve()
    if not bdir.is_dir():
        raise FileNotFoundError(f"构建产物目录不存在: {bdir}")
    _verify_build_dir_loadable(bdir)
    root_sha = path_digest(bdir)
    vid = f"rel-{root_sha[:12]}"
    if registry_path is not None:
        reg = VersionRegistry(registry_path)
        reg.register_build_release(bdir, root_sha, parent_sha256=parent_sha256, note=source_type)
        if activate:
            reg.activate_version(vid)

    return store.upsert_version(
        version_id=vid,
        version_label=version_label or f"{vid} ({source_type})",
        artifact_dir=str(bdir),
        artifact_sha256=root_sha,
        parent_artifact_sha256=parent_sha256,
        source_type=source_type,
        activate=activate,
    )


def activate_candidate_version(
    version_id: str,
    store: StateStore,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """Verify sealed artifact_sha256 before atomically switching the active version (P-TASK-13)."""
    ver = store.get_version(version_id)
    if ver is None:
        raise KeyError(f"未找到候选版本: {version_id}")

    bdir = Path(ver["artifact_dir"]).resolve()
    if not bdir.is_dir():
        raise FileNotFoundError(f"候选版本目录不存在: {bdir}")
    _verify_build_dir_loadable(bdir)
    actual_sha = path_digest(bdir)
    if actual_sha != ver["artifact_sha256"]:
        raise ValueError(
            f"拒绝激活：目录 {bdir} 哈希不匹配（期望 {ver['artifact_sha256']}，实际 {actual_sha}）"
        )

    updated = store.set_active_version(ver["version_id"])
    if registry_path is not None:
        reg = VersionRegistry(registry_path)
        reg.register_build_release(
            bdir,
            actual_sha,
            parent_sha256=ver.get("parent_artifact_sha256"),
            note=ver.get("source_type") or "candidate",
        )
        reg.activate_version(ver["version_id"])
    return updated


def rollback_to_version(
    target_version_id: str,
    expected_sha256: str | None,
    store: StateStore,
    registry_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically roll back active pointer to target baseline version & SHA256 (P-TASK-14)."""
    ver = store.get_version(target_version_id)
    if ver is None:
        raise KeyError(f"未找到目标基线版本: {target_version_id}")

    if expected_sha256 and expected_sha256.strip() != ver["artifact_sha256"]:
        raise ValueError(
            f"回滚目标哈希校验不一致：期望 {expected_sha256}，版本记录为 {ver['artifact_sha256']}"
        )

    bdir = Path(ver["artifact_dir"]).resolve()
    if not bdir.is_dir():
        raise FileNotFoundError(f"基线版本目录不存在: {bdir}")
    _verify_build_dir_loadable(bdir)
    actual_sha = path_digest(bdir)
    if actual_sha != ver["artifact_sha256"]:
        raise ValueError(
            f"基线目录完整性破坏：期望 {ver['artifact_sha256']}，实际 {actual_sha}"
        )

    updated = store.set_active_version(ver["version_id"])
    if registry_path is not None:
        reg = VersionRegistry(registry_path)
        reg.register_build_release(
            bdir,
            actual_sha,
            parent_sha256=ver.get("parent_artifact_sha256"),
            note=ver.get("source_type") or "rollback",
        )
        reg.rollback_to_version(ver["version_id"])
    return updated


def run_version_compare(
    *,
    base_version_id: str,
    candidate_version_id: str,
    eval_input: Path,
    base_outputs: Path,
    candidate_outputs: Path,
    ref_path: Path,
    store: StateStore,
    reports_dir: Path,
) -> VersionComparePayload:
    """Execute isolated `evaluate --plugin version_compare` subprocess (P-TASK-09)."""
    base_ver = store.get_version(base_version_id)
    cand_ver = store.get_version(candidate_version_id)
    base_sha = base_ver["artifact_sha256"] if base_ver else ""
    cand_sha = cand_ver["artifact_sha256"] if cand_ver else ""

    base_out_p = Path(base_outputs).resolve()
    cand_out_p = Path(candidate_outputs).resolve()
    if base_version_id != candidate_version_id and base_sha != cand_sha and base_out_p == cand_out_p:
        raise ValueError(
            f"拒绝自比：基线版本 ({base_version_id}) 与候选版本 ({candidate_version_id}) 不同，不能使用同一份预测文件 ({base_out_p.name})"
        )
    _verify_predictions_belong_to_version(base_out_p, base_ver, "基线")
    _verify_predictions_belong_to_version(cand_out_p, cand_ver, "候选")

    reports_dir = Path(reports_dir).resolve()
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_id = f"cmp-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    out_json = reports_dir / f"{report_id}_version_compare.json"

    cmd = [
        sys.executable,
        "-m",
        "eval_framework.cli_evaluate",
        "evaluate",
        "--plugin",
        "version_compare",
        "--inputs",
        str(Path(eval_input).resolve()),
        "--outputs",
        str(Path(candidate_outputs).resolve()),
        "--baseline-outputs",
        str(Path(base_outputs).resolve()),
        "--references",
        str(Path(ref_path).resolve()),
        "--out",
        str(out_json),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if not out_json.is_file():
        raise RuntimeError(
            f"version_compare 评测进程失败 (exit={proc.returncode}): {proc.stderr or proc.stdout}"
        )

    report = json.loads(out_json.read_text(encoding="utf-8"))
    if report.get("errors"):
        raise RuntimeError(f"version_compare 返回错误: {report['errors']}")

    metrics = report.get("metrics") or {}
    payload = VersionComparePayload(
        report_id=report_id,
        base_version_id=base_version_id,
        base_sha256=base_sha,
        candidate_version_id=candidate_version_id,
        candidate_sha256=cand_sha,
        fixed_count=int(metrics.get("fixed_count", 0)),
        new_error_count=int(metrics.get("regressed_count", 0)),
        unchanged_count=int(metrics.get("unchanged_count", 0)),
        diff_items=list(report.get("diagnostics") or []),
        report_path=str(out_json),
    )

    store.save_eval_report(
        report_id=report_id,
        report_type="version_compare",
        base_version_id=base_version_id,
        candidate_version_id=candidate_version_id,
        summary_json=payload.model_dump(),
        report_path=str(out_json),
    )
    return payload


def write_runtime_manifest_from_store(store: StateStore, runtime_manifest_path: Path) -> Path:
    """Serialize persisted plugin configs (including enabled=false) into JSON manifest."""
    plugins = store.list_plugins()
    manifest_entries = [
        {
            "plugin_id": p["plugin_id"],
            "plugin_version": p["version"],
            "input_schema_version": p["schema_version"],
            "entrypoint": p["entry_path"],
            "enabled": bool(p["enabled"]),
            "timeout_seconds": float(p["timeout_sec"]),
            "description": p.get("description", ""),
        }
        for p in plugins
    ]
    out_p = Path(runtime_manifest_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(
        json.dumps(manifest_entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return out_p


def toggle_plugin_enabled(
    plugin_id: str,
    enabled: bool,
    store: StateStore,
    runtime_manifest_path: Path,
) -> dict[str, Any]:
    """Toggle plugin enablement in SQLite and sync runtime manifest (P-TASK-15)."""
    updated = store.set_plugin_enabled(plugin_id, enabled)
    write_runtime_manifest_from_store(store, runtime_manifest_path)
    return updated


def run_isolated_evaluation(
    *,
    eval_input: Path,
    outputs_path: Path,
    ref_path: Path,
    store: StateStore,
    reports_dir: Path,
    runtime_manifest_path: Path,
    baseline_outputs: Path | None = None,
    use_vlm: bool = False,
) -> EvalRunResponse:
    """Run isolated `evaluate --plugin all` honoring disabled plugins & formatting faults."""
    manifest_p = write_runtime_manifest_from_store(store, runtime_manifest_path)
    reports_dir = Path(reports_dir).resolve()
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_id = f"eval-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_out_dir = reports_dir / report_id
    run_out_dir.mkdir(parents=True, exist_ok=True)
    summary_json_path = run_out_dir / "batch_summary.json"

    cmd = [
        sys.executable,
        "-m",
        "eval_framework.cli_evaluate",
        "evaluate",
        "--plugin",
        "all",
        "--manifest",
        str(manifest_p),
        "--inputs",
        str(Path(eval_input).resolve()),
        "--outputs",
        str(Path(outputs_path).resolve()),
        "--references",
        str(Path(ref_path).resolve()),
        "--out",
        str(summary_json_path),
    ]
    if baseline_outputs is not None and Path(baseline_outputs).is_file():
        cmd.extend(["--baseline-outputs", str(Path(baseline_outputs).resolve())])
    if use_vlm:
        cmd.append("--use-vlm")

    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )
    if not summary_json_path.is_file():
        raise RuntimeError(
            f"隔离评测执行失败 (exit={proc.returncode}): {proc.stderr or proc.stdout}"
        )

    summary = json.loads(summary_json_path.read_text(encoding="utf-8"))
    reports_by_plugin = summary.get("reports_by_plugin") or {}
    error_cards: list[ActionableErrorCard] = []

    for pid, prep in reports_by_plugin.items():
        errs = prep.get("errors") or []
        if errs:
            first_err = errs[0]
            pver = prep.get("plugin_version") or "1.0.0"
            err_code = str(first_err.get("code") or "PLUGIN_FAILURE").upper()
            err_detail = str(first_err.get("detail") or "评测插件执行异常")
            error_cards.append(
                ActionableErrorCard(
                    scene="plugin_failure",
                    failed_target=f"插件 {pid}@{pver}",
                    error_code=err_code,
                    reason=err_detail,
                    next_actions=[
                        NextAction(
                            label="查看其余健康插件完整报告",
                            action_type="view_healthy_plugin_reports",
                            payload={"report_id": report_id, "failed_plugin_id": pid},
                        ),
                        NextAction(
                            label=f"禁用故障插件 {pid} 并重新评测",
                            action_type="disable_plugin_and_rerun",
                            payload={"plugin_id": pid},
                        ),
                    ],
                )
            )

    active = store.get_active_version()
    payload = EvalRunResponse(
        report_id=report_id,
        report_path=str(summary_json_path),
        executed_plugins=list(summary.get("executed_plugins") or []),
        skipped_disabled_plugins=list(summary.get("skipped_disabled_plugins") or []),
        call_counts={str(k): int(v) for k, v in (summary.get("call_counts") or {}).items()},
        read_only_audit=dict(summary.get("read_only_audit") or {}),
        reports_by_plugin=reports_by_plugin,
        error_cards=error_cards,
    )
    store.save_eval_report(
        report_id=report_id,
        report_type="eval_single",
        base_version_id=active["version_id"] if active else None,
        candidate_version_id=None,
        summary_json=payload.model_dump(),
        report_path=str(summary_json_path),
    )
    return payload
