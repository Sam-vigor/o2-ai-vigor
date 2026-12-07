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

DEFAULT_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "compile_sop.md"


def load_dotenv(env_path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from a local .env file into a dict (does not log secrets)."""
    path = env_path or (Path(__file__).resolve().parent.parent / ".env")
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


class DeepSeekClient:
    """Lightweight OpenAI-compatible client for DeepSeek official API."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        proxy_url: str | None = None,
        timeout: float = 180.0,
    ) -> None:
        dotenv = load_dotenv()
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY") or dotenv.get("DEEPSEEK_API_KEY", "")
        self.base_url = (
            base_url
            or os.environ.get("DEEPSEEK_BASE_URL")
            or dotenv.get("DEEPSEEK_BASE_URL")
            or "https://api.deepseek.com"
        ).rstrip("/")
        self.model = (
            model
            or os.environ.get("DEEPSEEK_MODEL")
            or dotenv.get("DEEPSEEK_MODEL")
            or "deepseek-v4-pro"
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
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"DeepSeek API HTTP {exc.code}: {err_body}") from exc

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

    user_parts = [
        "## 已注册共享能力菜单（CapabilityCard，仅允许从中选用 cap_id 与 version）",
        json.dumps(menu, ensure_ascii=False, indent=2),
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
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]]:
    """Run Generate-Verify-Retry loop to compile a single rule into a validated SOP payload.

    Returns:
        (validated_payload_or_None, traces, last_validation_errors)
    """
    traces: list[dict[str, Any]] = []
    last_errors: list[str] = []
    total_attempts = max(1, max_retries + 1)

    for attempt in range(1, total_attempts + 1):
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
            raw_response, usage = _invoke_llm(llm_client, messages)
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
            last_errors = [f"LLM 调用异常: {exc}"]
            traces.append(
                {
                    "attempt": attempt,
                    "call_count": attempt,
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
                "latency_ms": latency_ms,
                "usage": usage,
                "raw_response": raw_response,
                "validation_errors": list(val_errors),
                "passed": passed,
            }
        )
        if passed:
            return parsed, traces, []
        last_errors = val_errors

    return None, traces, last_errors
