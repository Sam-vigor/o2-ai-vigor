"""Module 3: Controlled SoM visual grounding & exact transcription agent (ONLY Agent point in annotate).

Uses deepseek-flash native multimodal image_url input.
Strictly restricted to candidate ID selection, exact character transcription, and readability assessment.
NEVER outputs or touches global audit `label`.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import numpy as np

from engine.official import contracts
from runtime.annotate.som_pool import snap_bbox_to_foreground
from runtime.cross_verifier import _parse_json_lenient, run_closed_verification_slot
from runtime.exceptions import PerceptionToolError

VALID_READABILITY = {"readable", "unreadable"}
VALID_TARGET_KINDS = {"full_field_line", "value_only", "matrix_cell", "phrase", "other"}
CONFUSABLE_CHARS = set("O0I1l")


def build_grounding_prompt(
    target_row: dict[str, Any],
    som_pool: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build compact multimodal prompt with numbered SoM overlay image and candidate manifest."""
    compact_candidates = [
        {
            "cid": c["cid"],
            "kind": c["kind"],
            "ocr_text": c.get("ocr_text"),
            "meta": c.get("meta"),
        }
        for c in som_pool.get("candidates", [])
    ]

    system_msg = (
        "你是一个高精度视觉定位与抄字工具（仅负责选框和原样抄字，严禁输出或猜测全局合规结论 pass/reject/ambiguous）。\n"
        "严格遵守以下规则：\n"
        "1. 优先从给定的候选框编号列表（C0, C1, ...）中单选或多选（若目标为多行折行文案，可多选相邻编号）。\n"
        "   - 若目标文本行存在遮挡（灰色块或斜纹贴纸）且指令要求框选该行或其遮挡区域，优先选择 kind='merged_occluded_line' 的整行合并框。\n"
        "   - 若目标为矩阵交叉格，优先选择对应行列的 kind='matrix_cell' 候选框。\n"
        "2. 严格按照 target 指令决定输出格式：\n"
        "   - 要求“包含字段名”的完整文本行（target_kind='full_field_line'），必须原样包含字段名与字段值；\n"
        "   - 矩阵交叉格（target_kind='matrix_cell'），只输出图例对应的状态文字（如 '有记录' 或 '无记录'）；\n"
        "   - 严禁改变原文大小写、连字符、数字或标点。\n"
        "3. 若目标内容被灰色矩形块、斜纹贴纸遮挡或严重模糊导致无法确切辨认，严禁猜测文字，必须输出 raw_value=null 且 visual_readability='unreadable'。\n"
        "4. 仅当候选池中确实没有任何框对应目标时，才令 selected_cids=[] 并给出归一化粗框 fallback_bbox=[x1,y1,x2,y2]。\n"
        "5. 仅输出纯 JSON，包含且仅包含以下 5 个键：\n"
        '{"selected_cids": ["C0"], "raw_value": "原样字符串或null", "visual_readability": "readable"|"unreadable", '
        '"target_kind": "full_field_line"|"value_only"|"matrix_cell"|"phrase"|"other", "fallback_bbox": null}'
    )

    user_text = (
        f"标注目标指令 (target): {target_row['target']}\n"
        f"候选框清单 (按编号对应图中的 [C0], [C1], ...):\n"
        f"{json.dumps(compact_candidates, ensure_ascii=False)}\n"
        "请结合附带编号框的图片完成选号与原样抄字，仅输出 JSON。"
    )

    b64 = base64.b64encode(som_pool["som_image_bytes"]).decode("ascii")
    return [
        {"role": "system", "content": system_msg},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        },
    ]


def merge_selected_bboxes(
    selected_cids: list[str],
    candidates: list[dict[str, Any]],
) -> list[float] | None:
    """Deterministically compute the minimal enclosing normalized bbox of selected candidate IDs."""
    if not selected_cids:
        return None
    by_id = {c["cid"]: c for c in candidates if isinstance(c, dict) and "cid" in c}
    boxes: list[list[float]] = []
    for cid in selected_cids:
        cand = by_id.get(cid)
        if cand is not None and contracts.bbox_ok(cand.get("bbox")):
            boxes.append(cand["bbox"])
    if not boxes:
        return None
    merged = [
        round(min(b[0] for b in boxes), 6),
        round(min(b[1] for b in boxes), 6),
        round(max(b[2] for b in boxes), 6),
        round(max(b[3] for b in boxes), 6),
    ]
    return merged if contracts.bbox_ok(merged) else None


def _validate_grounding_json(parsed: dict[str, Any]) -> None:
    required = {"selected_cids", "raw_value", "visual_readability", "target_kind", "fallback_bbox"}
    missing = required - set(parsed.keys())
    if missing:
        raise ValueError(f"VLM 定位输出缺少必填字段: {sorted(missing)}")
    if not isinstance(parsed["selected_cids"], list) or not all(
        isinstance(x, str) for x in parsed["selected_cids"]
    ):
        raise ValueError("selected_cids 必须为字符串列表")
    if parsed["raw_value"] is not None and not isinstance(parsed["raw_value"], str):
        raise ValueError("raw_value 必须为字符串或 null")
    if parsed["visual_readability"] not in VALID_READABILITY:
        raise ValueError(f"非法 visual_readability: {parsed['visual_readability']!r}")
    if parsed["target_kind"] not in VALID_TARGET_KINDS:
        raise ValueError(f"非法 target_kind: {parsed['target_kind']!r}")
    fb = parsed["fallback_bbox"]
    if fb is not None and not contracts.bbox_ok(fb):
        raise ValueError(f"非法 fallback_bbox: {fb!r}")


