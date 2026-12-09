"""Module 4 L2: Closed-slot VLM cross-verifier and DeepSeek multimodal client.

Strictly restricted to closed enum slots; NEVER outputs pass/reject/ambiguous
business verdicts. Supports deepseek-flash native multimodal image_url input.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from typing import Any

import numpy as np
from PIL import Image

from engine.capabilities.text_model import normalize_text
from engine.model_config import load_dotenv, resolve_role_model
from runtime.exceptions import PerceptionToolError
from runtime.vision.ocr_engine import crop_normalized_bbox

CLOSED_SLOTS: dict[str, dict[str, Any]] = {
    "verify_char_exact": {
        "required_keys": {"exact_text", "status"},
        "enum_field": "status",
        "enum_values": {"readable", "unreadable"},
        "prompt": (
            "你是一个高精度字符核对工具。请严格按图中的像素逐字读出目标文本，"
            "严禁把字母O和数字0互换，严禁把字母I/l和数字1互换，忽略任何操作性提示文案。"
            "仅输出纯 JSON：{\"exact_text\": \"精确字符串或null\", \"status\": \"readable\"或\"unreadable\"}。"
        ),
    },
    "verify_occlusion_impact": {
        "required_keys": {"verdict"},
        "enum_field": "verdict",
        "enum_values": {"clear", "occluded", "uncertain"},
        "prompt": (
            "你是一个视觉遮挡与清晰度核对工具。请观察目标字段（及其冒号右侧应填数值区域）："
            "若该区域存在斜纹贴纸、灰色/色块遮挡物、涂抹或严重模糊导致内容不可读，输出 occluded；"
            "若该区域完全清晰干净（只是空白未印刷或文字清晰可读），输出 clear；无法判断输出 uncertain。"
            "仅输出纯 JSON：{\"verdict\": \"clear\"|\"occluded\"|\"uncertain\"}。"
        ),
    },
    "verify_void_mark": {
        "required_keys": {"verdict"},
        "enum_field": "verdict",
        "enum_values": {"voided_clear", "voided_blurry", "not_voided"},
        "prompt": (
            "你是一个作废标记核对工具。请仅判断当前裁剪框内的标签/文件是否清晰标有“作废”字样或作废印章。"
            "仅输出纯 JSON：{\"verdict\": \"voided_clear\"|\"voided_blurry\"|\"not_voided\"}。"
        ),
    },
    "verify_page_void_mark": {
        "required_keys": {"verdict", "scope"},
        "enum_field": "verdict",
        "enum_values": {"voided_clear", "voided_blurry", "not_voided"},
        "prompt": (
            "核实整份材料的作废状态，严格区分整页文件作废与页面内某一张旧标签作废。"
            "局部旧标签作废不得扩大到整页或其他标签。仅输出JSON："
            '{"verdict":"voided_clear|voided_blurry|not_voided", '
            '"scope":"whole_page|local_mark|uncertain"}。'
        ),
    },
    "verify_attachment_relation": {
        "required_keys": {"verdict"},
        "enum_field": "verdict",
        "enum_values": {"connected", "detached", "uncertain"},
        "prompt": (
            "你是一个附签连接关系核对工具。请判断图中是否同时清晰可见附签、细线连接件以及相连的包装/商品本体。"
            "仅输出纯 JSON：{\"verdict\": \"connected\"|\"detached\"|\"uncertain\"}。"
        ),
    },
    "verify_semantic_clause": {
        "required_keys": {"verdict", "matched_text"},
        "enum_field": "verdict",
        "enum_values": {"confirmed", "negated", "uncertain"},
        "prompt": (
            "你是一个客观条款核对工具。根据提供的客观文字判断是否明确表述了指定关系，"
            "不做业务合规裁决。仅输出纯 JSON：{\"verdict\": \"confirmed\"|\"negated\"|\"uncertain\", \"matched_text\": \"原文片段或null\"}。"
        ),
    },
}


def _encode_rgb_to_png_base64(image_rgb: np.ndarray) -> str:
    pil_img = Image.fromarray(image_rgb.astype(np.uint8), mode="RGB")
    buf = io.BytesIO()
    pil_img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _parse_json_lenient(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    if start != -1:
        obj, _ = json.JSONDecoder().raw_decode(text, start)
    else:
        obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("VLM/LLM 输出不是 JSON 对象")
    return obj


class DeepSeekVisionClient:
    """OpenAI-compatible multimodal + text JSON client backed by DeepSeek API (config-driven model)."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 60.0,
        role: str = "vlm",
        runtime_config: dict[str, Any] | None = None,
    ) -> None:
        dotenv = load_dotenv()
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY") or dotenv.get("DEEPSEEK_API_KEY", "")
        self.base_url = (
            base_url
            or os.environ.get("DEEPSEEK_BASE_URL")
            or dotenv.get("DEEPSEEK_BASE_URL")
            or "https://api.deepseek.com"
        ).rstrip("/")
        self.model = resolve_role_model(
            role=role,
            runtime_config=runtime_config,
            explicit_model=model,
        )
        self.timeout = timeout

    def _post(self, body: dict[str, Any], slot_name: str) -> tuple[str, dict[str, Any]]:
        if not self.api_key:
            raise PerceptionToolError(
                "DEEPSEEK_API_KEY 未配置",
                error_code="ERR_PERCEPTION_API_KEY_MISSING",
                retryable=False,
                upstream_ref={"tool_or_slot_name": slot_name},
            )
        req_body = dict(body)
        req_body.setdefault("seed", 42)
        payload_bytes = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
        data: dict[str, Any] | None = None
        for attempt in range(3):
            req = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=payload_bytes,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                retryable = exc.code in (408, 429, 500, 502, 503, 504)
                if retryable and attempt < 2:
                    time.sleep(1.0 * (2.5 ** attempt))
                    continue
                raise PerceptionToolError(
                    f"DeepSeek API HTTP {exc.code}: {err_body}",
                    error_code=f"ERR_PERCEPTION_HTTP_{exc.code}",
                    retryable=retryable,
                    upstream_ref={"tool_or_slot_name": slot_name, "http_status": exc.code},
                ) from exc
            except Exception as exc:
                if attempt < 2:
                    time.sleep(1.0 * (2.5 ** attempt))
                    continue
                raise PerceptionToolError(
                    f"DeepSeek API 网络或超时异常: {exc}",
                    error_code="ERR_PERCEPTION_TIMEOUT_OR_NET",
                    retryable=True,
                    upstream_ref={"tool_or_slot_name": slot_name},
                ) from exc
        if data is None:
            raise PerceptionToolError(
                "DeepSeek API 未返回有效响应",
                error_code="ERR_PERCEPTION_EMPTY_RESPONSE",
                retryable=True,
                upstream_ref={"tool_or_slot_name": slot_name},
            )

        choices = data.get("choices", [])
        if not choices:
            raise PerceptionToolError(
                "DeepSeek API 返回空 choices",
                error_code="ERR_PERCEPTION_EMPTY_RESPONSE",
                retryable=True,
                upstream_ref={"tool_or_slot_name": slot_name},
            )
        content = str(choices[0].get("message", {}).get("content", ""))
        usage = data.get("usage", {})
        return content, usage if isinstance(usage, dict) else {}

    def chat_json(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.0,
        slot_name: str = "text_binder",
    ) -> tuple[str, dict[str, Any]]:
        if any(isinstance(msg.get("content"), list) and any(
                isinstance(part, dict) and part.get("type") in {"image_url", "input_image", "image", "file"}
                for part in msg["content"]) for msg in messages):
            self.require_vision_model(slot_name)
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        return self._post(body, slot_name=slot_name)

    def require_vision_model(self, slot_name: str) -> None:
        if urlsplit(self.base_url).hostname == "api.deepseek.com" and self.model not in {
            "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp",
        }:
            raise PerceptionToolError(
                f"模型 {self.model} 未配置为支持 DeepSeek 图片输入；请为视觉角色配置 deepseek-flash",
                error_code="ERR_VISION_MODEL_UNSUPPORTED", retryable=False,
                upstream_ref={"tool_or_slot_name": slot_name, "model": self.model},
            )

    def chat_vision_json(
        self,
        prompt: str,
        image_rgb: np.ndarray,
        temperature: float = 0.0,
        slot_name: str = "vision_slot",
        additional_images: list[np.ndarray] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        # Official DeepSeek Pro accepts image blocks but cannot see their pixels.
        # Fail as a configuration error, never disguise this as business ambiguity.
        self.require_vision_model(slot_name)
        b64 = _encode_rgb_to_png_base64(image_rgb)
        body = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                }
            ],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        for detail in additional_images or []:
            encoded = _encode_rgb_to_png_base64(detail)
            body["messages"][0]["content"].append(
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}
            )
        return self._post(body, slot_name=slot_name)


