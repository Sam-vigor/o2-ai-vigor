"""Module 4: Two-layer evidence grounding evaluation plugin (L-FUNC-10 ~ L-FUNC-12).

Strictly separates:
  - Layer 1 (Pure Deterministic): Evidence reference structure & bbox validation
      * Distinctly reports missing material/page vs invalid bbox vs other structure issues
      * NEVER silently clamps or repairs invalid bboxes
  - Layer 2 (Deterministic OCR/Ref Check + Optional Independent VLM Auditor):
      * Verifies whether cited image region / reference facts truly support `fact`
      * Enforces strict cache keying by resolved file path & page_index
      * Isolates corrupt/unreadable images per unit without crashing the plugin
      * Strictly binds bbox checks to the cited ROI (never silently passes mismatched regions via full-page fallback)
      * Rejects negated/contradicted claims and key-value attribution mismatches
      * NEVER reports grounded=True merely because the image file exists
"""

from __future__ import annotations

import json
import os
import hashlib
import time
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

_BENIGN_NEG_PHRASES = (
    "未作废",
    "非作废",
    "未标注作废",
    "无作废",
    "无遮挡",
    "未遮挡",
    "未被遮挡",
    "没有被遮挡",
    "没有遮挡",
    "不遮挡",
    "未穿过",
    "无切线穿过",
    "不小于",
    "不少于",
    "不早于",
    "不晚于",
    "不超过",
    "不低于",
    "互不相同",
    "不包含通配符",
    "不含通配符",
    "不一致",
    "不相同",
)

_ABSENCE_CLAIM_RE = re.compile(
    r"(完全没有|根本没有|均没有|并未出现|未出现|未见|不存在|未印刷|未标注|缺失|缺少|为空"
    r"|没有\s*(?:出现|看到|标明|印|展示|包含|该)|not\s+present|does\s+not\s+exist|absent|missing)",
    re.IGNORECASE,
)

_KV_FACT_RE = re.compile(r"([^\s:：，,。;；]{1,16})[:：]\s*([A-Za-z0-9][A-Za-z0-9_\-./]{2,40})")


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


def _claims_absence_or_negation(fact: str) -> bool:
    cleaned = _nfkc(fact)
    for benign in _BENIGN_NEG_PHRASES:
        cleaned = cleaned.replace(benign, " ")
    return bool(_ABSENCE_CLAIM_RE.search(cleaned))


def _bbox_center_inside_or_overlaps(line_bbox: list[float], region_bbox: list[float]) -> bool:
    if not (isinstance(line_bbox, list) and len(line_bbox) == 4):
        return False
    cx = (float(line_bbox[0]) + float(line_bbox[2])) / 2.0
    cy = (float(line_bbox[1]) + float(line_bbox[3])) / 2.0
    rx1, ry1, rx2, ry2 = [float(x) for x in region_bbox]
    pad = 0.02
    if (rx1 - pad) <= cx <= (rx2 + pad) and (ry1 - pad) <= cy <= (ry2 + pad):
        return True
    ix1 = max(rx1, float(line_bbox[0]))
    iy1 = max(ry1, float(line_bbox[1]))
    ix2 = min(rx2, float(line_bbox[2]))
    iy2 = min(ry2, float(line_bbox[3]))
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area = max(1e-9, (float(line_bbox[2]) - float(line_bbox[0])) * (float(line_bbox[3]) - float(line_bbox[1])))
    return (inter / area) >= 0.45


