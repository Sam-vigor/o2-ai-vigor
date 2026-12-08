"""M2: baseline inference runner (v6) & CaseDossier assembler (L1).

Pure deterministic. Runs infer v6 on a read-only BUILD_DIR (writing temp files to work_dir),
pairs each feedback item with its task, prediction, FactGraph, trace excerpt, compiled SOP, and
authoritative rule documents (`iterate/authority/` or an explicit `rules_dir`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from engine.official import contracts
from iterate.iterate_contracts import (
    BaselineInferenceError,
    BaselineLockSnapshot,
    CaseDossier,
    FeedbackPacket,
)
from runtime.cli_infer import run_infer_cli

DEFAULT_AUTHORITY_DIR = Path(__file__).resolve().parent / "authority"


def _load_authority_texts(
    rules_dir: Path | None = None,
) -> tuple[dict[tuple[str, str], dict[str, Any]], str]:
    """Load rule packets indexed by (rule_id, version) and combined general+supplement texts."""
    base = Path(rules_dir) if rules_dir is not None else DEFAULT_AUTHORITY_DIR

    # Support either vendored names (general.md/supplement.md/rules.jsonl) or official 01_规则包 names
    gen_path = base / "general.md"
    if not gen_path.is_file():
        gen_path = base / "规则总则.md"
    sup_path = base / "supplement.md"
    if not sup_path.is_file():
        sup_path = base / "规则口径补充说明.md"

    gen_text = gen_path.read_text(encoding="utf-8") if gen_path.is_file() else ""
    sup_text = sup_path.read_text(encoding="utf-8") if sup_path.is_file() else ""
    combined_principles = "\n\n".join(p for p in (gen_text.strip(), sup_text.strip()) if p).strip()

    rule_map: dict[tuple[str, str], dict[str, Any]] = {}
    candidate_jsonl: list[Path] = []
    if (base / "rules.jsonl").is_file():
        candidate_jsonl.append(base / "rules.jsonl")
    else:
        for name in ("基础规则版本.jsonl", "进阶规则60条.jsonl"):
            if (base / name).is_file():
                candidate_jsonl.append(base / name)

    for jp in candidate_jsonl:
        for line in jp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rid = str(obj.get("rule_id") or "").strip()
            rver = str(obj.get("version") or obj.get("rule_version") or "").strip()
            if rid and rver:
                rule_map[(rid, rver)] = obj

    return rule_map, combined_principles


def load_rule_authority_docs(
    rule_id: str,
    rule_version: str,
    rules_dir: Path | None = None,
    compiled_rule: dict[str, Any] | None = None,
) -> tuple[str, str, str, dict[str, Any] | None]:
    """Return (rule_spec_text, general_principles_text, authority_source, raw_rule_packet)."""
    rule_map, general_principles = _load_authority_texts(rules_dir)
    pkt = rule_map.get((str(rule_id), str(rule_version)))
    if pkt is not None and isinstance(pkt.get("rule_text"), str) and pkt["rule_text"].strip():
        return pkt["rule_text"].strip(), general_principles, "rule_pack_verified", pkt

    if isinstance(compiled_rule, dict) and compiled_rule.get("source_quotes"):
        quotes = "\n".join(str(q) for q in compiled_rule["source_quotes"] if q)
        if quotes.strip():
            return quotes.strip(), general_principles, "compiled_source_quotes", None

    return "", general_principles, "missing", None


def run_baseline_inference_v6(
    snapshot: BaselineLockSnapshot,
    input_path: Path,
    work_dir: Path,
    *,
    max_workers: int = 4,
    infer_fn: Callable[..., dict[str, Any]] | None = None,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Run infer v6 on read-only snapshot.base_dir across input_path, saving temp outputs in work_dir."""
    run_dir = Path(work_dir) / "baseline_run"
    run_dir.mkdir(parents=True, exist_ok=True)
    out_preds_path = run_dir / "predictions.jsonl"

    runner = infer_fn or run_infer_cli
    try:
        runner(
            input_path=Path(input_path),
            artifacts_dir=snapshot.base_dir,
            out_path=out_preds_path,
            vlm_client=vlm_client,
            binder_client=binder_client,
            use_deepseek=use_deepseek,
            max_workers=max_workers,
            verify_hashes=True,
        )
    except Exception as exc:  # noqa: BLE001
        raise BaselineInferenceError(f"基线 infer v6 执行失败: {exc}") from exc

    if not out_preds_path.is_file():
        raise BaselineInferenceError(f"基线 infer v6 未产出预测文件: {out_preds_path}")

    preds = contracts.read_rows(out_preds_path, missing_ok=False)
    trace_path = out_preds_path.with_suffix(".trace.jsonl")
    traces = contracts.read_rows(trace_path, missing_ok=True)

    tasks = contracts.read_rows(Path(input_path), missing_ok=False)
    expected_uids = {t["audit_unit_id"] for t in tasks if isinstance(t, dict) and "audit_unit_id" in t}

    preds_by_uid: dict[str, dict[str, Any]] = {
        p["audit_unit_id"]: p for p in preds if isinstance(p, dict) and "audit_unit_id" in p
    }
    missing = expected_uids - set(preds_by_uid.keys())
    if missing:
        raise BaselineInferenceError(
            f"基线 infer v6 缺少部分输入单元的预测输出: {sorted(missing)[:5]}",
            missing_count=len(missing),
        )

    fact_graphs_by_uid: dict[str, dict[str, Any]] = {}
    traces_by_uid: dict[str, dict[str, Any]] = {}
    for tr in traces:
        if not isinstance(tr, dict) or "audit_unit_id" not in tr:
            continue
        uid = tr["audit_unit_id"]
        fg = tr.get("fact_graph")
        if isinstance(fg, dict):
            fact_graphs_by_uid[uid] = fg
        traces_by_uid[uid] = {
            "trace_id": tr.get("trace_id"),
            "rule_key": tr.get("rule_key"),
            "artifact_version": tr.get("artifact_version"),
            "verdict": tr.get("verdict"),
            "error_envelope": tr.get("error_envelope"),
        }

    return preds_by_uid, fact_graphs_by_uid, traces_by_uid