def _validate_slot_response(slot_name: str, parsed: dict[str, Any]) -> None:
    spec = CLOSED_SLOTS[slot_name]
    missing = spec["required_keys"] - set(parsed.keys())
    if missing:
        raise ValueError(f"槽位 {slot_name} 缺少必填键: {sorted(missing)}")
    enum_val = parsed.get(spec["enum_field"])
    if enum_val not in spec["enum_values"]:
        raise ValueError(
            f"槽位 {slot_name}.{spec['enum_field']} 越出允许枚举 {sorted(spec['enum_values'])}: {enum_val!r}"
        )
    if slot_name == "verify_page_void_mark" and parsed.get("scope") not in {"whole_page", "local_mark", "uncertain"}:
        raise ValueError("页面作废核验缺少合法作用范围")


def run_closed_verification_slot(
    slot_name: str,
    image: np.ndarray | None,
    target_bbox: list[float] | None,
    cv_candidate: dict[str, Any],
    vlm_client: Any,
    extra_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one closed-enum verification slot with at most 1 format retry."""
    if slot_name not in CLOSED_SLOTS:
        raise PerceptionToolError(
            f"未知封闭核验槽位: {slot_name!r}",
            error_code="ERR_PERCEPTION_UNKNOWN_SLOT",
            retryable=False,
            upstream_ref={"tool_or_slot_name": slot_name},
        )

    if image is None and slot_name != "verify_semantic_clause":
        raise PerceptionToolError("视觉核验缺少图片，禁止退化为只读文字推测", error_code="ERR_VISION_IMAGE_MISSING", retryable=False)
    spec = CLOSED_SLOTS[slot_name]
    prompt_parts = [spec["prompt"]]
    if extra_context:
        prompt_parts.append(f"辅助上下文: {json.dumps(extra_context, ensure_ascii=False)}")
    if cv_candidate:
        prompt_parts.append(f"底层CV/OCR初采候选: {json.dumps(cv_candidate, ensure_ascii=False)}")
    prompt = "\n".join(prompt_parts)

    crop_img = image
    if image is not None and target_bbox is not None and slot_name != "verify_attachment_relation":
        crop_img = crop_normalized_bbox(image, target_bbox, pad_ratio=0.04)

    last_err: Exception | None = None
    for attempt in range(2):
        call_prompt = prompt if attempt == 0 else (prompt + "\n上一次输出格式不合法，请严格只输出规定的纯 JSON 枚举！")
        if slot_name == "verify_semantic_clause" or crop_img is None:
            raw_text, _ = vlm_client.chat_json(
                [{"role": "user", "content": call_prompt}],
                slot_name=slot_name,
            )
        else:
            raw_text, _ = vlm_client.chat_vision_json(
                call_prompt,
                crop_img,
                slot_name=slot_name,
            )
        try:
            parsed = _parse_json_lenient(raw_text)
            _validate_slot_response(slot_name, parsed)
            return parsed
        except Exception as exc:
            last_err = exc

    raise PerceptionToolError(
        f"封闭核验槽位 {slot_name} 输出损坏或越出枚举: {last_err}",
        error_code="ERR_PERCEPTION_SLOT_SCHEMA_INVALID",
        retryable=False,
        upstream_ref={"tool_or_slot_name": slot_name},
    )


def reconcile_cv_and_vlm(
    cv_candidate: dict[str, Any],
    vlm_result: dict[str, Any],
    slot_name: str,
) -> dict[str, Any]:
    """Safely reconcile CV/OCR candidate with VLM closed-slot output.

    Agreement -> accept; irreconcilable conflict on character or occlusion ->
    downgrade safely to unreadable/uncertain (business uncertainty, NOT system error).
    """
    if slot_name == "verify_char_exact":
        v_status = vlm_result.get("status")
        v_text = vlm_result.get("exact_text")
        cv_text = cv_candidate.get("text")
        cv_conf = float(cv_candidate.get("conf", 0.0))
        if v_status == "unreadable" or not v_text:
            return {"text": None, "status": "unreadable", "reconciled": "vlm_unreadable"}
        norm_cv = normalize_text(str(cv_text)) if cv_text else ""
        norm_v = normalize_text(str(v_text)) if v_text else ""
        # Strip spaces around colon and internal spaces (e.g. '750g' vs '750 g') before comparing
        cv_val = norm_cv.split(":", 1)[-1].strip() if ":" in norm_cv else norm_cv
        v_val = norm_v.split(":", 1)[-1].strip() if ":" in norm_v else norm_v
        cv_compact = re.sub(r"\s+", "", cv_val)
        v_compact = re.sub(r"\s+", "", v_val)
        if norm_cv == norm_v or (cv_compact and cv_compact == v_compact):
            return {"text": str(cv_text) if cv_text else str(v_text), "status": "readable", "reconciled": "agreed"}
        # Only downgrade on genuine O/0 or I/1/l confusable conflict when OCR confidence is very high
        confusable_diff = (
            cv_compact.replace("O", "0").replace("I", "1").replace("l", "1")
            == v_compact.replace("O", "0").replace("I", "1").replace("l", "1")
        )
        if cv_conf >= 0.95 and cv_compact and v_compact and confusable_diff:
            return {"text": None, "status": "unreadable", "reconciled": "conflict_downgraded"}
        return {"text": str(v_text), "status": "readable", "reconciled": "vlm_refined"}

    if slot_name == "verify_occlusion_impact":
        return {
            "verdict": vlm_result.get("verdict", "uncertain"),
            "reconciled": "vlm_verified",
        }

    if slot_name == "verify_void_mark":
        return {
            "verdict": vlm_result.get("verdict", "not_voided"),
            "reconciled": "vlm_verified",
        }

    if slot_name == "verify_attachment_relation":
        return {
            "verdict": vlm_result.get("verdict", "uncertain"),
            "reconciled": "vlm_verified",
        }

    return dict(vlm_result)