def ground_target_with_som(
    target_row: dict[str, Any],
    som_pool: dict[str, Any],
    orig_image: np.ndarray,
    vlm_client: Any,
    max_retries: int = 1,
) -> dict[str, Any]:
    """Run controlled SoM grounding via VLM, resolve exact bbox, and optionally verify confusable chars.

    Returns Tray 3 GroundedTargetDraft.
    """
    if vlm_client is None:
        raise PerceptionToolError(
            "annotate 模块 3 需要可用的 VLM 客户端（从 runtime_config / 环境变量配置）",
            error_code="ERR_ANNOTATE_VLM_MISSING",
            stage="annotate.grounding_agent",
            retryable=False,
        )

    messages = build_grounding_prompt(target_row, som_pool)
    parsed: dict[str, Any] | None = None
    last_raw = ""
    usage: dict[str, Any] = {}

    for attempt in range(max_retries + 1):
        raw_content, usage = vlm_client.chat_json(
            messages=messages,
            temperature=0.0,
            slot_name="annotate_som_grounding",
        )
        last_raw = raw_content
        try:
            obj = _parse_json_lenient(raw_content)
            _validate_grounding_json(obj)
            known_ids = {c["cid"] for c in som_pool.get("candidates", [])}
            if any(cid not in known_ids for cid in obj["selected_cids"]):
                raise ValueError("selected_cids 含候选池不存在的编号，禁止静默丢弃部分选框")
            parsed = obj
            break
        except Exception as exc:
            if attempt >= max_retries:
                raise PerceptionToolError(
                    f"SoM 定位 VLM 输出 JSON 校验失败: {exc}",
                    error_code="ERR_ANNOTATE_VLM_BAD_JSON",
                    stage="annotate.grounding_agent",
                    retryable=False,
                    upstream_ref={
                        "annotation_id": target_row.get("annotation_id"),
                        "raw_preview": last_raw[:240],
                    },
                ) from exc

    assert parsed is not None
    selected_cids: list[str] = list(parsed["selected_cids"])
    raw_value: str | None = parsed["raw_value"]
    visual_readability: str = parsed["visual_readability"]
    target_kind: str = parsed["target_kind"]
    fallback_bbox = parsed["fallback_bbox"]

    resolved_bbox = merge_selected_bboxes(selected_cids, som_pool.get("candidates", []))
    bbox_source = "som_candidates"
    if resolved_bbox is None and fallback_bbox is not None and contracts.bbox_ok(fallback_bbox):
        resolved_bbox = snap_bbox_to_foreground(orig_image, fallback_bbox)
        bbox_source = "fallback_snapped"

    if resolved_bbox is None or not contracts.bbox_ok(resolved_bbox):
        raise PerceptionToolError(
            "SoM 定位未产出有效归一化坐标框",
            error_code="ERR_ANNOTATE_NO_VALID_BBOX",
            stage="annotate.grounding_agent",
            retryable=False,
            upstream_ref={"annotation_id": target_row.get("annotation_id")},
        )

    # Confusable character precision check on cropped high-res ROI
    char_verify_log: dict[str, Any] | None = None
    if (
        visual_readability == "readable"
        and isinstance(raw_value, str)
        and raw_value.strip()
        and target_kind != "matrix_cell"
        and any(ch in CONFUSABLE_CHARS for ch in raw_value)
    ):
        try:
            char_res = run_closed_verification_slot(
                slot_name="verify_char_exact",
                image=orig_image,
                target_bbox=resolved_bbox,
                cv_candidate={"initial_text": raw_value},
                vlm_client=vlm_client,
                extra_context={
                    "instruction": "逐字核对 O/0/I/1/l 与数字位数，必须保留字段名与冒号，严禁更改大小写或连字符"
                },
            )
            char_verify_log = char_res
            if char_res.get("status") == "unreadable":
                visual_readability = "unreadable"
                raw_value = None
            elif isinstance(char_res.get("exact_text"), str) and char_res["exact_text"].strip():
                # Adopt verified text if it stays close in structure (protects against dropping field prefix)
                verified_txt = char_res["exact_text"].strip()
                if (":" in raw_value or "：" in raw_value) and (":" not in verified_txt and "：" not in verified_txt):
                    pass  # Keep full line with field prefix if crop verifier dropped prefix
                else:
                    raw_value = verified_txt
        except PerceptionToolError as exc:
            # A failed verification cannot certify the original doubtful reading.
            raise PerceptionToolError(
                "标注字符复核失败，未将未核验旧值作为成功结果输出",
                error_code=exc.error_code, retryable=exc.retryable,
                stage="annotate.character_verification", upstream_ref=exc.to_envelope(),
            ) from exc

    if visual_readability == "unreadable":
        raw_value = None

    return {
        "annotation_id": target_row["annotation_id"],
        "audit_unit_id": target_row["audit_unit_id"],
        "material_id": target_row["material_id"],
        "page_index": target_row["page_index"],
        "selected_cids": selected_cids,
        "resolved_bbox": resolved_bbox,
        "raw_value": raw_value,
        "visual_readability": visual_readability,
        "target_kind": target_kind,
        "vlm_trace": {
            "model": getattr(vlm_client, "model", "injected_client"),
            "bbox_source": bbox_source,
            "usage": usage,
            "char_verify": char_verify_log,
        },
    }
