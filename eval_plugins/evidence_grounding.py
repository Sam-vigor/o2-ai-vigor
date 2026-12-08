"""Module 4: Two-layer evidence grounding evaluation plugin (L-FUNC-10 ~ L-FUNC-12).

Strictly separates:
  - Layer 1 (Pure Deterministic): Evidence reference structure & bbox validation
      * Distinctly reports missing material/page vs invalid bbox vs other structure issues
      * NEVER silently clamps or repairs invalid bboxes
  - Layer 2 (Deterministic OCR/Ref Check + Optional Independent VLM Auditor):
      * Verifies whether cited image region / reference facts truly support `fact`
      * NEVER reports grounded=True merely because the image file exists
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from engine.official import contracts
from runtime.vision.media_io import load_material_image
from runtime.vision.ocr_engine import crop_normalized_bbox, extract_ocr_lines

_TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("qlab_id", re.compile(r"\bQLAB-\d{4,8}\b")),
    ("model", re.compile(r"\b[A-Z]{2,6}-\d{2,6}[A-Z0-9]*\b")),
    ("batch", re.compile(r"\b\d{8}-\d{3}\b")),
    ("date", re.compile(r"\b\d{4}-\d{2}-\d{2}\b")),
    ("url", re.compile(r"https?://[^\s,，。;；]+")),
]


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).strip()


def _compact_for_match(text: str) -> str:
    s = _nfkc(text)
    return re.sub(r"\s+", "", s).lower()


def _extract_tokens(text: str) -> dict[str, list[str]]:
    norm = _nfkc(text)
    found: dict[str, list[str]] = {}
    for cat, pat in _TOKEN_PATTERNS:
        matches = [m.group(0) for m in pat.finditer(norm)]
        if matches:
            found[cat] = matches
    return found


def check_evidence_reference_structure(pred: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """L1 pure deterministic structure & reference validator (never silently repairs bboxes)."""
    valid_pages = {
        (m["material_id"], m["page_index"])
        for m in (task.get("materials") or [])
        if isinstance(m, dict) and "material_id" in m and "page_index" in m
    }
    ev_list = pred.get("evidence")
    missing_material_errors: list[dict[str, Any]] = []
    invalid_bbox_errors: list[dict[str, Any]] = []
    other_structure_errors: list[dict[str, Any]] = []

    if not isinstance(ev_list, list):
        other_structure_errors.append({"code": "invalid_evidence_array", "detail": "evidence 必须为数组"})
        return {
            "reference_valid": False,
            "missing_material_errors": missing_material_errors,
            "invalid_bbox_errors": invalid_bbox_errors,
            "other_structure_errors": other_structure_errors,
        }

    seen_encoded: set[str] = set()
    for idx, ev in enumerate(ev_list):
        if not isinstance(ev, dict):
            other_structure_errors.append({"index": idx, "code": "invalid_evidence_fields"})
            continue

        missing_keys = {"material_id", "page_index", "fact"} - set(ev.keys())
        extra_keys = set(ev.keys()) - {"material_id", "page_index", "fact", "bbox", "rule_quote"}
        if missing_keys or extra_keys:
            other_structure_errors.append({"index": idx, "code": "invalid_evidence_fields"})

        mat_id = ev.get("material_id")
        page_idx = ev.get("page_index")
        if not contracts.nonempty(mat_id, 128) or not contracts.integer(page_idx):
            missing_material_errors.append(
                {
                    "index": idx,
                    "code": "evidence_material_page_not_in_input",
                    "material_id": mat_id,
                    "page_index": page_idx,
                }
            )
        elif (mat_id, page_idx) not in valid_pages:
            missing_material_errors.append(
                {
                    "index": idx,
                    "code": "evidence_material_page_not_in_input",
                    "material_id": mat_id,
                    "page_index": page_idx,
                }
            )

        if "bbox" in ev and not contracts.bbox_ok(ev["bbox"]):
            invalid_bbox_errors.append(
                {
                    "index": idx,
                    "code": "invalid_bbox",
                    "bbox": ev["bbox"],
                }
            )

        if not contracts.nonempty(ev.get("fact")):
            other_structure_errors.append({"index": idx, "code": "blank_evidence_fact"})
        if "rule_quote" in ev and not contracts.nonempty(ev.get("rule_quote")):
            other_structure_errors.append({"index": idx, "code": "blank_rule_quote"})

        encoded = json.dumps(ev, sort_keys=True, ensure_ascii=False)
        if encoded in seen_encoded:
            other_structure_errors.append({"index": idx, "code": "duplicate_evidence"})
        seen_encoded.add(encoded)

    if (
        pred.get("execution_status") == "completed"
        and contracts.visual_evidence_required(task, pred.get("applicability"))
        and not ev_list
    ):
        other_structure_errors.append({"code": "required_visual_evidence_missing"})

    ref_valid = not (missing_material_errors or invalid_bbox_errors or other_structure_errors)
    return {
        "reference_valid": ref_valid,
        "missing_material_errors": missing_material_errors,
        "invalid_bbox_errors": invalid_bbox_errors,
        "other_structure_errors": other_structure_errors,
    }


def _load_ocr_for_material(
    mat: dict[str, Any],
    input_dir: Path,
    bbox: list[float] | None,
    ocr_cache: dict[tuple[str, int], dict[str, Any]],
) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]] | None, dict[str, Any]]:
    key = (mat["material_id"], int(mat["page_index"]))
    entry = ocr_cache.get(key)
    if entry is None:
        abs_path = (input_dir / mat["relative_path"]).resolve()
        if not abs_path.is_file():
            raise FileNotFoundError(str(abs_path))
        img = load_material_image(abs_path, mat["media_type"], mat["page_index"], mat["material_id"])
        entry = {"image": img, "full_lines": None, "crop_lines": {}}
        ocr_cache[key] = entry

    img = entry["image"]
    if bbox is not None:
        bkey = tuple(round(float(x), 4) for x in bbox)
        if bkey not in entry["crop_lines"]:
            entry["crop_lines"][bkey] = extract_ocr_lines(img, region_bbox=bbox, conf_threshold=0.0)
        crop_lines = entry["crop_lines"][bkey]
        if crop_lines:
            return img, crop_lines, entry["full_lines"], entry

    if entry["full_lines"] is None:
        entry["full_lines"] = extract_ocr_lines(img)
    full_lines = entry["full_lines"]
    return img, full_lines, full_lines, entry


def _get_full_ocr_text(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return ""
    if entry["full_lines"] is None:
        entry["full_lines"] = extract_ocr_lines(entry["image"])
    return _compact_for_match(" ".join(l["text"] for l in entry["full_lines"]))


def verify_evidence_content_grounding(
    pred: dict[str, Any],
    task: dict[str, Any],
    ref: dict[str, Any] | None,
    input_dir: Path | None,
    vlm_client: Any | None = None,
    ocr_cache: dict[tuple[str, int], tuple[Any, list[dict[str, Any]]]] | None = None,
    l1_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """L2 content grounding check (deterministic ref/OCR match + optional VLM auditor; no file-exists bypass)."""
    l1 = l1_result if l1_result is not None else check_evidence_reference_structure(pred, task)
    if not l1["reference_valid"]:
        return {
            "grounded": False,
            "content_verdict": "reference_invalid",
            "detail": "引用结构不合法，内容支撑判定不通过",
        }

    ev_list = pred.get("evidence") or []
    if (
        pred.get("execution_status") == "completed"
        and not contracts.visual_evidence_required(task, pred.get("applicability"))
        and not ev_list
    ):
        return {
            "grounded": True,
            "content_verdict": "metadata_only_valid",
            "detail": "纯元数据可判单元无需视觉证据",
        }

    if not ev_list:
        return {
            "grounded": False,
            "content_verdict": "unverified_unsupported",
            "detail": "缺少视觉证据条目",
        }

    # Check reference facts if provided in reference row
    ref_fact_texts: list[str] = []
    if isinstance(ref, dict):
        for k in ("facts", "gold_facts", "expected_facts", "evidence"):
            val = ref.get(k)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        ref_fact_texts.append(item)
                    elif isinstance(item, dict) and isinstance(item.get("fact"), str):
                        ref_fact_texts.append(item["fact"])
            elif isinstance(val, dict):
                ref_fact_texts.extend(str(v) for v in val.values() if v is not None)
    ref_tokens = _extract_tokens(" ".join(ref_fact_texts)) if ref_fact_texts else {}

    mat_by_page = {(m["material_id"], m["page_index"]): m for m in task.get("materials") or []}
    cache = ocr_cache if ocr_cache is not None else {}
    task_meta_context = _compact_for_match(
        json.dumps({"metadata": task.get("metadata") or {}, "review_date": task.get("review_date")}, ensure_ascii=False)
    )

    all_confirmed = True
    details: list[str] = []

    for ev in ev_list:
        fact = _nfkc(ev["fact"])
        fact_tokens = _extract_tokens(fact)

        # 1. Contradiction check against optional reference facts
        for cat, claimed_vals in fact_tokens.items():
            ref_vals = ref_tokens.get(cat)
            if ref_vals:
                ref_set = {v.upper() for v in ref_vals}
                if any(cv.upper() not in ref_set for cv in claimed_vals):
                    return {
                        "grounded": False,
                        "content_verdict": "contradicted_by_reference",
                        "detail": f"证据宣称 {claimed_vals} 与参考事实 {ref_vals} 矛盾",
                    }

        # 2. Deterministic image OCR check (if input_dir readable)
        mat = mat_by_page.get((ev["material_id"], ev["page_index"]))
        img = None
        roi_ocr = ""
        full_ocr = ""
        cache_entry: dict[str, Any] | None = None
        if input_dir is not None and mat is not None:
            try:
                img, roi_lines, full_lines_maybe, cache_entry = _load_ocr_for_material(
                    mat, input_dir, ev.get("bbox"), cache
                )
                roi_ocr = _compact_for_match(" ".join(l["text"] for l in roi_lines))
                if full_lines_maybe is not None:
                    full_ocr = _compact_for_match(" ".join(l["text"] for l in full_lines_maybe))
            except FileNotFoundError:
                return {
                    "grounded": False,
                    "content_verdict": "unsupported_missing_image_file",
                    "detail": f"材料文件缺失: {mat.get('relative_path')}",
                }

        # Require explicit tokens mentioned in fact to actually appear in image OCR (or task metadata/review_date when cited)
        flat_tokens = [v for vals in fact_tokens.values() for v in vals]
        if flat_tokens:
            if not (roi_ocr or full_ocr):
                all_confirmed = False
                details.append(f"无法读取图内文字以核验 {flat_tokens}")
            else:
                # Build allowed non-image token haystack (e.g. review_date or declared_model only when cited alongside image text)
                rev_date = _compact_for_match(str(task.get("review_date") or ""))
                is_metadata_claim = any(k in fact for k in ("metadata", "申报", "declared_model", "material_context"))
                extra_hay = task_meta_context if is_metadata_claim else rev_date
                target_hay = f"{roi_ocr or full_ocr} {extra_hay}"
                missing_toks = [tok for tok in flat_tokens if _compact_for_match(tok) not in target_hay]
                if missing_toks and cache_entry is not None:
                    full_ocr = _get_full_ocr_text(cache_entry)
                    target_hay = f"{full_ocr} {extra_hay}"
                    missing_toks = [tok for tok in flat_tokens if _compact_for_match(tok) not in target_hay]
                if missing_toks:
                    return {
                        "grounded": False,
                        "content_verdict": "unsupported_by_image_ocr",
                        "detail": f"证据宣称 {missing_toks} 未在对应图像/区域 OCR 文本中出现",
                    }
                details.append(f"图内 OCR 证实 {flat_tokens}")
                continue

        # Fact has no explicit code/date tokens: try phrase matching or optional VLM
        compact_fact = _compact_for_match(fact)
        if full_ocr and len(compact_fact) >= 2 and compact_fact in (roi_ocr or full_ocr):
            details.append("图内 OCR 文本直接命中证据陈述")
            continue

        # 3. Optional independent VLM auditor (only if vlm_client explicitly provided)
        if vlm_client is not None and img is not None:
            view_img = crop_normalized_bbox(img, ev["bbox"], pad_ratio=0.05) if ev.get("bbox") else img
            prompt = (
                "你是独立视觉证据核验裁判。请判断给定图像中是否真实存在且清晰支撑以下证据陈述：\n"
                f"证据陈述: {fact}\n"
                f"待核验结论: {pred.get('label')}\n"
                '仅输出纯 JSON：{"verdict": "supported"|"contradicted"|"unsupported", "reason": "简短依据"}。'
            )
            raw_txt, _ = vlm_client.chat_vision_json(prompt, view_img, slot_name="evidence_auditor")
            try:
                res_obj = json.loads(raw_txt)
            except Exception:
                res_obj = {}
            verdict = res_obj.get("verdict")
            if verdict == "supported":
                details.append(f"独立VLM核验支持: {res_obj.get('reason', '')}")
                continue
            return {
                "grounded": False,
                "content_verdict": f"vlm_{verdict or 'invalid'}",
                "detail": str(res_obj.get("reason") or "独立VLM未确认该证据支撑"),
            }

        all_confirmed = False
        details.append("确定性文本未命中且未启用独立视觉核验")

    if all_confirmed:
        return {
            "grounded": True,
            "content_verdict": "supported_deterministic",
            "detail": "; ".join(details),
        }

    return {
        "grounded": False,
        "content_verdict": "unverified_unsupported",
        "detail": "; ".join(details) if details else "无法证实证据内容真实性",
    }


def evaluate(
    inputs: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    references: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate per-unit evidence reference validity (L1) and content grounding (L2) separately."""
    tasks_by_id = {t["audit_unit_id"]: t for t in inputs if isinstance(t, dict) and "audit_unit_id" in t}
    refs_by_id = {r["audit_unit_id"]: r for r in (references or []) if isinstance(r, dict) and "audit_unit_id" in r}
    preds_by_id: dict[str, list[dict[str, Any]]] = {}
    for p in outputs or []:
        if isinstance(p, dict) and isinstance(p.get("audit_unit_id"), str):
            preds_by_id.setdefault(p["audit_unit_id"], []).append(p)

    input_dir_raw = (context or {}).get("input_dir")
    input_dir = Path(input_dir_raw) if isinstance(input_dir_raw, str) and input_dir_raw else None

    vlm_client = None
    if isinstance(context, dict) and context.get("use_vlm") is True:
        from runtime.cross_verifier import DeepSeekVisionClient

        vlm_client = DeepSeekVisionClient(model="deepseek-flash")

    ocr_cache: dict[tuple[str, int], tuple[Any, list[dict[str, Any]]]] = {}
    diagnostics: list[dict[str, Any]] = []

    target_uids = list(refs_by_id.keys()) if refs_by_id else [
        p["audit_unit_id"] for p in (outputs or []) if isinstance(p, dict) and isinstance(p.get("audit_unit_id"), str)
    ]

    ref_valid_cnt = 0
    missing_mat_cnt = 0
    invalid_bbox_cnt = 0
    grounded_cnt = 0

    for uid in target_uids:
        task = tasks_by_id.get(uid)
        rows = preds_by_id.get(uid, [])
        if task is None or len(rows) != 1:
            l1 = {
                "reference_valid": False,
                "missing_material_errors": [],
                "invalid_bbox_errors": [],
                "other_structure_errors": [{"code": "missing_or_duplicate_prediction_or_task"}],
            }
            l2 = {
                "grounded": False,
                "content_verdict": "reference_invalid",
                "detail": "缺少任务或预测行不唯一",
            }
        else:
            pred = rows[0]
            l1 = check_evidence_reference_structure(pred, task)
            l2 = verify_evidence_content_grounding(
                pred=pred,
                task=task,
                ref=refs_by_id.get(uid),
                input_dir=input_dir,
                vlm_client=vlm_client,
                ocr_cache=ocr_cache,
                l1_result=l1,
            )

        if l1["reference_valid"]:
            ref_valid_cnt += 1
        missing_mat_cnt += len(l1["missing_material_errors"])
        invalid_bbox_cnt += len(l1["invalid_bbox_errors"])
        if l2["grounded"]:
            grounded_cnt += 1

        diagnostics.append(
            {
                "audit_unit_id": uid,
                "reference_check": l1,
                "content_check": l2,
            }
        )

    total = len(target_uids)
    return {
        "plugin_id": "evidence_grounding",
        "plugin_version": "1.0.0",
        "input_schema_version": "1.3.1",
        "metrics": {
            "total_units": total,
            "reference_valid_count": ref_valid_cnt,
            "reference_valid_rate": (ref_valid_cnt / total) if total else None,
            "missing_material_count": missing_mat_cnt,
            "invalid_bbox_count": invalid_bbox_cnt,
            "grounded_count": grounded_cnt,
            "grounded_rate": (grounded_cnt / total) if total else None,
        },
        "diagnostics": diagnostics,
        "errors": [],
    }