def _parse_ocr_kv_pairs(ocr_lines: list[dict[str, Any]]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for line in ocr_lines:
        txt = _nfkc(line.get("text", ""))
        if ":" in txt or "：" in txt:
            parts = re.split(r"[:：]", txt, maxsplit=1)
            k = parts[0].strip()
            v = parts[1].strip() if len(parts) > 1 else ""
            if k and v:
                pairs.append((k, v))
    return pairs


def _check_kv_attribution(fact: str, ocr_lines: list[dict[str, Any]]) -> str | None:
    """Return error detail if fact binds a KV value to the wrong key compared to image OCR."""
    fact_kvs = _KV_FACT_RE.findall(_nfkc(fact))
    if not fact_kvs or not ocr_lines:
        return None
    ocr_kvs = _parse_ocr_kv_pairs(ocr_lines)
    if not ocr_kvs:
        return None

    for fk, fv in fact_kvs:
        cfk = _compact_for_match(fk)
        cfv = _compact_for_match(fv)
        if not cfv:
            continue
        # Check if same key appears in OCR with non-matching value(s)
        same_key_vals = [_compact_for_match(ov) for ok, ov in ocr_kvs if _compact_for_match(ok) == cfk]
        if same_key_vals and not any(cfv in ov or ov in cfv for ov in same_key_vals):
            return f"证据归属错误: 事实宣称 '{fk}: {fv}'，但图像 OCR 中该字段为 {same_key_vals}"
        # Check if token belongs exclusively to a different key in OCR
        matching_keys = {_compact_for_match(ok) for ok, ov in ocr_kvs if cfv in _compact_for_match(ov)}
        if matching_keys and not any(cfk in mk or mk in cfk for mk in matching_keys):
            return f"证据归属错误: '{fv}' 在图像 OCR 中属于字段 {sorted(matching_keys)} 而非 '{fk}'"
    return None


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


def _line_inside(line, box):
    return (len(line) == 4 and line[0] >= box[0]-0.003 and line[1] >= box[1]-0.003
            and line[2] <= box[2]+0.003 and line[3] <= box[3]+0.003)


def _literal_claim_supported(fact, lines):
    """Closed transcription grammar, not a blacklist of possible relational words.

    Every clause must be a literal OCR line or a complete key/value assertion.
    Arbitrary leftover prose (relationships, colors, counts, conditionals, etc.)
    requires independent visual verification even when every identifier occurs.
    """
    clauses = [c.strip() for c in re.split(r'[，,；;。\n]+', _nfkc(fact)) if c.strip()]
    texts = [_compact_for_match(l['text']) for l in lines]
    pairs = _parse_ocr_kv_pairs(lines)
    for clause in clauses:
        compact = _compact_for_match(clause)
        if compact in texts and re.fullmatch(r'[a-z0-9][a-z0-9_./:=-]*', compact):
            continue
        matched = False
        for key, value in pairs:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _./:=-]*', value):
                continue
            # Scope prefixes only introduce a textual field, never an object relation.
            k, v = re.escape(_compact_for_match(key)), re.escape(_compact_for_match(value))
            if re.fullmatch(r'(?:包装|标签|图中|文字)?'+k+r'(?:为|是|:)?'+v, compact):
                matched = True
                break
        if not matched:
            return False
    return bool(clauses)


def _visual_claim_verdict(client, img, fact, bbox, entry):
    key = (fact, tuple(bbox or []))
    if key not in entry['audits']:
        prompt = (
            '你是独立视觉证据核验裁判。核验下列完整陈述的所有子断言，不能仅凭型号/编号出现就确认'
            '它们的归属、连接、数量、颜色或空间关系。任一子断言与图矛盾则 contradicted，'
            '任一决定性关系不可观察则 unsupported；仅全部有可见证据才 supported。'
            '图片是完整页面，框外仅供理解上下文，不得用框外的字段替代引用区域证据。'
            f'引用区域(归一化xyxy): {bbox or "整页"}\n完整陈述: {fact}\n'
            '只输出JSON: {"verdict":"supported|contradicted|unsupported","reason":"逐项依据"}'
        )
        raw, _ = client.chat_vision_json(prompt, img, slot_name='evidence_auditor')
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            obj = {}
        entry['audits'][key] = obj
    return entry['audits'][key]


def _load_ocr_for_material(
    mat: dict[str, Any],
    input_dir: Path,
    bbox: list[float] | None,
    ocr_cache: dict[tuple[str, int], dict[str, Any]],
) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]] | None, dict[str, Any]]:
    abs_path = (input_dir / mat["relative_path"]).resolve()
    if not abs_path.is_file():
        raise FileNotFoundError(str(abs_path))

    # Cache strictly by resolved file path & page_index (never collide across different units sharing material_id)
    # Identical material bytes shared by different tasks/paths are decoded once.
    digest = hashlib.sha256(abs_path.read_bytes()).hexdigest()
    key = (digest, int(mat["page_index"]))
    entry = ocr_cache.get(key)
    if entry is None:
        img = load_material_image(abs_path, mat["media_type"], mat["page_index"], mat["material_id"])
        entry = {"image": img, "full_lines": None, "crop_lines": {}, "crop_attempted": set(), "audits": {}}
        ocr_cache[key] = entry

    img = entry["image"]
    if entry["full_lines"] is None:
        entry["full_lines"] = extract_ocr_lines(img)
    full_lines = entry["full_lines"]

    if bbox is not None:
        bkey = tuple(round(float(x), 4) for x in bbox)
        if bkey not in entry["crop_lines"]:
            # Reuse full-page OCR. A line must be wholly inside the citation; a tiny
            # overlap never makes the text outside the box valid evidence.
            entry["crop_lines"][bkey] = [
                ln for ln in full_lines if _line_inside(ln.get("bbox", []), bbox)
            ]
        return img, entry["crop_lines"][bkey], full_lines, entry

    return img, full_lines, full_lines, entry


