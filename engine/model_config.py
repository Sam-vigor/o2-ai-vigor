"""Unified config-driven model resolver for all O2 pipeline roles.

Visual roles (vlm, annotate, eval_vlm) use role-specific configuration only:
explicit > role environment > frozen role > dotenv role > governance role.
A generic text-model override must never silently replace a visual role.

Priority order for `resolve_role_model(role, runtime_config, explicit_model)`:
1. Explicit caller override (`explicit_model`, when non-empty)
2. Role-specific environment variable (`os.environ["DEEPSEEK_<ROLE>_MODEL"]`)
3. Global environment variable (`os.environ["DEEPSEEK_MODEL"]`)
4. `runtime_config["model_and_tool_config"]["roles"][role]` (per-build frozen config)
5. `runtime_config["model_and_tool_config"]["model"]`
6. Local `.env` (`DEEPSEEK_<ROLE>_MODEL` then `DEEPSEEK_MODEL`)
7. Default role mapping from `builder/default_governance.json` (fallback constants only)
8. Built-in role defaults (`_BUILTIN_ROLE_DEFAULTS`)
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_GOV_PATH = _REPO_ROOT / "builder" / "default_governance.json"
_ENV_PATH = _REPO_ROOT / ".env"

_BUILTIN_ROLE_DEFAULTS: dict[str, str] = {
    "build": "deepseek-flash",
    "build_fallback": "deepseek-v4-pro",
    "vlm": "deepseek-flash",
    "binder": "deepseek-flash",
    "annotate": "deepseek-flash",
    "iterate": "deepseek-v4-pro",
    "eval_vlm": "deepseek-flash",
}


def load_dotenv(env_path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from a local .env file without logging secrets."""
    path = env_path or _ENV_PATH
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


@lru_cache(maxsize=1)
def _load_default_governance() -> dict[str, Any]:
    if _DEFAULT_GOV_PATH.is_file():
        try:
            return json.loads(_DEFAULT_GOV_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def resolve_role_model(
    role: str,
    runtime_config: dict[str, Any] | None = None,
    explicit_model: str | None = None,
) -> str:
    """Resolve the model name for a specific stage/role strictly from config & env."""
    if isinstance(explicit_model, str) and explicit_model.strip():
        return explicit_model.strip()

    dotenv = load_dotenv()
    role_key = str(role or "default").strip().lower()
    role_env_name = f"DEEPSEEK_{role_key.upper()}_MODEL"

    role_env = os.environ.get(role_env_name)
    if isinstance(role_env, str) and role_env.strip():
        return role_env.strip()

    if role_key in {"vlm", "annotate", "eval_vlm"}:
        mtc = (runtime_config or {}).get("model_and_tool_config", runtime_config or {})
        role_model = (mtc.get("roles") or {}).get(role_key) if isinstance(mtc, dict) else None
        if isinstance(role_model, str) and role_model.strip():
            return role_model.strip()
        dotenv_role = dotenv.get(role_env_name)
        if isinstance(dotenv_role, str) and dotenv_role.strip():
            return dotenv_role.strip()
        gov_roles = (_load_default_governance().get("model_and_tool_config") or {}).get("roles") or {}
        return gov_roles.get(role_key) or _BUILTIN_ROLE_DEFAULTS[role_key]

    global_env = os.environ.get("DEEPSEEK_MODEL")
    if isinstance(global_env, str) and global_env.strip():
        return global_env.strip()

    if isinstance(runtime_config, dict):
        mtc = runtime_config.get("model_and_tool_config")
        if not isinstance(mtc, dict):
            mtc = runtime_config
        roles_map = mtc.get("roles")
        if isinstance(roles_map, dict):
            rm = roles_map.get(role_key)
            if isinstance(rm, str) and rm.strip():
                return rm.strip()
        top_m = mtc.get("model")
        if isinstance(top_m, str) and top_m.strip():
            # Respect explicit global model in custom runtime_config when per-role map is absent
            return top_m.strip()

    dotenv_role = dotenv.get(role_env_name)
    if isinstance(dotenv_role, str) and dotenv_role.strip():
        return dotenv_role.strip()

    dotenv_global = dotenv.get("DEEPSEEK_MODEL")
    if isinstance(dotenv_global, str) and dotenv_global.strip():
        return dotenv_global.strip()

    gov = _load_default_governance()
    gov_mtc = gov.get("model_and_tool_config") if isinstance(gov, dict) else {}
    if isinstance(gov_mtc, dict):
        gov_roles = gov_mtc.get("roles")
        if isinstance(gov_roles, dict) and isinstance(gov_roles.get(role_key), str):
            return gov_roles[role_key].strip()
        if isinstance(gov_mtc.get("model"), str) and gov_mtc["model"].strip():
            return gov_mtc["model"].strip()

    return _BUILTIN_ROLE_DEFAULTS.get(role_key, "deepseek-flash")
