"""Durable inference worker: independent of HTTP lifetime, journal before progress."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from engine.official import contracts
from engine.official.artifact_hash import path_digest
from runtime.cli_infer import run_infer_cli
from runtime.guard_and_io import write_strict_jsonl
from runtime.provenance import runtime_source_sha256
from ui.prediction_provenance import verify_prediction_provenance
from ui.state_store import StateStore


def job_paths(job):
    cfg = json.loads(job['config_json'])
    output = Path(job['log_path']).parent / f"{cfg['run_id']}_predictions.jsonl"
    return cfg, output, output.with_suffix('.checkpoint.jsonl')


def record_progress(store, job_id, pred, output):
    failed = pred.get('execution_status') == 'error'
    store.update_job_item_and_recount(
        job_id, f"{job_id}::{pred['audit_unit_id']}",
        status='failed' if failed else 'built', artifact_path=str(output),
        error_code=pred.get('reason_code') if failed else None,
        error_reason=pred.get('reason') if failed else None,
    )


def finalize_completed_output(store, job):
    """Idempotent completion reconciliation, including files left by the old HTTP runner."""
    cfg, output, _ = job_paths(job)
    if not output.is_file() or not output.with_suffix('.trace.jsonl').is_file():
        return False
    if cfg.get('input_sha256') and path_digest(Path(cfg['input_path'])) != cfg['input_sha256']:
        raise ValueError('输入已变化，拒绝把旧输出登记为当前输入的结果')
    tasks = contracts.read_rows(Path(cfg['input_path']), missing_ok=False)
    preds = contracts.read_rows(output, missing_ok=False)
    if len(preds) != len(tasks) or {p['audit_unit_id'] for p in preds} != {t['audit_unit_id'] for t in tasks}:
        return False
    verify_prediction_provenance(output, Path(job['artifact_dir']),
                                 expected_root=job['artifact_sha256'], input_path=Path(cfg['input_path']))
    for pred in preds:
        record_progress(store, job['job_id'], pred, output)
    failed = sum(p['execution_status'] == 'error' for p in preds)
    # Register first: a crash between these writes is reconciled idempotently on startup.
    store.save_infer_run(
        run_id=cfg['run_id'], job_id=job['job_id'], input_path=cfg['input_path'],
        predictions_path=str(output), trace_path=str(output.with_suffix('.trace.jsonl')),
        artifact_dir=job['artifact_dir'], artifact_version=job['target_version_id'],
        artifact_sha256=job['artifact_sha256'], total_count=len(preds), completed_count=len(preds)-failed,
    )
    store.update_job(job['job_id'], status='partial_failed' if failed else 'completed',
                     completed_count=len(preds)-failed, failed_count=failed)
    return True


def read_checkpoint(path):
    """One fsynced record contains both prediction and trace; discard only a torn last write."""
    records = {}
    if path.exists():
        raw = path.read_bytes()
        lines = raw.splitlines(keepends=True)
        offset = 0
        for idx, line in enumerate(lines):
            if not line.endswith(b'\n'):
                if idx != len(lines)-1:
                    raise ValueError('checkpoint contains an incomplete interior record')
                with path.open('r+b') as fp:
                    fp.truncate(offset)
                break
            row = json.loads(line)
            uid = row['prediction']['audit_unit_id']
            if uid in records:
                raise ValueError('checkpoint contains duplicate audit_unit_id')
            records[uid] = row
            offset += len(line)
    return records


def run_worker(store, job_id):
    job = store.get_job(job_id)
    cfg, output, checkpoint = job_paths(job)
    store.update_job(job_id, pid=os.getpid(), status='running')
    try:
        if finalize_completed_output(store, job):
            return
        if cfg.get('input_sha256') != path_digest(Path(cfg['input_path'])):
            raise ValueError('推理输入已变化，禁止混合续跑；请发起新任务')
        if cfg.get('runtime_source_sha256') != runtime_source_sha256():
            raise ValueError('执行源码已变化，禁止混合续跑；请发起新任务')
        if path_digest(Path(job['artifact_dir'])) != job['artifact_sha256']:
            raise ValueError('冻结规则产物已变化，禁止续跑')
        tasks = contracts.read_rows(Path(cfg['input_path']), missing_ok=False)
        ids = [t['audit_unit_id'] for t in tasks]
        records = read_checkpoint(checkpoint)
        if not set(records).issubset(ids):
            raise ValueError('checkpoint contains unrelated audit units')
        for row in records.values():
            record_progress(store, job_id, row['prediction'], output)

        def on_result(pred, trace):
            row = {'prediction': pred, 'trace': trace}
            with checkpoint.open('ab') as fp:
                fp.write((json.dumps(row, ensure_ascii=False, allow_nan=False)+'\n').encode('utf-8'))
                fp.flush()
                os.fsync(fp.fileno())
            records[pred['audit_unit_id']] = row
            record_progress(store, job_id, pred, output)

        pending = set(ids) - set(records)
        if pending:
            run_infer_cli(
                Path(cfg['input_path']), Path(job['artifact_dir']), output.with_suffix('.pending.jsonl'),
                enable_vlm=not cfg['no_vlm'], enable_binder=not cfg['no_vlm'],
                use_deepseek=not cfg['no_vlm'], max_workers=cfg.get('max_workers', 2),
                unit_ids=pending, on_result=on_result,
            )
        # Publish only a complete, input-ordered pair. The journal survives either rename failing.
        for target, key in ((output, 'prediction'), (output.with_suffix('.trace.jsonl'), 'trace')):
            temp = target.with_suffix(target.suffix+'.tmp')
            write_strict_jsonl([records[uid][key] for uid in ids], temp)
            temp.replace(target)
        if not finalize_completed_output(store, job):
            raise ValueError('推理输出不完整，未登记为成功')
    except Exception as exc:
        print(f'[infer worker error] {exc}', flush=True)
        store.update_job(job_id, status='failed')
        for item in store.get_job_items(job_id):
            if item['status'] not in ('built', 'failed', 'skipped_reused'):
                store.update_job_item_and_recount(job_id, item['item_id'], status='failed',
                    error_code='INFER_WORKER_FAILED', error_reason=str(exc))
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--job-id', required=True)
    args = parser.parse_args()
    store = StateStore(args.db)
    try:
        run_worker(store, args.job_id)
    finally:
        store.close()


if __name__ == '__main__':
    main()