def build_case_dossiers(
    feedback: FeedbackPacket,
    input_path: Path,
    snapshot: BaselineLockSnapshot,
    rules_dir: Path | None,
    work_dir: Path,
    *,
    max_workers: int = 4,
    infer_fn: Callable[..., dict[str, Any]] | None = None,
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    use_deepseek: bool = True,
) -> tuple[list[CaseDossier], dict[str, Any], dict[str, dict[str, Any]]]:
    """Run baseline inference once and assemble per-feedback CaseDossiers in exact order."""
    tasks = contracts.read_rows(Path(input_path), missing_ok=False)
    tasks_by_uid = {t["audit_unit_id"]: t for t in tasks if isinstance(t, dict) and "audit_unit_id" in t}

    preds_by_uid, fgs_by_uid, traces_by_uid = run_baseline_inference_v6(
        snapshot=snapshot,
        input_path=input_path,
        work_dir=work_dir,
        max_workers=max_workers,
        infer_fn=infer_fn,
        vlm_client=vlm_client,
        binder_client=binder_client,
        use_deepseek=use_deepseek,
    )

    completed_cnt = 0
    error_cnt = 0
    invalid_cnt = 0
    label_counts = {"pass": 0, "reject": 0, "ambiguous": 0, "null": 0}
    for uid, task in tasks_by_uid.items():
        pred = preds_by_uid.get(uid)
        if not isinstance(pred, dict) or contracts.prediction_errors(pred, task):
            invalid_cnt += 1
        elif pred.get("execution_status") == "error":
            error_cnt += 1
            label_counts["null"] += 1
        else:
            completed_cnt += 1
            lbl = pred.get("label")
            label_counts[lbl if lbl in label_counts else "null"] += 1

    baseline_summary = {
        "total_units": len(tasks_by_uid),
        "completed": completed_cnt,
        "error": error_cnt,
        "invalid": invalid_cnt,
        "label_counts": label_counts,
    }

    dossiers: list[CaseDossier] = []
    for item in feedback.items:
        uid = item.audit_unit_id
        task = tasks_by_uid.get(uid)
        pred = preds_by_uid.get(uid)
        fg = fgs_by_uid.get(uid)
        tr = traces_by_uid.get(uid)

        if task is not None:
            rid = str(task["rule_id"])
            rver = str(task["rule_version"])
            rule_rec = snapshot.rule_index.get(f"{rid}@{rver}", {})
            compiled_rule = rule_rec.get("compiled")
            compiled_sop = compiled_rule.get("sop") if isinstance(compiled_rule, dict) else None
            spec_text, gen_text, auth_src, _ = load_rule_authority_docs(
                rid, rver, rules_dir=rules_dir, compiled_rule=compiled_rule
            )
        else:
            rid = None
            rver = None
            compiled_sop = None
            _, gen_text = _load_authority_texts(rules_dir)
            spec_text = ""
            auth_src = "missing"

        dossiers.append(
            CaseDossier(
                feedback_item=item,
                unit_input=task,
                baseline_prediction=pred,
                fact_graph=fg,
                trace_excerpt=tr,
                rule_id=rid,
                rule_version=rver,
                rule_spec_text=spec_text,
                general_principles_text=gen_text,
                compiled_sop=compiled_sop,
                authority_source=auth_src,
            )
        )

    return dossiers, baseline_summary, preds_by_uid
