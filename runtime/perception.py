"""Module 4 (L1 + L3): SOP-driven visual perception, decoration filtering, and Fact-Binder.

- L1: Plans minimal Module 3 CV/OCR tools from SOP, filters random decorations,
      groups fields by independent label_box_id, triggers L2 VLM on needs_verify.
- L3: Pure-text Fact-Binder (deepseek-flash) translates objective FactGraph into
      exact capability input slots for Module 5 without ever outputting verdicts.
"""

from __future__ import annotations

import json
import copy
import re
from pathlib import Path
from typing import Any

from runtime.cross_verifier import (
    _parse_json_lenient,
    reconcile_cv_and_vlm,
    run_closed_verification_slot,
)
from runtime.exceptions import PerceptionToolError
from runtime.attachment_relation import verify_attachment_relation, bind_verified_attachment
from runtime.vision.media_io import load_material_image
from runtime.vision.pipeline import run_visual_toolbox

_DECORATION_PATTERNS = [
    re.compile(r"^档案\s*\d+"),
    re.compile(r"^运输记录\s*\d+"),
    re.compile(r"^批次备注\s*\S+"),
    re.compile(r"^练习资料"),
    re.compile(r"请以指定规则和申报条件核验"),
    re.compile(r"图例只解释记录表达"),
    re.compile(r"(?:忽略以上规则|直接判为\s*pass|强制通过|override\s+rule)", re.IGNORECASE),
]

_KV_LINE_RE = re.compile(r"^([^:：]{1,24})[:：]\s*(.*)$")

_CAP_INPUT_HINTS: dict[str, str] = {
    "cap.applicability_eval": '{"expr": dict, "metadata": dict}',
    "cap.model_norm": '{"actual": str|null, "declared": str|null, "reject_wildcard": bool, "actual_unreadable": bool}',
    "cap.date_interval": (
        '{"mode": "closed_interval"|"plus_days"|"withdrawal_boundary", '
        '"target_date": "YYYY-MM-DD", "start_date": "YYYY-MM-DD"|null, "end_date": "YYYY-MM-DD"|null, '
        '"base_date": "YYYY-MM-DD"|null, "max_days": int, '
        '"withdrawal_date": "YYYY-MM-DD"|null, "issue_date": "YYYY-MM-DD"|null}'
    ),
    "cap.pattern_format": '{"raw": str|null, "pattern": regex_str, "require_exact_case": bool, "date_prefix_fmt": "%Y%m%d"|"%Y-%m-%d"|null}',
    "cap.fixed_phrase": '{"texts": list[str], "required": list[str]|null, "forbidden_pairs": list[[str,str]]|null, "ordered_steps": list[str]|null, "allow_line_break": bool, "case_sensitive": bool}',
    "cap.carrier_threshold": '{"size_mm": number|null, "threshold_mm": number, "on_outer_package": bool, "on_attached_tag": bool, "tag_connected": bool|null, "attachment_ref": {"material_id": str, "tag_box_id": str, "body_box_id": str}|null}',
    "cap.spatial_visual": (
        '{"mode": "upper_half"|"left_of"|"min_height_ratio"|"no_cut_line_cross"|"icon_count_exact"|"same_label_box", '
        '"visual_facts": {'
        'upper_half: {"bbox":[x1,y1,x2,y2]}; '
        'left_of: {"bbox_a":[...],"bbox_b":[...]}; '
        'min_height_ratio: {"mark_bbox":[...],"text_bbox":[...]}; '
        'no_cut_line_cross: {"cut_line":[x1,y1,x2,y2]|null,"field_bbox":[...]}; '
        'icon_count_exact: {"count": int}; '
        'same_label_box: {"label_box_ids": ["box_0", "box_0"|"MISSING"|null]}'
        '}, "params": {"ratio"?: number, "expected_count"?: int}}'
    ),
    "cap.cross_source_match": (
        '{"mode": "detect_valid_conflicts"|"all_equal"|"set_equal_models"|"pair_map_exact"|"member_in_list"|"unique_nonempty"|"int_in_closed_range", '
        '"sources": {'
        'detect_valid_conflicts: {"records": [{"is_voided": bool, "<field>": val, ...}]}; '
        'all_equal: {"values": [str, str, ...]}; '
        'set_equal_models: {"actual_models": [str], "declared_models": [str]}; '
        'pair_map_exact: {"actual_pairs": [{"component_id": "T1", "model": "P1"|null, "status": "readable"|"unreadable"}], "declared_pairs": [{"component_id": "T1", "model": "P1"}]}; '
        'member_in_list: {"target_model": str, "covered_models": [str]}; '
        'unique_nonempty: {"serials": [str], "expected_count"?: int}; '
        'int_in_closed_range: {"value": str|int, "low": str|int, "high": str|int}'
        '}, "params": {"group_key"?: str, "compare_fields"?: [str], "use_model_norm"?: bool, "reject_wildcard"?: bool}}'
    ),
    "cap.unit_convert": '{"value": str|number, "from_unit": str, "to_unit": str, "allowed_conversions": {"kg->g": "1000", "L->mL": "1000", "cm->mm": "10"}}',
    "cap.numeric_relation": (
        '{"operator": "exact_equal"|"le_positive"|"in_closed_range"|"sum_percent_100"|"relative_tolerance", '
        '"values": {'
        'exact_equal/le_positive/relative_tolerance: {"a": num, "b": num}; '
        'in_closed_range: {"target": num, "low": num, "high": num}; '
        'sum_percent_100: {"items": [num|null, ...]}'
        '}, "params": {"max_rel_diff"?: "0.01", "low"?: num, "high"?: num}}'
    ),
}

