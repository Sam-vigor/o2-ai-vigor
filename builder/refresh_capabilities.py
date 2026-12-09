"""Repackage unchanged SOPs against updated deterministic capabilities, without LLM calls.

The baseline is read-only. This is a code maintenance release, not teacher-feedback
iteration or a new model compilation run. Changed dependencies receive new versions.
"""
from __future__ import annotations
import argparse
import csv
import json
import shutil
from pathlib import Path

from builder.dag_manager import build_dependency_graph
from builder.packager import seal_build_directory
from builder.policy_builder import compute_artifact_version
from engine.capabilities.registry import export_capability_catalog
from engine.official.artifact_hash import path_digest
from runtime.loader import load_and_verify_build_dir


def refresh_capabilities(base: Path, out: Path) -> dict:
    base, out = base.resolve(), out.resolve()
    if out.exists():
        raise ValueError('输出目录已存在；请指定新的发布目录，不能覆盖封存版本')
    if base == out or base in out.parents or out in base.parents:
        raise ValueError('基线与候选目录必须互相独立')
    original = load_and_verify_build_dir(base)
    cap_dir = Path(__file__).resolve().parents[1] / 'engine/capabilities'
    catalog = export_capability_catalog(cap_dir)
    hashes = {(c['cap_id'], c['version']): c['code_sha256'] for c in catalog}
    out.mkdir(parents=True)
    (out/'engine/rules').mkdir(parents=True)
    (out/'traces').mkdir()
    records, artifacts, changed = [], [], []

    def write(path, data):
        path.write_text(json.dumps(data,ensure_ascii=False,sort_keys=True,indent=2)+'\n',encoding='utf-8',newline='\n')

    for key, entry in sorted(original['manifest_by_key'].items()):
        art = json.loads((base/entry['path']).read_text(encoding='utf-8'))
        old_version = art['artifact']['version']
        affected = False
        for dep in art['artifact']['dependencies']:
            sha = hashes[(dep['cap_id'], dep['version'])]
            affected |= dep['code_sha256'] != sha
            dep['code_sha256'] = sha
        if affected:
            for decision in art['build_policy'].get('reuse_decisions', []):
                ref = decision.get('capability', '')
                if '@' in ref and tuple(ref.rsplit('@',1)) in hashes:
                    decision['code_sha256'] = hashes[tuple(ref.rsplit('@',1))]
            art['artifact']['version'] = compute_artifact_version(
                art['rule_id'],art['rule_version'],art['source_quotes'],art['sop'],art['build_policy'],
                art['artifact']['source_hash'],art['artifact']['dependencies'],
            )
            write(out/entry['path'],art)
            changed.append('@'.join(key))
        else:
            shutil.copy2(base/entry['path'],out/entry['path'])
        old_trace = base/'traces'/('@'.join(key)+'.trace.json')
        write(out/'traces'/('@'.join(key)+'.trace.json'), {
            'operation':'capability_code_refresh' if affected else 'reused_unchanged',
            'rule_key':'@'.join(key), 'parent_build_sha256':original['root_sha256'],
            'previous_artifact_version':old_version, 'artifact_version':art['artifact']['version'],
            'model_calls':0, 'sop_changed':False,
            'original_compile_trace':json.loads(old_trace.read_text(encoding='utf-8')) if old_trace.exists() else None,
        })
        records.append(dict(rule_id=key[0],rule_version=key[1],artifact_version=art['artifact']['version']))
        artifacts.append(art)
    write(out/'build_dag.json',build_dependency_graph(artifacts,catalog,out/'engine/rules'))
    write(out/'maintenance_report.json',{'operation':'capability_code_refresh','model_calls':0,
        'parent_build_sha256':original['root_sha256'],'changed_rules':changed,
        'reused_rules':[r['rule_id']+'@'+r['rule_version'] for r in records if r['rule_id']+'@'+r['rule_version'] not in changed]})
    ledger = base/'ledger_60.csv'
    if ledger.exists():
        with ledger.open(encoding='utf-8-sig',newline='') as f:
            reader=csv.DictReader(f);fields=reader.fieldnames;rows=list(reader)
        by_key={a['rule_id']+'@'+a['rule_version']:a for a in artifacts}
        for row in rows:
            key=row['rule_id']+'@'+row['rule_version'];a=by_key[key]
            row['artifact_version']=a['artifact']['version']
            row['artifact_sha256']=path_digest(out/'engine/rules'/f'{key}.json')
            row['trace_path']=f'traces/{key}.trace.json'
            row['accuracy']='';row['machine_review_rate']=''
        with (out/'ledger_60.csv').open('w',encoding='utf-8',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(rows)
    seal_build_directory(out,records,cap_dir,original['runtime_config'])
    # Use the newly calculated catalog, not a potentially stale source-tree JSON.
    write(out/'engine/capabilities/cap_registry.json',catalog)
    loaded=load_and_verify_build_dir(out)
    if path_digest(base) != original['root_sha256']:
        raise RuntimeError('基线被改变，停止发布')
    return {'root_sha256':loaded['root_sha256'],'parent_sha256':original['root_sha256'],
            'changed_rules':changed,'reused_count':len(records)-len(changed),'model_calls':0}


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base',type=Path,required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();print(json.dumps(refresh_capabilities(args.base,args.out),ensure_ascii=False,indent=2))
