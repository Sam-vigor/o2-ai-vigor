"""Verify prediction/trace pairs against a fully verified build manifest."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.official import contracts
from runtime.loader import load_and_verify_build_dir


def verify_prediction_provenance(
    predictions_path: Path,
    artifact_dir: Path,
    *,
    expected_root: str | None = None,
    input_path: Path | None = None,
) -> dict[str, Any]:
    bundle = load_and_verify_build_dir(artifact_dir)
    if expected_root and bundle['root_sha256'] != expected_root:
        raise ValueError('所选版本的目录摘要已变化，请重新注册构建')
    rows = contracts.read_rows(predictions_path, missing_ok=False)
    if not rows:
        raise ValueError('预测文件为空，无法验证版本归属')

    def keyed(records: list[dict[str, Any]], kind: str) -> dict[str, dict[str, Any]]:
        result = {}
        for row in records:
            uid = row.get('audit_unit_id') if isinstance(row, dict) else None
            if not isinstance(uid, str) or not uid or uid in result:
                raise ValueError(f'{kind}包含缺失或重复 audit_unit_id')
            result[uid] = row
        return result

    predictions = keyed(rows, '预测')
    # Check versions first, so an invalid file reports the actual binding error.
    for uid, row in predictions.items():
        key = (str(row.get('rule_id') or ''), str(row.get('rule_version') or ''))
        entry = bundle['manifest_by_key'].get(key)
        if entry is None:
            raise ValueError(f'所选版本不包含预测中的规则 {key[0]}@{key[1]}')
        if row.get('artifact_version') != entry['artifact_version']:
            raise ValueError(f'{uid}: artifact_version 与所选版本不匹配或缺失')

    trace_path = predictions_path.with_suffix('.trace.jsonl')
    if not trace_path.is_file():
        raise ValueError('缺少配套 .trace.jsonl，无法验证预测来源')
    traces = keyed(contracts.read_rows(trace_path, missing_ok=False), '轨迹')
    if traces.keys() != predictions.keys():
        raise ValueError('预测与轨迹的审核单元集合不一致')
    inputs = keyed(contracts.read_rows(input_path, missing_ok=False), '输入') if input_path else None
    for uid, row in predictions.items():
        key = (str(row['rule_id']), str(row['rule_version']))
        entry = bundle['manifest_by_key'][key]
        trace = traces[uid]
        if not row.get('trace_id') or row['trace_id'] != trace.get('trace_id'):
            raise ValueError(f'{uid}: trace_id 不匹配或缺失')
        if (trace.get('rule_key') != '@'.join(key)
                or trace.get('artifact_version') != entry['artifact_version']
                or trace.get('artifact_sha256') != entry['sha256']):
            raise ValueError(f'{uid}: 轨迹规则、版本或规则摘要与所选构建不匹配')
        if inputs is not None:
            task = inputs.get(uid, {})
            if (str(task.get('rule_id')), str(task.get('rule_version'))) != key:
                raise ValueError(f'{uid}: 预测与评测输入的规则版本不一致')
        if row.get('execution_status') == 'completed':
            verdict = trace.get('verdict') or {}
            if any(row.get(k) != verdict.get(k) for k in ('label', 'applicability', 'reason_code')):
                raise ValueError(f'{uid}: 预测结论与执行轨迹不一致')
        elif row.get('execution_status') != 'error' or not trace.get('error_envelope'):
            raise ValueError(f'{uid}: 执行状态与错误轨迹不一致')
    return bundle