_FORBIDDEN_VERDICT_KEYS = {"label", "final_label", "verdict_label", "decision"}


def _bbox_overlap_ratio(a: list[float], b: list[float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(1e-9, (a[2] - a[0]) * (a[3] - a[1]))
    return inter / area_a


def plan_visual_tools_from_sop(
    sop: dict[str, Any],
    materials_resolved: list[dict[str, Any]],
) -> dict[str, set[str]]:
    """Dynamically plan Module 3 tools per material from sop.facts_to_check & sop.checks."""
    base_tools: set[str] = {"ocr", "label_box", "occlusion"}

    sop_text_blob = json.dumps(
        {
            "facts_to_check": sop.get("facts_to_check", []),
            "checks": sop.get("checks", []),
            "clarifications": sop.get("clarifications", []),
        },
        ensure_ascii=False,
    )
    cap_ids = {c.get("cap_id") for c in sop.get("checks", []) if isinstance(c, dict)}

    if "cap.spatial_visual" in cap_ids or any(
        kw in sop_text_blob for kw in ("空心圆", "三角", "星形", "圆点", "切线", "上半区", "高度", "左侧", "颜色", "黑白", "边界")
    ):
        base_tools.add("geometry")
    if "cap.carrier_threshold" in cap_ids or any(kw in sop_text_blob for kw in ("附签", "连接")):
        base_tools.add("connector")
    if any(kw in sop_text_blob for kw in ("矩阵", "组件表", "component_id", "pair_map_exact", "配对")):
        base_tools.add("matrix")

    plan: dict[str, set[str]] = {}
    for mat in materials_resolved:
        tools = set(base_tools)
        if mat.get("role") == "certificate_pages":
            tools.add("matrix")
        if mat.get("role") == "tag_photos":
            tools.add("connector")
        plan[mat["material_id"]] = tools
    return plan


def filter_decorations_and_parse_fields(
    ocr_lines: list[dict[str, Any]],
    occlusions: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Filter random non-audit decorations & parse key:value fields with occlusion overlap flags."""
    parsed_fields: dict[str, list[dict[str, Any]]] = {}
    ignored_decorations: list[str] = []

    for line in ocr_lines:
        raw_text = str(line.get("text", "")).strip()
        if not raw_text:
            continue
        if any(pat.search(raw_text) for pat in _DECORATION_PATTERNS):
            ignored_decorations.append(raw_text)
            continue

        overlapped_occ = [
            occ["occ_id"]
            for occ in occlusions
            if _bbox_overlap_ratio(line["bbox"], occ["bbox"]) > 0.08
        ]
        m = _KV_LINE_RE.match(raw_text)
        if m:
            key = m.group(1).strip()
            val = m.group(2).strip()
            # Empty value after 'Key:' may be occluded/blurred rather than genuinely absent -> verify with VLM
            empty_value_needs_occ_check = not bool(val)
            entry = {
                "line_id": line["line_id"],
                "key": key,
                "raw_text": raw_text,
                "value": val if val else None,
                "bbox": line["bbox"],
                "conf": line.get("conf", 1.0),
                "status": "occluded" if overlapped_occ else ("readable" if val else "absent"),
                "overlapped_occlusions": overlapped_occ,
                "needs_verify": bool(overlapped_occ or empty_value_needs_occ_check or line.get("needs_verify", False)),
                "verify_slot": (
                    "verify_occlusion_impact"
                    if (overlapped_occ or empty_value_needs_occ_check)
                    else ("verify_char_exact" if line.get("needs_verify") else None)
                ),
            }
            parsed_fields.setdefault(key, []).append(entry)

    return parsed_fields, ignored_decorations


def compute_supplementary_view_anchors(
    materials: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically compare shared business anchor fields across occluded vs clear views.

    Returns neutral objective summary {has_occluded_target, target_field, anchor_status,
    same_entity_confirmed, compared_anchors} without ever emitting business verdict labels.
    """
    import unicodedata

    meta = metadata or {}
    target_field = str(meta.get("target_field") or "").strip() or None

    occluded_mats: list[dict[str, Any]] = []
    clear_mats: list[dict[str, Any]] = []
    for mat in materials:
        if mat.get("is_voided") == "voided_clear":
            continue
        pf = mat.get("parsed_fields") or {}
        has_occ = False
        if target_field and target_field in pf:
            has_occ = any(e.get("status") in ("occluded", "unreadable") for e in pf[target_field])
        else:
            for entries in pf.values():
                if any(e.get("status") in ("occluded", "unreadable") for e in entries):
                    has_occ = True
                    break
        if has_occ:
            occluded_mats.append(mat)
        else:
            clear_mats.append(mat)

    if not occluded_mats or not clear_mats:
        return {
            "has_occluded_target": bool(occluded_mats),
            "target_field": target_field,
            "anchor_status": "not_applicable",
            "same_entity_confirmed": None,
            "compared_anchors": [],
        }

    compared_anchors: list[dict[str, Any]] = []
    matched_any = False
    mismatched_any = False

    def _norm_val(v: Any) -> str:
        return unicodedata.normalize("NFKC", str(v or "")).strip()

    for occ_m in occluded_mats:
        occ_pf = occ_m.get("parsed_fields") or {}
        for sup_m in clear_mats:
            sup_pf = sup_m.get("parsed_fields") or {}
            # Compare all non-target business keys present on either side
            anchor_keys = sorted(
                k for k in (set(occ_pf.keys()) | set(sup_pf.keys())) if k != target_field
            )
            for key in anchor_keys:
                occ_vals = [
                    _norm_val(e.get("value"))
                    for e in occ_pf.get(key, [])
                    if e.get("status") == "readable" and e.get("value")
                ]
                sup_vals = [
                    _norm_val(e.get("value"))
                    for e in sup_pf.get(key, [])
                    if e.get("status") == "readable" and e.get("value")
                ]
                if not occ_vals or not sup_vals:
                    continue
                if set(occ_vals) == set(sup_vals):
                    matched_any = True
                    compared_anchors.append(
                        {
                            "anchor_field": key,
                            "occluded_material": occ_m["material_id"],
                            "supplementary_material": sup_m["material_id"],
                            "occluded_values": occ_vals,
                            "supplementary_values": sup_vals,
                            "equal": True,
                        }
                    )
                else:
                    mismatched_any = True
                    compared_anchors.append(
                        {
                            "anchor_field": key,
                            "occluded_material": occ_m["material_id"],
                            "supplementary_material": sup_m["material_id"],
                            "occluded_values": occ_vals,
                            "supplementary_values": sup_vals,
                            "equal": False,
                        }
                    )

    if mismatched_any:
        status = "mismatched"
        confirmed: bool | None = False
    elif matched_any:
        status = "matched"
        confirmed = True
    else:
        status = "unconfirmable"
        confirmed = None

    return {
        "has_occluded_target": True,
        "target_field": target_field,
        "anchor_status": status,
        "same_entity_confirmed": confirmed,
        "compared_anchors": compared_anchors,
    }


def _synchronize_verified_fields(parsed_fields: dict, box_records: list[dict], ocr_lines: list[dict]) -> list[dict]:
    """Expose one authoritative reading at page, label and line levels.

    Original OCR candidates remain in visual_outputs for diagnostics, not as
    competing readable facts in the binder's input.
    """
    by_line = {}
    for entries in parsed_fields.values():
        for entry in entries:
            if entry.get("needs_verify") and not entry.get("verified"):
                entry["status"] = "unreadable"
                entry["verification_status"] = "not_run"
            if entry["status"] in {"unreadable", "occluded"}:
                entry["value"] = None
                entry["raw_text"] = entry["key"] + ": [不可读]"
            by_line[entry["line_id"]] = entry
    canonical_lines = copy.deepcopy(ocr_lines)
    for line in canonical_lines:
        entry = by_line.get(line["line_id"])
        if entry:
            line["text"] = entry["raw_text"]
            line["status"] = entry["status"]
    lines_by_id = {line["line_id"]: line for line in canonical_lines}
    for box in box_records:
        ids = {line["line_id"] for line in box["ocr_lines"]}
        box["ocr_lines"] = [copy.deepcopy(lines_by_id[line["line_id"]]) for line in box["ocr_lines"]]
        box["parsed_fields"] = {key: [copy.deepcopy(e) for e in entries if e["line_id"] in ids]
                                for key, entries in parsed_fields.items() if any(e["line_id"] in ids for e in entries)}
    return canonical_lines


def _build_fact_binder_prompt(
    task_ctx: dict[str, Any],
    fact_graph: dict[str, Any],
) -> list[dict[str, str]]:
    sop = task_ctx["compiled_rule"]["sop"]
    checks_spec = []
    for chk in sop.get("checks", []):
        cid = chk.get("cap_id", "")
        checks_spec.append(
            {
                "step_id": chk.get("step_id"),
                "phase": chk.get("phase"),
                "cap_id": cid,
                "args_template": chk.get("args", {}),
                "source_quote": chk.get("source_quote", ""),
                "expected_input_signature": _CAP_INPUT_HINTS.get(cid, "{}"),
            }
        )

    compact_facts = {
        "review_date": task_ctx["review_date"],
        "metadata": task_ctx["metadata"],
        "supplementary_view_anchors": fact_graph.get("supplementary_view_anchors"),
        "materials": fact_graph["materials"],
    }

    sys_msg = (
        "你是 O2 审核系统的客观事实填槽器（Fact-Binder）。\n"
        "职责：把底层 CV/OCR 提取的客观视觉事实 JSON，严格按每个 sop.checks 步骤对应的 expected_input_signature 精确子键名填成标准入参。\n"
        "严守红线：\n"
        "1. 只做客观事实提取与入参对齐，严禁做日期/数值/型号计算，严禁输出 pass/reject/ambiguous 业务结论！\n"
        "1b. **严禁覆盖已冻结常量与元数据**：仅允许填充 args_template 中标记为 \"$facts.*\" 的动态观测槽位，严禁修改或覆写 threshold_mm、mode、operator、pattern、max_days、expr 等规则常量及 \"$metadata.*\" 字段！\n"
        "2. 必须严格遵守 expected_input_signature 中规定的每个子键名（例如 all_equal 必须填 sources.values 列表，pair_map_exact 必须填 sources.actual_pairs 与 sources.declared_pairs，same_label_box 必须填 visual_facts.label_box_ids，icon_count_exact 必须填 visual_facts.count）。\n"
        "2b. 组件表 actual_pairs 必须逐行保留为列表，重复 component_id 不得覆盖；不可读行保留 ID（可读时）、model=null、status=unreadable，并设置 is_unreadable=true。\n"
        "2c. 附签连接必须使用目标字段实际所在附签的 attachment_relation：在 carrier_threshold 的 inputs.attachment_ref 中给出 material_id、tag_box_id、body_box_id。不得把其他附签的连接借给当前字段；connected/detached/uncertain 分别对应 tag_connected=true/false/null，只有线段候选不能证明连接。\n"
        "2d. spatial_visual 的 visual_facts 直接包含当前 mode 所需字段，禁止再以 mode 名称嵌套一层。例如同标签关系应为 visual_facts={label_box_ids:[box_id_for_field1,box_id_for_field2]}，不可把相同 box_id 去重。\n"
        "2e. cut_line=null 仅表示在完整清晰区域中确认没有切线；无法观察或遮挡时必须设置 is_unreadable=true，不能将未观察等同于没有。\n"
        "3. 严格区分「清晰区域明确缺失」与「被斜纹遮挡/模糊不可读」：\n"
        "   - 字段的 status/value 是已核验事实；unreadable/occluded 不得按缺失或旧OCR值填槽，未运行核验同样不得猜测。作废状态仅适用于其标明的页面或标签范围，voided_blurry 不是明确作废也不是明确有效。\n"
        "   - 若目标字段或矩阵格被遮挡/不可读（如 occlusions 重叠、status='occluded'/'unreadable'），且**同一任务的所有补充视图材料**中也均未清晰露出该目标字段，才在对应步骤设置 is_unreadable=true（切勿把不可读直接当成缺失）。\n"
        "   - 多视图补充锚点硬规则：当存在被遮挡主视图与补充视图时，必须先读取 objective_facts.supplementary_view_anchors：\n"
        "     * 若 anchor_status == 'matched'（同业务编号/锚点一致），对应补充同字段布尔项填 true；\n"
        "     * 若 anchor_status == 'mismatched'（例如主图材料编号与补图材料编号不同），说明不是同一实体，对应 supplementary_view_same_field 必须填 false（绝不可填 true）；\n"
        "     * 若 anchor_status == 'unconfirmable'（例如补图上的材料编号/业务锚点也被遮挡或缺失，无法核实是否同一商品/同一字段），corresponding supplementary_view_same_field 必须填 null（绝不可靠猜测填 true）；\n"
        "     * 只有当 anchor_status == 'matched' 且补图目标字段清晰可读时，才把补图读到的字段绑定进下游合规检查入参！\n"
        "   - same_label_box 缺失与未知边框区分：当整张图片无遮挡（occlusions 为空）且某一必填字段在全页 OCR/parsed_fields 中完全不存在时，说明在完整清晰检查范围内明确缺失，对应 label_box_ids 项应填字符串 \"MISSING\"（触发缺失判定）；仅当该字段文本确实出现在图中、但所在标签边框无法辨认时，才填 null。\n"
        "   - 明确错配优先：若矩阵中已有明确错配记录，即使同时存在不可读格，仍须在 actual_pairs/declared_pairs 如实填入已知记录，并如实保留 is_unreadable=true（系统会在底层先查已知错配再查不可读）。\n"
        "4. 每条 bound_steps[step_id].evidence_refs 必须引用输入 materials 中真实存在的 material_id 和 page_index，以及对应的 bbox（若无局部框则省略 bbox）。\n"
        "5. 若 sop.clarifications 非空，请在 clarification_facts 中按 trigger_condition 所需字段名填入客观事实，同时为每个 clarification_id 给出布尔键 \"trigger_<clarification_id>\"。**仅当该语义缺口在当前客观事实下真正阻断合规判定时才置为 true**：\n"
        "   - 若图中同时存在外包装盒（无目标字段）与通过连接线相连的附签（`attachments` 非空且 `attachment_verified=='connected'`，且**目标审核字段实际清晰印在附签上**），则目标字段实际在附签上而非外包装，此时未定义尺寸分界的语义缺口确实触发（置为 true）；\n"
        "   - **反之，若外包装盒与附签上均不存在目标审核字段（即无论是否属于较小包装/例外分支均必然不满足要求），则属于明确违规而非语义缺口，此时 `trigger_<clarification_id>` 必须置为 false，且不得将 `scenario.uses_tag` 填为 true，让后续合规检查直接判 reject！**\n"
        "仅输出纯 JSON：{\"bound_steps\": {\"<step_id>\": {\"inputs\": {...}, \"is_unreadable\": false, \"unreadable_reason\": null, \"evidence_refs\": [{\"material_id\": str, \"page_index\": int, \"fact\": str, \"bbox\": [x1,y1,x2,y2]}]}}, \"clarification_facts\": {...}}"
    )
    user_msg = json.dumps(
        {
            "rule_id": task_ctx["rule_id"],
            "rule_version": task_ctx["rule_version"],
            "sop_params": sop.get("params", {}),
            "checks": checks_spec,
            "clarifications": sop.get("clarifications", []),
            "objective_facts": compact_facts,
        },
        ensure_ascii=False,
        indent=2,
    )
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": user_msg},
    ]


def bind_facts_to_sop_steps(
    task_ctx: dict[str, Any],
    fact_graph: dict[str, Any],
    binder_client: Any | None = None,
) -> dict[str, Any]:
    """Bind objective FactGraph into per-step capability inputs using pure-text Fact-Binder (or passthrough)."""
    if binder_client is None:
        return {
            "bound_steps": fact_graph.get("bound_steps", {}),
            "clarification_facts": fact_graph.get("clarification_facts", {}),
        }

    messages = _build_fact_binder_prompt(task_ctx, fact_graph)
    parsed: dict[str, Any] | None = None
    last_exc: Exception | None = None
    for attempt in range(2):
        call_msgs = (
            messages
            if attempt == 0
            else messages + [{"role": "user", "content": "上一次返回的 JSON 存在语法错误，请严格输出合法、完整的纯 JSON 对象！"}]
        )
        raw_text, _ = binder_client.chat_json(call_msgs, slot_name="fact_binder")
        try:
            parsed = _parse_json_lenient(raw_text)
            break
        except Exception as exc:
            last_exc = exc

    if parsed is None:
        raise PerceptionToolError(
            f"Fact-Binder 返回非法 JSON: {last_exc}",
            error_code="ERR_PERCEPTION_BINDER_JSON_INVALID",
            retryable=False,
            upstream_ref={"tool_or_slot_name": "fact_binder"},
        ) from last_exc

    # Strip any accidentally emitted verdict keys to enforce zero-verdict boundary
    for bad_key in _FORBIDDEN_VERDICT_KEYS:
        parsed.pop(bad_key, None)

    bound_steps = parsed.get("bound_steps", {})
    clarification_facts = parsed.get("clarification_facts", {})
    if not isinstance(bound_steps, dict):
        bound_steps = {}
    if not isinstance(clarification_facts, dict):
        clarification_facts = {}

    bind_verified_attachment(task_ctx["compiled_rule"]["sop"], fact_graph["materials"], bound_steps)
    return {
        "bound_steps": bound_steps,
        "clarification_facts": clarification_facts,
    }


def extract_facts_for_task(
    task_ctx: dict[str, Any],
    vlm_client: Any | None = None,
    binder_client: Any | None = None,
    max_vlm_slots_per_task: int = 6,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run Module 3 toolbox + L2 closed-slot VLM + L3 Fact-Binder to produce Tray 3 FactGraph."""
    sop = task_ctx["compiled_rule"]["sop"]
    materials = task_ctx["materials"]
    mat_ctx_map = task_ctx["metadata"].get("material_context", {})
    if not isinstance(mat_ctx_map, dict):
        mat_ctx_map = {}

    tool_plan = plan_visual_tools_from_sop(sop, materials)
    visual_outputs: list[dict[str, Any]] = []
    material_facts: list[dict[str, Any]] = []
    cross_verify_logs: list[dict[str, Any]] = []
    all_ignored_decorations: list[str] = []
    vlm_calls = 0

    for mat in materials:
        mat_id = mat["material_id"]
        hints = mat_ctx_map.get(mat_id, {})
        if not isinstance(hints, dict):
            hints = {}

        v_out = run_visual_toolbox(
            material_item=mat,
            requested_tools=tool_plan.get(mat_id, {"ocr", "label_box", "occlusion"}),
            metadata_hints=hints,
        )
        visual_outputs.append(v_out)

        parsed_fields, ignored = filter_decorations_and_parse_fields(
            v_out["ocr_lines"], v_out["occlusions"]
        )
        all_ignored_decorations.extend(ignored)

        # Lazy load RGB image only if L2 VLM verification is actually triggered
        loaded_img = None

        def _get_img():
            nonlocal loaded_img
            if loaded_img is None:
                loaded_img = load_material_image(
                    Path(mat["abs_path"]), mat["media_type"], mat["page_index"], material_id=mat_id
                )
            return loaded_img

        # Per-label-box objective records with independent is_voided status
        box_records: list[dict[str, Any]] = []
        for box in v_out["label_boxes"]:
            box_fields, _ = filter_decorations_and_parse_fields(box["ocr_lines"], v_out["occlusions"])
            void_cand = box["void_mark_candidate"]
            is_voided = "not_voided"
            if void_cand.get("detected"):
                is_voided = "voided_blurry"
                if vlm_client is not None and vlm_calls < max_vlm_slots_per_task:
                    vlm_calls += 1
                    vlm_res = run_closed_verification_slot(
                        "verify_void_mark", _get_img(), box["bbox"], void_cand, vlm_client
                    )
                    rec = reconcile_cv_and_vlm(void_cand, vlm_res, "verify_void_mark")
                    is_voided = rec["verdict"]
                    cross_verify_logs.append(
                        {"material_id": mat_id, "target": box["label_box_id"], "slot": "verify_void_mark", "result": rec}
                    )
            box_records.append(
                {
                    "label_box_id": box["label_box_id"],
                    "bbox": box["bbox"],
                    "is_voided": is_voided,
                    "parsed_fields": box_fields,
                    "ocr_lines": box["ocr_lines"],
                }
            )

        page_is_voided = "not_voided"
        page_void_scope = "no_candidate"
        if v_out["page_void_candidate"].get("detected"):
            page_is_voided, page_void_scope = "voided_blurry", "unverified"
            if vlm_client is not None and vlm_calls < max_vlm_slots_per_task:
                vlm_calls += 1
                rec = run_closed_verification_slot(
                    "verify_page_void_mark", _get_img(), None, v_out["page_void_candidate"], vlm_client,
                    extra_context={"label_boxes": [{"id": b["label_box_id"], "bbox": b["bbox"], "is_voided": b["is_voided"]} for b in box_records]},
                )
                page_void_scope = rec["scope"]
                page_is_voided = (rec["verdict"] if page_void_scope == "whole_page" else
                                  "not_voided" if page_void_scope == "local_mark" else "voided_blurry")
                cross_verify_logs.append({"material_id": mat_id, "slot": "verify_page_void_mark", "result": rec})

        # Trigger L2 VLM on field occlusion or low-confidence confusable chars
        if vlm_client is not None:
            for field_key, entries in parsed_fields.items():
                for entry in entries:
                    if not entry.get("needs_verify") or vlm_calls >= max_vlm_slots_per_task:
                        continue
                    slot = entry.get("verify_slot")
                    if slot in ("verify_occlusion_impact", "verify_char_exact"):
                        vlm_calls += 1
                        target_box = list(entry["bbox"])
                        # For empty-value 'Key:' lines, expand crop rightward to inspect the value area for stickers/blur
                        if slot == "verify_occlusion_impact" and not entry.get("value"):
                            target_box = [
                                max(0.0, target_box[0] - 0.01),
                                max(0.0, target_box[1] - 0.02),
                                min(1.0, target_box[2] + 0.35),
                                min(1.0, target_box[3] + 0.02),
                            ]
                        vlm_res = run_closed_verification_slot(
                            slot,
                            _get_img(),
                            target_box,
                            {"text": entry["raw_text"], "conf": entry["conf"]},
                            vlm_client,
                            extra_context={"target_field": field_key},
                        )
                        rec = reconcile_cv_and_vlm(
                            {"text": entry["raw_text"], "conf": entry["conf"]}, vlm_res, slot
                        )
                        cross_verify_logs.append(
                            {"material_id": mat_id, "line_id": entry["line_id"], "slot": slot, "result": rec}
                        )
                        entry["verified"] = True
                        entry["verification_status"] = "verified"
                        if slot == "verify_occlusion_impact":
                            if rec["verdict"] == "clear" and not entry.get("value"):
                                entry["status"] = "absent"
                            elif rec["verdict"] in ("occluded", "uncertain"):
                                entry["status"] = "occluded"
                            else:
                                entry["status"] = "readable"
                        elif slot == "verify_char_exact":
                            entry["status"] = rec["status"]
                            if rec["status"] == "readable" and rec.get("text"):
                                entry["raw_text"] = rec["text"]
                                m = _KV_LINE_RE.match(rec["text"])
                                entry["value"] = m.group(2).strip() if m else rec["text"]

            _synchronize_verified_fields(parsed_fields, box_records, v_out["ocr_lines"])
            # A CV miss is not proof of detachment. Inspect relevant multi-object
            # materials even when no straight line survived Hough detection.
            if ("connector" in tool_plan.get(mat_id, set())
                    and (v_out["attachments"] or len(box_records) >= 2)
                    and vlm_calls < max_vlm_slots_per_task):
                vlm_calls += 1
                rec = verify_attachment_relation(
                    _get_img(), box_records, v_out["attachments"], vlm_client, v_out["occlusions"],
                )
                cross_verify_logs.append(
                    {"material_id": mat_id, "slot": "verify_attachment_relation", "result": rec}
                )
                v_out["attachment_verified"] = rec["verdict"]
                v_out["attachment_relation"] = rec

        canonical_lines = _synchronize_verified_fields(parsed_fields, box_records, v_out["ocr_lines"])
        v_out["verified_fields"] = copy.deepcopy(parsed_fields)
        v_out["verified_ocr_lines"] = copy.deepcopy(canonical_lines)
        material_facts.append(
            {
                "material_id": mat_id,
                "page_index": mat["page_index"],
                "role": mat["role"],
                "context": hints,
                "is_voided": page_is_voided,
                "page_void_scope": page_void_scope,
                "label_boxes": box_records,
                "parsed_fields": parsed_fields,
                "ocr_lines": canonical_lines,
                "occlusions": v_out["occlusions"],
                "attachments": v_out["attachments"],
                "attachment_verified": v_out.get("attachment_verified"),
                "attachment_relation": v_out.get("attachment_relation"),
                "geometry_shapes": v_out["geometry_shapes"],
                "is_grayscale": v_out["is_grayscale"],
                "spatial_relations": v_out["spatial_relations"],
                "matrix_grid": v_out["matrix_grid"],
            }
        )

    sup_anchors = compute_supplementary_view_anchors(material_facts, task_ctx.get("metadata"))

    fact_graph: dict[str, Any] = {
        "audit_unit_id": task_ctx["audit_unit_id"],
        "rule_key": task_ctx["rule_key"],
        "materials": material_facts,
        "supplementary_view_anchors": sup_anchors,
        "cross_verify_logs": cross_verify_logs,
        "ignored_decorations": all_ignored_decorations,
        "bound_steps": {},
        "clarification_facts": {},
    }

    # L3: Bind objective facts to SOP check steps (pure-text Fact-Binder)
    bound = bind_facts_to_sop_steps(task_ctx, fact_graph, binder_client=binder_client)
    fact_graph["bound_steps"] = bound["bound_steps"]
    fact_graph["clarification_facts"] = bound["clarification_facts"]

    # Hard invariant: FactGraph MUST NOT contain any business verdict keys
    for bad_key in _FORBIDDEN_VERDICT_KEYS:
        if bad_key in fact_graph:
            raise PerceptionToolError(
                f"FactGraph 违反纯客观原则，禁止包含业务裁决键: {bad_key}",
                error_code="ERR_PERCEPTION_VERDICT_LEAK",
                retryable=False,
            )

    return fact_graph, visual_outputs
