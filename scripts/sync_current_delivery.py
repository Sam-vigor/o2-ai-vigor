"""Export selected SOPs and a provenance-aware delivery index; never relabel old runs."""
from pathlib import Path
import hashlib
import json
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    from runtime.loader import load_and_verify_build_dir
    build = ROOT/'deliverables/repaired_build'
    bundle = load_and_verify_build_dir(build)
    current = ROOT/'deliverables/current_release'
    current.mkdir(exist_ok=True)
    exports = {}
    for version in ('3.0', '3.1'):
        source = build/'engine/rules'/f'B001@{version}.json'
        dest = ROOT/'deliverables/b001_sop_policy'/source.name
        shutil.copyfile(source, dest)
        exports[str(dest.relative_to(ROOT)).replace('\\', '/')] = digest(dest)
    code = hashlib.sha256()
    for folder in ('runtime', 'ui', 'eval_plugins', 'eval_framework', 'iterate'):
        for path in sorted((ROOT/folder).rglob('*')):
            if path.suffix in ('.py', '.js', '.html', '.css', '.json') and '__pycache__' not in path.parts:
                code.update(path.relative_to(ROOT).as_posix().encode())
                code.update(path.read_bytes().replace(b'\r\n', b'\n'))
    trace = json.loads((current/'public_predictions.trace.jsonl').read_text(encoding='utf-8').splitlines()[0])
    files = {p.name:digest(p) for p in sorted(current.iterdir())
             if p.is_file() and p.name != 'manifest.json'}
    manifest = {
        'delivery_id':'c36bb5e-remediation-20261209',
        'base_commit':'c36bb5eb7682bf94720732201ee6c09175d1fec6',
        'code_status':'identified_by_containing_git_commit',
        'selected_build':'deliverables/repaired_build',
        'selected_build_sha256':bundle['root_sha256'],
        'source_lf_normalized_sha256':code.hexdigest(),
        'sop_exports':exports,
        'last_full_public_run':{
            'source_commit':'c36bb5eb7682bf94720732201ee6c09175d1fec6',
            'runtime_source_sha256':trace['runtime_provenance']['runtime_source_sha256'],
            'predictions':'public_predictions.jsonl',
            'trace':'public_predictions.trace.jsonl',
            'quality':'public_metrics.json',
            'correct':64, 'all':64, 'Q':1.0,
            'scope':'Before this UI/evaluation remediation; preserved original full-run evidence, not a new 64-unit inference.',
        },
        'current_targeted_validation':'verification.json',
        'official_total':None,
        'files_sha256':files,
        'historical_baseline':{
            'build':'deliverables/baseline_build',
            'predictions':'deliverables/dev_predictions.jsonl',
            'resource_report':'deliverables/history/baseline_dev/resource_report.json',
            'scope':'Historical baseline only; not the selected repaired release.',
        },
    }
    (current/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8',newline='\n')
    resource = {
        'schema_version':'3.0', 'delivery_manifest':'deliverables/current_release/manifest.json',
        'selected_build':manifest['selected_build'], 'selected_build_sha256':bundle['root_sha256'],
        'last_full_public_run':manifest['last_full_public_run'],
        'current_targeted_validation':'deliverables/current_release/verification.json',
        'historical_resource_report':'deliverables/history/baseline_dev/resource_report.json',
        'cost_units':None, 'official_total':None,
    }
    (ROOT/'deliverables/resource_report.json').write_text(json.dumps(resource,ensure_ascii=False,indent=2)+'\n',encoding='utf-8',newline='\n')
    print(json.dumps({'build_sha256':bundle['root_sha256'],'files':len(files),'SOP_exports':len(exports)}))


if __name__ == '__main__':
    main()
