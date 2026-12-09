"""Rule-Compiler Agent loop (Generate-Verify-Retry) and DeepSeek API client.

Uses stdlib urllib.request for zero-dependency OpenAI-compatible JSON calls,
monotonic clock timing, strict JSON parsing (no duplicate keys / NaN), and
deterministic static gatekeeper validation on every attempt.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from builder.sop_validator import validate_sop_artifact
from engine.model_config import load_dotenv, resolve_role_model

DEFAULT_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "compile_sop.md"
DEFAULT_METADATA_DICT_PATH = Path(__file__).resolve().parent / "prompts" / "metadata_dictionary.md"


class DeepSeekClient:
    """Lightweight OpenAI-compatible client for DeepSeek official API."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        proxy_url: str | None = None,
        timeout: float = 180.0,
        role: str = "build",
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
        self.proxy_url = (
            proxy_url
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("HTTP_PROXY")
            or dotenv.get("HTTPS_PROXY")
            or dotenv.get("HTTP_PROXY")
            or None
        )
        self.timeout = timeout

    def _build_opener(self) -> urllib.request.OpenerDirector:
        if self.proxy_url:
            handler = urllib.request.ProxyHandler(
                {"http": self.proxy_url, "https": self.proxy_url}
            )
            return urllib.request.build_opener(handler)
        return urllib.request.build_opener()

    def list_models(self) -> list[str]:
        """Query GET {base_url}/models to verify available model IDs."""
        if not self.api_key:
            raise RuntimeError("DEEPSEEK_API_KEY 未配置")
        url = f"{self.base_url}/models"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            method="GET",
        )
        opener = self._build_opener()
        with opener.open(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [m["id"] for m in data.get("data", []) if isinstance(m, dict) and "id" in m]

    def chat_json(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        """Invoke chat completions requesting a JSON object response."""
        if not self.api_key:
            raise RuntimeError("DEEPSEEK_API_KEY 未配置")
        url = f"{self.base_url}/chat/completions"
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "seed": 42,
            "response_format": {"type": "json_object"},
        }
        payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        opener = self._build_opener()
        last_exc: Exception | None = None
        resp_data: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                if exc.code in (408, 429, 500, 502, 503, 504) and attempt < 2:
                    last_exc = exc
                    time.sleep(1.0 * (2.5 ** attempt))
                    continue
                raise RuntimeError(f"DeepSeek API HTTP {exc.code}: {err_body}") from exc
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0 * (2.5 ** attempt))
                    continue
                raise RuntimeError(f"DeepSeek API 网络或超时异常: {exc}") from exc

        if not isinstance(resp_data, dict):
            raise RuntimeError(f"DeepSeek API 请求失败: {last_exc}")

        choices = resp_data.get("choices", [])
        if not choices:
            raise RuntimeError("DeepSeek API 返回空的 choices")
        content = choices[0].get("message", {}).get("content", "")
        usage = resp_data.get("usage", {})
        return str(content), usage if isinstance(usage, dict) else {}


def _strict_object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"JSON 存在重复键: {k!r}")
        obj[k] = v
    return obj


def _strict_parse_constant(const: str) -> Any:
    raise ValueError(f"JSON 包含非法数值常量: {const}")