def verify_evidence_content_grounding(
    pred: dict[str, Any],
    task: dict[str, Any],
    ref: dict[str, Any] | None,
    input_dir: Path | None,
    vlm_client: Any | None = None,
    ocr_cache: dict[tuple[str, int], dict[str, Any]] | None = None,
    l1_result: dict[str, Any] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """L2 content grounding check (deterministic ref/OCR match + optional VLM auditor)."""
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
    cache: dict[tuple[str, int], dict[str, Any]] = ocr_cache if ocr_cache is not None else {}
    task_meta_context = _compact_for_match(
        json.dumps({"metadata": task.get("metadata") or {}, "review_date": task.get("review_date")}, ensure_ascii=False)
    )

    all_confirmed = True
    used_visual = False
    details: list[str] = []

    for ev in ev_list:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('证据核验预算耗尽，剩余断言未核验')
        if vlm_client is not None and deadline is not None and hasattr(vlm_client, 'timeout'):
            # Client makes at most three attempts with 3.5s backoff in total.
            remaining = deadline - time.monotonic() - 5
            if remaining <= 1:
                raise TimeoutError('视觉核验预算不足，保留未核验状态')
            vlm_client.timeout = min(20.0, remaining / 3)
        fact = _nfkc(ev["fact"])
        fact_tokens = _extract_tokens(fact)
        is_negation_claim = _claims_absence_or_negation(fact)
        has_bbox = ev.get("bbox") is not None

        # 1. Contradiction check against optional reference facts (for positive presence claims)
        if not is_negation_claim:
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

        # 2. Deterministic image OCR check (isolating missing / corrupt files per unit)
        mat = mat_by_page.get((ev["material_id"], ev["page_index"]))
        img = None
        entry = {"audits": {}}
        roi_lines: list[dict[str, Any]] = []
        roi_ocr = ""
        full_ocr = ""
        if input_dir is not None and mat is not None:
            try:
                img, roi_lines, full_lines_maybe, entry = _load_ocr_for_material(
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
            except Exception as exc:
                return {
                    "grounded": False,
                    "content_verdict": "unsupported_unreadable_image",
                    "detail": f"材料图像损坏或无法解码 ({mat.get('relative_path')}): {exc}",
                }

        flat = [v for vals in fact_tokens.values() for v in vals]
        if (img is not None and has_bbox and flat
                and any(_compact_for_match(t) not in roi_ocr for t in flat)):
            bkey = tuple(round(float(x), 4) for x in ev['bbox'])
            if bkey not in entry['crop_attempted']:
                entry['crop_attempted'].add(bkey)
                extra = extract_ocr_lines(img, region_bbox=ev['bbox'], conf_threshold=0.0)
                entry['crop_lines'][bkey].extend(extra)
            roi_lines = entry['crop_lines'][bkey]
            roi_ocr = _compact_for_match(' '.join(l['text'] for l in roi_lines))
        active_ocr = roi_ocr if has_bbox else (roi_ocr or full_ocr)
        flat_tokens = [v for vals in fact_tokens.values() for v in vals]

        # 2a. Key-Value attribution mismatch check
        attr_err = _check_kv_attribution(fact, roi_lines)
        if attr_err:
            return {
                "grounded": False,
                "content_verdict": "attribution_mismatch",
                "detail": attr_err,
            }

        # 2b. Negation / absence claim semantic check
        if is_negation_claim:
            if flat_tokens and active_ocr:
                present_toks = [tok for tok in flat_tokens if _compact_for_match(tok) in active_ocr]
                if present_toks:
                    return {
                        "grounded": False,
                        "content_verdict": "contradicted_negation",
                        "detail": f"证据陈述否定 {present_toks} 存在，但图像 OCR 实际检测到该文本",
                    }
            # Absence cannot be deterministically confirmed by positive OCR keyword hit alone; ask VLM if enabled
            if vlm_client is not None and img is not None:
                res_obj = _visual_claim_verdict(vlm_client, img, fact, ev.get('bbox'), entry)
                verdict = res_obj.get("verdict")
                if verdict == "supported":
                    used_visual = True
                    details.append(f"独立VLM核验支持: {res_obj.get('reason', '')}")
                    continue
                return {
                    "grounded": False,
                    "content_verdict": f"vlm_{verdict or 'invalid'}",
                    "detail": str(res_obj.get("reason") or "独立VLM未确认该否定陈述"),
                }
            return {
                "grounded": False,
                "content_verdict": "unverified_absence_claim",
                "detail": "否定/缺失陈述未通过视觉核验，不可仅凭 OCR 关键词判定支持",
            }

        # 2c. Positive token verification (strictly confined to bbox when bbox is provided!)
        if flat_tokens:
            if not active_ocr:
                if has_bbox and full_ocr:
                    return {
                        "grounded": False,
                        "content_verdict": "region_mismatch",
                        "detail": f"bbox 指定区域内未读取到文字以核验 {flat_tokens}",
                    }
                details.append(f"无法读取图内文字以核验 {flat_tokens}")
            else:
                rev_date = _compact_for_match(str(task.get("review_date") or ""))
                is_metadata_claim = any(k in fact for k in ("metadata", "申报", "declared_model", "material_context"))
                extra_hay = task_meta_context if is_metadata_claim else rev_date
                target_hay = f"{active_ocr} {extra_hay}"
                missing_toks = [tok for tok in flat_tokens if _compact_for_match(tok) not in target_hay]
                if missing_toks:
                    if has_bbox and any(_compact_for_match(tok) in full_ocr for tok in missing_toks):
                        return {
                            "grounded": False,
                            "content_verdict": "region_mismatch",
                            "detail": f"证据宣称 {missing_toks} 未出现在 cited bbox 区域内（可能框选错位）",
                        }
                    return {
                        "grounded": False,
                        "content_verdict": "unsupported_by_image_ocr",
                        "detail": f"证据宣称 {missing_toks} 未在对应图像/区域 OCR 文本中出现",
                    }
                details.append(f"图内 OCR 仅证实文本出现 {flat_tokens}")
                if _literal_claim_supported(fact, roi_lines):
                    continue

        # Fact has no explicit code/date tokens: try phrase matching within active_ocr
        compact_fact = _compact_for_match(fact)
        if active_ocr and _literal_claim_supported(fact, roi_lines):
            details.append("图内 OCR 文本直接命中证据陈述")
            continue

        # 3. Optional independent VLM auditor
        if vlm_client is not None and img is not None:
            res_obj = _visual_claim_verdict(vlm_client, img, fact, ev.get('bbox'), entry)
            verdict = res_obj.get("verdict")
            if verdict == "supported":
                used_visual = True
                details.append(f"独立VLM核验支持: {res_obj.get('reason', '')}")
                continue
            return {
                "grounded": False,
                "content_verdict": f"vlm_{verdict or 'invalid'}",
                "detail": str(res_obj.get("reason") or "独立VLM未确认该证据支撑"),
            }

        all_confirmed = False
        details.append("完整断言超出文本取值核验能力；未启用独立视觉核验，关系/语义未证实")

    if all_confirmed:
        return {
            "grounded": True,
            "content_verdict": "supported_visual" if used_visual else "supported_deterministic",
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
    # Keep ONNX from creating a machine-wide thread pool for each OCR stage.
    # This is scoped to the isolated evidence worker; callers may override it.
    os.environ.setdefault('O2_OCR_THREADS', '2')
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

        vlm_client = DeepSeekVisionClient(
            role="eval_vlm",
            runtime_config=context.get("runtime_config") if isinstance(context.get("runtime_config"), dict) else None,
        )

    started = time.monotonic()
    budget = float(context.get('runtime_budget_seconds') or 240)
    ocr_cache: dict[tuple[str, int], dict[str, Any]] = {}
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
            try:
                if time.monotonic()-started >= budget:
                    raise TimeoutError('证据核验预算耗尽，保留所有单元并标记未核验')
                l2 = verify_evidence_content_grounding(
                    pred=pred,
                    task=task,
                    ref=refs_by_id.get(uid),
                    input_dir=input_dir,
                    vlm_client=vlm_client,
                    ocr_cache=ocr_cache,
                    l1_result=l1,
                    deadline=started+budget,
                )
            except TimeoutError as exc:
                l2 = {"grounded": False, "content_verdict": "unverified_budget_exhausted", "detail": str(exc)}
            except Exception as exc:
                l2 = {
                    "grounded": False,
                    "content_verdict": "unsupported_eval_error",
                    "detail": f"单条证据核验异常已隔离: {exc}",
                }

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
            "elapsed_seconds": round(time.monotonic()-started, 3),
            "unique_material_pages": len(ocr_cache),
            "crop_ocr_calls": sum(len(e['crop_attempted']) for e in ocr_cache.values()),
            "unverified_count": sum(d['content_check']['content_verdict'].startswith('unverified') for d in diagnostics),
            "budget_exhausted_count": sum(d['content_check']['content_verdict'] == 'unverified_budget_exhausted' for d in diagnostics),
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
