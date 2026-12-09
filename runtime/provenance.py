"""Identify executing perception code separately from frozen rule artifacts."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path


@lru_cache(maxsize=1)
def runtime_source_sha256() -> str:
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    digest.update((root.parent / "engine" / "model_config.py").read_bytes())
    return digest.hexdigest()


def execution_provenance(vlm_client, binder_client) -> dict:
    roles = {}
    for role, client in (("vlm", vlm_client), ("binder", binder_client)):
        roles[role] = None if client is None else {
            "client": f"{type(client).__module__}.{type(client).__qualname__}",
            "model": getattr(client, "model", "unspecified"),
            "endpoint_sha256": hashlib.sha256(str(getattr(client, "base_url", "")).encode()).hexdigest(),
        }
    info = {"runtime_source_sha256": runtime_source_sha256(), "roles": roles}
    info["cache_namespace"] = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
    return info