def _extract_json_object(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Extract and strictly parse a JSON object from LLM text response."""
    text = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_strict_object_pairs_hook,
            parse_constant=_strict_parse_constant,
        )
    except Exception as exc:
        return None, f"JSON 解析失败: {exc}"
    if not isinstance(parsed, dict):
        return None, "编译输出顶层必须为 JSON 对象"
    return parsed, None


def build_compiler_prompt(
    rule_packet: dict[str, Any],
    general_text: str,
    supplement_text: str,
    capability_catalog: list[dict[str, Any]],
    validation_errors: list[str] | None = None,
    prompt_path: Path | None = None,
) -> list[dict[str, str]]:
    """Build structured chat messages for the Rule-Compiler Agent."""
    sys_prompt = (prompt_path or DEFAULT_PROMPT_PATH).read_text(encoding="utf-8")

    # Compact capability menu (strip hashes to save tokens while preserving exact ids/schemas)
    menu = [
        {
            "cap_id": c["cap_id"],
            "version": c["version"],
            "category": c["category"],
            "description": c["description"],
            "input_schema": c["input_schema"],
            "params_schema": c["params_schema"],
        }
        for c in capability_catalog
    ]

    rule_info = {
        "rule_id": rule_packet.get("rule_id"),
        "rule_version": rule_packet.get("rule_version") or rule_packet.get("version"),
        "title": rule_packet.get("title", ""),
        "rule_text": rule_packet.get("rule_text", ""),
        "required_metadata": rule_packet.get("required_metadata", []),
        "material_role_candidates": rule_packet.get("material_role_candidates", []),
    }

    metadata_dict_text = ""
    if DEFAULT_METADATA_DICT_PATH.is_file():
        metadata_dict_text = DEFAULT_METADATA_DICT_PATH.read_text(encoding="utf-8").strip()

    user_parts = [
        "## 已注册共享能力菜单（CapabilityCard，仅允许从中选用 cap_id 与 version）",
        json.dumps(menu, ensure_ascii=False, indent=2),
        "",
        metadata_dict_text,
        "",
        "## 规则总则参考",
        general_text.strip(),
        "",
        "## 规则口径补充说明参考",
        supplement_text.strip(),
        "",
        "## 待编译规则（RuleInputPacket）",
        json.dumps(rule_info, ensure_ascii=False, indent=2),
        "",
        "请严格按照系统提示词输出纯 JSON 对象（顶层仅含 source_quotes 与 sop）。",
    ]

    messages: list[dict[str, str]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n".join(user_parts)},
    ]

    if validation_errors:
        feedback_lines = [
            "上一轮编译产物未通过确定性静态校验，请逐条修正以下全部错误并重新输出完整 JSON：",
            *[f"{i + 1}. {err}" for i, err in enumerate(validation_errors)],
        ]
        messages.append({"role": "user", "content": "\n".join(feedback_lines)})

    return messages


def _invoke_llm(llm_client: Any, messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
    if hasattr(llm_client, "chat_json"):
        res = llm_client.chat_json(messages)
        if isinstance(res, tuple) and len(res) == 2:
            return str(res[0]), res[1] if isinstance(res[1], dict) else {}
        return str(res), {}
    if callable(llm_client):
        res = llm_client(messages)
        if isinstance(res, tuple) and len(res) == 2:
            return str(res[0]), res[1] if isinstance(res[1], dict) else {}
        return str(res), {}
    raise TypeError("llm_client 必须提供 chat_json(messages) 方法或可调用")


def compile_sop_with_agent(
    rule_packet: dict[str, Any],
    general_text: str,
    supplement_text: str,
    capability_catalog: list[dict[str, Any]],
    llm_client: Any,
    max_retries: int = 2,
    prompt_path: Path | None = None,
    fallback_llm_client: Any | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]]:
    """Run Generate-Verify-Retry loop to compile a single rule into a validated SOP payload.

    Uses fast primary `llm_client` first; if `fallback_llm_client` is provided and all earlier
    attempts fail static validation, escalates to `fallback_llm_client` on the final attempt.

    Returns:
        (validated_payload_or_None, traces, last_validation_errors)
    """
    traces: list[dict[str, Any]] = []
    last_errors: list[str] = []
    total_attempts = max(1, max_retries + 1)

    for attempt in range(1, total_attempts + 1):
        use_fallback = (
            fallback_llm_client is not None
            and total_attempts > 1
            and attempt == total_attempts
        )
        active_client = fallback_llm_client if use_fallback else llm_client
        active_model = getattr(active_client, "model", None)
        messages = build_compiler_prompt(
            rule_packet=rule_packet,
            general_text=general_text,
            supplement_text=supplement_text,
            capability_catalog=capability_catalog,
            validation_errors=last_errors if attempt > 1 else None,
            prompt_path=prompt_path,
        )
        t0 = time.monotonic()
        raw_response = ""
        usage: dict[str, Any] = {}
        try:
            raw_response, usage = _invoke_llm(active_client, messages)
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
            last_errors = [f"LLM 调用异常: {exc}"]
            traces.append(
                {
                    "attempt": attempt,
                    "call_count": attempt,
                    "model": active_model,
                    "escalated_fallback": use_fallback,
                    "latency_ms": latency_ms,
                    "usage": usage,
                    "raw_response": raw_response,
                    "validation_errors": list(last_errors),
                    "passed": False,
                }
            )
            continue

        latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
        parsed, parse_err = _extract_json_object(raw_response)
        if parse_err is not None or parsed is None:
            last_errors = [parse_err or "无法解析 JSON 对象"]
            traces.append(
                {
                    "attempt": attempt,
                    "call_count": attempt,
                    "model": active_model,
                    "escalated_fallback": use_fallback,
                    "latency_ms": latency_ms,
                    "usage": usage,
                    "raw_response": raw_response,
                    "validation_errors": list(last_errors),
                    "passed": False,
                }
            )
            continue

        val_errors = validate_sop_artifact(
            payload=parsed,
            rule_packet=rule_packet,
            general_text=general_text,
            supplement_text=supplement_text,
            capability_catalog=capability_catalog,
        )
        passed = len(val_errors) == 0
        traces.append(
            {
                "attempt": attempt,
                "call_count": attempt,
                "model": active_model,
                "escalated_fallback": use_fallback,
                "latency_ms": latency_ms,
                "usage": usage,
                "raw_response": raw_response,
                "validation_errors": list(val_errors),
                "passed": passed,
            }
        )
        if passed:
            return _canonicalize_compiled_payload(parsed), traces, []
        last_errors = val_errors

    return None, traces, last_errors


def _canonicalize_compiled_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Deterministically normalize compiled SOP structure for cross-build uniformity."""
    out = dict(payload)
    if isinstance(out.get("source_quotes"), list):
        seen_q: set[str] = set()
        dedup_q: list[str] = []
        for q in out["source_quotes"]:
            if isinstance(q, str) and q not in seen_q:
                seen_q.add(q)
                dedup_q.append(q)
        out["source_quotes"] = dedup_q

    sop = out.get("sop")
    if isinstance(sop, dict):
        sop_c = dict(sop)
        if isinstance(sop_c.get("params"), dict):
            sop_c["params"] = {k: sop_c["params"][k] for k in sorted(sop_c["params"])}
        if isinstance(sop_c.get("normalization"), list):
            seen_n: set[str] = set()
            dedup_n: list[str] = []
            for x in sop_c["normalization"]:
                if isinstance(x, str) and x not in seen_n:
                    seen_n.add(x)
                    dedup_n.append(x)
            sop_c["normalization"] = dedup_n
        if isinstance(sop_c.get("checks"), list):
            norm_checks: list[Any] = []
            for chk in sop_c["checks"]:
                if isinstance(chk, dict):
                    c = dict(chk)
                    if c.get("condition") == {"op": "always_true"}:
                        c.pop("condition", None)
                    norm_checks.append(c)
                else:
                    norm_checks.append(chk)
            sop_c["checks"] = norm_checks
        out["sop"] = sop_c
    return out
