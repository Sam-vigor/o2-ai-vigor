"""Module 1: Verified BUILD_DIR loader and task context resolver (Tray 1).

Enforces:
- Non-symlink checks & official artifact_hash.path_digest verification on BUILD_DIR
- Exact (rule_id, rule_version) binding without fallback to latest version (B-BUILD-03)
- Official contracts.input_errors & contracts.safe_relative path escape blocking
- Version-isolated cache key incorporating (rule_id, rule_version, artifact_sha256, materials_digest)
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
from pathlib import Path
from typing import Any, Callable

from engine.official import contracts
from engine.official.artifact_hash import digest_bytes, digest_obj, path_digest
from runtime.exceptions import (
    ArtifactBindingError,
    InputContractError,
    MediaIOError,
)

_FROZEN_CAP_LOAD_LOCK = threading.RLock()


def _check_regular_file(path: Path, desc: str) -> None:
    if path.is_symlink():
        raise ArtifactBindingError(
            f"{desc} 不能是符号链接: {path}",
            error_code="ERR_ARTIFACT_SYMLINK",
        )
    if not path.is_file():
        raise ArtifactBindingError(
            f"{desc} 缺失: {path}",
            error_code="ERR_ARTIFACT_MISSING_FILE",
        )


def _load_frozen_capability_resolver(
    bdir_resolved: Path,
    cap_registry: list[dict[str, Any]],
    verify_hashes: bool,
) -> tuple[Callable[[str, str], Callable[..., Any]], dict[tuple[str, str], str]]:
    """Verify frozen capability files & code_sha256 digests and load callables strictly from BUILD_DIR."""
    cap_dir = bdir_resolved / "engine" / "capabilities"
    if cap_dir.is_symlink() or not cap_dir.is_dir():
        raise ArtifactBindingError(
            f"构建产物缺少冻结能力目录 engine/capabilities: {cap_dir}",
            error_code="ERR_ARTIFACT_CAP_DIR_INVALID",
        )
    cap_dir_resolved = cap_dir.resolve()
    try:
        cap_dir_resolved.relative_to(bdir_resolved)
    except ValueError as exc:
        raise ArtifactBindingError(
            f"能力目录越出 BUILD_DIR: {cap_dir}",
            error_code="ERR_ARTIFACT_PATH_ESCAPE",
        ) from exc

    reg_py = cap_dir_resolved / "registry.py"
    _check_regular_file(reg_py, "engine/capabilities/registry.py")

    cap_hashes: dict[tuple[str, str], str] = {}
    checked_files: set[str] = set()
    for card in cap_registry:
        if not isinstance(card, dict):
            raise ArtifactBindingError(
                "cap_registry.json 包含非对象条目",
                error_code="ERR_ARTIFACT_CAP_REGISTRY_INVALID",
            )
        cid = str(card.get("cap_id") or "").strip()
        ver = str(card.get("version") or "").strip()
        src_name = str(card.get("source_file") or "").strip()
        expected_sha = str(card.get("code_sha256") or "").strip()
        if not (cid and ver and src_name and expected_sha) or not contracts.safe_relative(src_name):
            raise ArtifactBindingError(
                f"cap_registry.json 条目字段缺失或路径非法: {card}",
                error_code="ERR_ARTIFACT_CAP_REGISTRY_INVALID",
            )
        cap_file = cap_dir_resolved / src_name
        _check_regular_file(cap_file, f"engine/capabilities/{src_name}")
        try:
            cap_file_res = cap_file.resolve()
            cap_file_res.relative_to(cap_dir_resolved)
        except ValueError as exc:
            raise ArtifactBindingError(
                f"能力文件路径越出 BUILD_DIR/engine/capabilities: {src_name!r}",
                error_code="ERR_ARTIFACT_PATH_ESCAPE",
                upstream_ref={"cap_ref": f"{cid}@{ver}"},
            ) from exc

        actual_sha = path_digest(cap_file_res)
        if verify_hashes and actual_sha != expected_sha:
            raise ArtifactBindingError(
                f"冻结能力文件 {src_name} 哈希校验失败 ({cid}@{ver})：期望 {expected_sha}，实际 {actual_sha}",
                error_code="ERR_ARTIFACT_CAP_HASH_MISMATCH",
                upstream_ref={
                    "cap_ref": f"{cid}@{ver}",
                    "source_file": src_name,
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                },
            )
        cap_hashes[(cid, ver)] = actual_sha
        checked_files.add(src_name)

    # Check all remaining .py files in frozen dir for symlinks
    for item in sorted(cap_dir_resolved.iterdir()):
        if item.is_symlink():
            raise ArtifactBindingError(
                f"冻结能力目录禁止包含符号链接: {item}",
                error_code="ERR_ARTIFACT_SYMLINK",
            )

    with _FROZEN_CAP_LOAD_LOCK:
        saved_mods = {
            name: mod
            for name, mod in list(sys.modules.items())
            if name == "engine.capabilities" or name.startswith("engine.capabilities.")
        }
        engine_pkg = sys.modules.get("engine")
        had_engine_attr = engine_pkg is not None and hasattr(engine_pkg, "capabilities")
        orig_engine_attr = getattr(engine_pkg, "capabilities", None) if had_engine_attr else None

        prev_dont_write_bytecode = sys.dont_write_bytecode
        try:
            sys.dont_write_bytecode = True
            for name in list(saved_mods.keys()):
                sys.modules.pop(name, None)

            frozen_pkg = types.ModuleType("engine.capabilities")
            frozen_pkg.__path__ = [str(cap_dir_resolved)]
            frozen_pkg.__package__ = "engine.capabilities"
            init_py = cap_dir_resolved / "__init__.py"
            if init_py.is_file():
                frozen_pkg.__file__ = str(init_py)
            sys.modules["engine.capabilities"] = frozen_pkg
            if engine_pkg is not None:
                setattr(engine_pkg, "capabilities", frozen_pkg)

            reg_spec = importlib.util.spec_from_file_location(
                "engine.capabilities.registry", str(reg_py)
            )
            if reg_spec is None or reg_spec.loader is None:
                raise ArtifactBindingError(
                    f"无法加载冻结能力注册模块: {reg_py}",
                    error_code="ERR_ARTIFACT_CAP_LOAD_FAILED",
                )
            frozen_reg = importlib.util.module_from_spec(reg_spec)
            sys.modules["engine.capabilities.registry"] = frozen_reg
            reg_spec.loader.exec_module(frozen_reg)
            frozen_reg.load_all_capabilities()

            frozen_funcs: dict[tuple[str, str], Callable[..., Any]] = {
                k: entry.func for k, entry in frozen_reg._REGISTRY.items()
            }
        except ArtifactBindingError:
            raise
        except Exception as exc:
            raise ArtifactBindingError(
                f"从冻结构建包加载能力代码失败: {exc}",
                error_code="ERR_ARTIFACT_CAP_LOAD_FAILED",
            ) from exc
        finally:
            sys.dont_write_bytecode = prev_dont_write_bytecode
            for name in list(sys.modules.keys()):
                if name == "engine.capabilities" or name.startswith("engine.capabilities."):
                    sys.modules.pop(name, None)
            sys.modules.update(saved_mods)
            if engine_pkg is not None:
                if had_engine_attr:
                    setattr(engine_pkg, "capabilities", orig_engine_attr)
                elif hasattr(engine_pkg, "capabilities"):
                    delattr(engine_pkg, "capabilities")

    def _resolve_frozen(cap_id: str, version: str) -> Callable[..., Any]:
        key = (str(cap_id), str(version))
        if key not in frozen_funcs:
            raise KeyError(f"Frozen capability not found in BUILD_DIR: {cap_id}@{version}")
        return frozen_funcs[key]

    return _resolve_frozen, cap_hashes


def load_and_verify_build_dir(
    build_dir: Path,
    verify_hashes: bool = True,
) -> dict[str, Any]:
    """Verify BUILD_DIR manifest integrity, load compiled rules & bind frozen capabilities."""
    bdir = Path(build_dir)
    if bdir.is_symlink() or not bdir.is_dir():
        raise ArtifactBindingError(
            f"构建产物目录不存在或为符号链接: {bdir}",
            error_code="ERR_ARTIFACT_DIR_INVALID",
        )
    bdir_resolved = bdir.resolve()

    manifest_path = bdir_resolved / "artifact_manifest.json"
    cap_registry_path = bdir_resolved / "engine" / "capabilities" / "cap_registry.json"
    runtime_cfg_path = bdir_resolved / "engine" / "runtime_config.json"

    _check_regular_file(manifest_path, "artifact_manifest.json")
    _check_regular_file(cap_registry_path, "cap_registry.json")
    _check_regular_file(runtime_cfg_path, "runtime_config.json")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        cap_registry = json.loads(cap_registry_path.read_text(encoding="utf-8"))
        runtime_config = json.loads(runtime_cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ArtifactBindingError(
            f"构建产物元数据 JSON 损坏: {exc}",
            error_code="ERR_ARTIFACT_JSON_CORRUPT",
        ) from exc

    entries = manifest.get("entries")
    if not isinstance(entries, list) or len(entries) == 0:
        raise ArtifactBindingError(
            "artifact_manifest.json 缺少非空 entries 列表",
            error_code="ERR_ARTIFACT_MANIFEST_EMPTY",
        )

    if not isinstance(cap_registry, list):
        raise ArtifactBindingError(
            "cap_registry.json 必须为能力名片列表",
            error_code="ERR_ARTIFACT_CAP_REGISTRY_INVALID",
        )

    resolve_frozen, cap_hashes = _load_frozen_capability_resolver(
        bdir_resolved, cap_registry, verify_hashes=verify_hashes
    )

    for card in cap_registry:
        cid = card.get("cap_id")
        ver = card.get("version")
        try:
            resolve_frozen(str(cid), str(ver))
        except KeyError as exc:
            raise ArtifactBindingError(
                f"冻结包中无法解析声明的共享能力: {cid}@{ver}",
                error_code="ERR_ARTIFACT_CAP_MISSING",
                upstream_ref={"cap_ref": f"{cid}@{ver}", "missing_cap_id": f"{cid}@{ver}"},
            ) from exc

    rules_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    manifest_by_key: dict[tuple[str, str], dict[str, str]] = {}

    for entry in entries:
        if not isinstance(entry, dict):
            raise ArtifactBindingError(
                "artifact_manifest.json 包含非对象 entry",
                error_code="ERR_ARTIFACT_MANIFEST_ENTRY_INVALID",
            )
        rid = str(entry.get("rule_id", "")).strip()
        rver = str(entry.get("rule_version", "")).strip()
        art_ver = str(entry.get("artifact_version", "")).strip()
        rel_path = str(entry.get("path", "")).strip()
        expected_sha = str(entry.get("sha256", "")).strip()

        if not (rid and rver and art_ver and rel_path and expected_sha):
            raise ArtifactBindingError(
                f"artifact_manifest.json entry 缺少必填字段: {entry}",
                error_code="ERR_ARTIFACT_MANIFEST_FIELDS",
            )

        key = (rid, rver)
        rule_key = f"{rid}@{rver}"
        if key in manifest_by_key:
            raise ArtifactBindingError(
                f"artifact_manifest.json 中存在重复规则版本条目: {rule_key}",
                error_code="ERR_ARTIFACT_DUPLICATE_ENTRY",
                upstream_ref={"rule_key": rule_key},
            )

        if not contracts.safe_relative(rel_path):
            raise ArtifactBindingError(
                f"artifact_manifest.json 路径非法或越界: {rel_path!r}",
                error_code="ERR_ARTIFACT_UNSAFE_PATH",
                upstream_ref={"rule_key": rule_key},
            )

        target_path = bdir_resolved / rel_path
        if target_path.is_symlink():
            raise ArtifactBindingError(
                f"规则产物文件不能是符号链接: {target_path}",
                error_code="ERR_ARTIFACT_SYMLINK",
                upstream_ref={"rule_key": rule_key},
            )
        try:
            target_resolved = target_path.resolve()
            target_resolved.relative_to(bdir_resolved)
        except ValueError as exc:
            raise ArtifactBindingError(
                f"规则产物路径越出 BUILD_DIR: {rel_path!r}",
                error_code="ERR_ARTIFACT_PATH_ESCAPE",
                upstream_ref={"rule_key": rule_key},
            ) from exc

        if not target_resolved.is_file():
            raise ArtifactBindingError(
                f"规则产物文件缺失: {rel_path}",
                error_code="ERR_ARTIFACT_RULE_FILE_MISSING",
                upstream_ref={"rule_key": rule_key},
            )

        if verify_hashes:
            actual_sha = path_digest(target_resolved)
            if actual_sha != expected_sha:
                raise ArtifactBindingError(
                    f"规则 {rule_key} 产物哈希校验失败：期望 {expected_sha}，实际 {actual_sha}",
                    error_code="ERR_ARTIFACT_HASH_MISMATCH",
                    upstream_ref={
                        "rule_key": rule_key,
                        "artifact_sha256": actual_sha,
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha,
                    },
                )

        try:
            compiled_rule = json.loads(target_resolved.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ArtifactBindingError(
                f"规则产物 JSON 解析失败 ({rule_key}): {exc}",
                error_code="ERR_ARTIFACT_RULE_JSON_CORRUPT",
                upstream_ref={"rule_key": rule_key},
            ) from exc

        # Verify rule artifact's internal dependencies resolve & match frozen code digest
        for dep in compiled_rule.get("artifact", {}).get("dependencies", []):
            dep_cid = str(dep.get("cap_id") or "")
            dep_ver = str(dep.get("version") or "")
            dep_sha = str(dep.get("code_sha256") or "")
            try:
                resolve_frozen(dep_cid, dep_ver)
            except KeyError as exc:
                raise ArtifactBindingError(
                    f"规则 {rule_key} 依赖的共享能力未注册: {dep_cid}@{dep_ver}",
                    error_code="ERR_ARTIFACT_CAP_MISSING",
                    upstream_ref={
                        "rule_key": rule_key,
                        "cap_ref": f"{dep_cid}@{dep_ver}",
                        "missing_cap_id": f"{dep_cid}@{dep_ver}",
                    },
                ) from exc
            if verify_hashes and dep_sha:
                actual_cap_sha = cap_hashes.get((dep_cid, dep_ver))
                if actual_cap_sha != dep_sha:
                    raise ArtifactBindingError(
                        f"规则 {rule_key} 依赖能力 {dep_cid}@{dep_ver} 代码哈希与冻结包不一致："
                        f"期望 {dep_sha}，实际 {actual_cap_sha}",
                        error_code="ERR_ARTIFACT_CAP_HASH_MISMATCH",
                        upstream_ref={
                            "rule_key": rule_key,
                            "cap_ref": f"{dep_cid}@{dep_ver}",
                            "expected_sha256": dep_sha,
                            "actual_sha256": actual_cap_sha,
                        },
                    )

        manifest_by_key[key] = {
            "rule_id": rid,
            "rule_version": rver,
            "artifact_version": art_ver,
            "path": rel_path,
            "sha256": expected_sha,
        }
        rules_by_key[key] = compiled_rule

    root_sha256 = path_digest(bdir_resolved) if verify_hashes else None

    return {
        "build_dir": str(bdir_resolved),
        "root_sha256": root_sha256,
        "manifest": manifest,
        "manifest_by_key": manifest_by_key,
        "rules_by_key": rules_by_key,
        "cap_registry": cap_registry,
        "runtime_config": runtime_config,
        "capability_resolver": resolve_frozen,
    }


def validate_and_resolve_task(
    task: dict[str, Any],
    input_dir: Path,
    runtime_bundle: dict[str, Any],
) -> dict[str, Any]:
    """Validate task against contracts.py, safely resolve material paths, bind exact rule version,
    and assemble Tray 1 ValidatedTaskContext.
    """
    errs = contracts.input_errors(task)
    if errs:
        audit_id = task.get("audit_unit_id") if isinstance(task, dict) else None
        raise InputContractError(
            f"输入任务协议校验失败: {errs}",
            error_code="ERR_INPUT_SCHEMA_INVALID",
            upstream_ref={"audit_unit_id": audit_id, "invalid_fields": errs},
        )

    rid = task["rule_id"]
    rver = task["rule_version"]
    rule_key = f"{rid}@{rver}"
    key = (rid, rver)

    if key not in runtime_bundle["rules_by_key"]:
        raise ArtifactBindingError(
            f"构建产物中不存在指定规则版本 {rule_key}（严禁自动回退到其他版本）",
            error_code="ERR_ARTIFACT_RULE_VERSION_NOT_FOUND",
            upstream_ref={"rule_key": rule_key},
        )

    compiled_rule = runtime_bundle["rules_by_key"][key]
    manifest_entry = runtime_bundle["manifest_by_key"][key]
    artifact_version = manifest_entry["artifact_version"]
    artifact_sha256 = manifest_entry["sha256"]

    base_dir = Path(input_dir).resolve()
    resolved_materials: list[dict[str, Any]] = []
    digest_items: list[list[Any]] = []

    for mat in task["materials"]:
        mat_id = mat["material_id"]
        rel_path = mat["relative_path"]
        page_index = mat["page_index"]

        if not contracts.safe_relative(rel_path):
            raise InputContractError(
                f"材料 {mat_id} 相对路径非法: {rel_path!r}",
                error_code="ERR_INPUT_UNSAFE_PATH",
                upstream_ref={
                    "rule_key": rule_key,
                    "material_id": mat_id,
                    "unsafe_path": rel_path,
                },
            )

        candidate = base_dir / rel_path
        if candidate.is_symlink():
            raise InputContractError(
                f"材料 {mat_id} 不能是符号链接: {rel_path!r}",
                error_code="ERR_INPUT_SYMLINK_PATH",
                upstream_ref={
                    "rule_key": rule_key,
                    "material_id": mat_id,
                    "unsafe_path": rel_path,
                },
            )

        try:
            abs_path = candidate.resolve()
            abs_path.relative_to(base_dir)
        except ValueError as exc:
            raise InputContractError(
                f"材料 {mat_id} 路径越出输入根目录: {rel_path!r}",
                error_code="ERR_INPUT_PATH_ESCAPE",
                upstream_ref={
                    "rule_key": rule_key,
                    "material_id": mat_id,
                    "unsafe_path": rel_path,
                },
            ) from exc

        if not abs_path.is_file():
            raise MediaIOError(
                f"材料 {mat_id} 文件不存在: {rel_path}",
                error_code="ERR_MEDIA_FILE_MISSING",
                stage="infer.module_1_loader",
                upstream_ref={
                    "rule_key": rule_key,
                    "artifact_sha256": artifact_sha256,
                    "material_id": mat_id,
                    "page_index": page_index,
                    "relative_path": rel_path,
                },
            )

        try:
            raw_bytes = abs_path.read_bytes()
        except OSError as exc:
            raise MediaIOError(
                f"材料 {mat_id} 读取失败: {exc}",
                error_code="ERR_MEDIA_READ_FAILED",
                stage="infer.module_1_loader",
                upstream_ref={
                    "rule_key": rule_key,
                    "artifact_sha256": artifact_sha256,
                    "material_id": mat_id,
                    "page_index": page_index,
                    "relative_path": rel_path,
                },
            ) from exc

        bsha = digest_bytes(raw_bytes)
        resolved_materials.append(
            {
                "material_id": mat_id,
                "role": mat["role"],
                "relative_path": rel_path,
                "abs_path": str(abs_path),
                "media_type": mat["media_type"],
                "page_index": page_index,
                "bytes_sha256": bsha,
            }
        )
        digest_items.append([mat_id, page_index, bsha])

    meta_digest = digest_obj(
        {
            "review_date": task["review_date"],
            "metadata": task["metadata"],
        }
    )
    materials_digest = digest_obj(sorted(digest_items))
    cache_key = f"{rule_key}:{artifact_sha256}:{meta_digest}:{materials_digest}"

    return {
        "audit_unit_id": task["audit_unit_id"],
        "sample_id": task["sample_id"],
        "rule_id": rid,
        "rule_version": rver,
        "rule_key": rule_key,
        "review_date": task["review_date"],
        "metadata": task["metadata"],
        "materials": resolved_materials,
        "compiled_rule": compiled_rule,
        "artifact_version": artifact_version,
        "artifact_sha256": artifact_sha256,
        "materials_digest": materials_digest,
        "cache_key": cache_key,
    }
