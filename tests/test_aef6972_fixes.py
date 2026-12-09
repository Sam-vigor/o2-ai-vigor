"""Small regressions for the actual aef6972 audit counterexamples; no API calls."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from builder.sop_validator import _validate_resolved_check_contract
from engine.capabilities.cross_source import check_cross_source_consistency
from engine.capabilities.registry import resolve_capability
from runtime.loader import load_and_verify_build_dir
from runtime.sop_executor import execute_rule_sop
from ui.prediction_provenance import verify_prediction_provenance
from ui.evidence_service import register_existing_infer_run, get_evidence_detail
from ui.state_store import StateStore

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'deliverables/baseline_build'

def write_rows(path, rows):
    path.write_text(''.join(json.dumps(r, ensure_ascii=False)+'\n' for r in rows), encoding='utf-8')


class TestPredictionBinding(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)/'predictions.jsonl'
        self.row = json.loads((ROOT/'deliverables/dev_predictions.jsonl').read_text(encoding='utf-8').splitlines()[0])
        self.trace = json.loads((ROOT/'deliverables/dev_predictions.trace.jsonl').read_text(encoding='utf-8').splitlines()[0])

    def save(self):
        write_rows(self.out, [self.row])
        write_rows(self.out.with_suffix('.trace.jsonl'), [self.trace])

    def test_real_trace_and_manifest_are_accepted(self):
        self.save()
        self.assertTrue(verify_prediction_provenance(self.out, BASE)['root_sha256'])

    def test_missing_wrong_or_unloaded_artifact_versions_are_rejected(self):
        for version in ('v9.9.9-AUDIT-WRONG', '', None, 'unloaded'):
            with self.subTest(version=version):
                self.row['artifact_version'] = version
                self.save()
                with self.assertRaisesRegex(ValueError, 'artifact_version'):
                    verify_prediction_provenance(self.out, BASE)

    def test_trace_identity_rule_hash_and_verdict_are_checked(self):
        original = copy.deepcopy(self.trace)
        for key, value in [('trace_id','other'), ('rule_key','R999@3.0'), ('artifact_sha256','0'*64), ('verdict',{'label':'pass'})]:
            with self.subTest(field=key):
                self.trace = {**original, key: value}
                self.save()
                with self.assertRaises(ValueError):
                    verify_prediction_provenance(self.out, BASE)

    def test_bad_history_is_unverified_even_with_a_trace(self):
        self.row['artifact_version'] = 'v9.9.9-AUDIT-WRONG'
        self.save()
        inp = Path(self.temp.name)/'input.jsonl'
        write_rows(inp, [dict(audit_unit_id=self.row['audit_unit_id'], rule_id=self.row['rule_id'], rule_version=self.row['rule_version'])])
        store = StateStore(Path(self.temp.name)/'state.db')
        self.addCleanup(store.close)
        store.init_db_and_recover_interrupted()
        run = register_existing_infer_run(run_id='wrong', input_path=inp, predictions_path=self.out, artifact_dir=BASE, store=store)
        self.assertEqual(run['artifact_sha256'], 'unverified')
        detail = get_evidence_detail('wrong', self.row['audit_unit_id'], store, Path(self.temp.name)/'images')
        self.assertEqual(detail.artifact_sha256, 'unverified')


class TestDecisionFixes(unittest.TestCase):
    def test_b001_member_alias_is_bound_to_metadata_before_binder_merge(self):
        bundle = load_and_verify_build_dir(BASE)
        artifact = copy.deepcopy(bundle['rules_by_key'][('B001','3.0')])
        check = next(c for c in artifact['sop']['checks'] if c.get('args',{}).get('mode')=='member_in_list')
        artifact['sop']['checks'] = [check]
        artifact['sop']['applicability'] = {'op':'always_true'}
        artifact['sop']['clarifications'] = []
        ctx = dict(rule_key='B001@3.0', artifact_sha256=bundle['root_sha256'], compiled_rule=artifact,
                   metadata={'declared_model':'EDU-753'}, review_date='2029-07-12')
        for sources in ({'member':'EDU-753','list':['EDU-753']}, {'target_model':'WRONG','covered_models':['EDU-753']}):
            facts={'bound_steps':{check['step_id']:{'inputs':{'sources':sources},'evidence_refs':[]}}}
            result=execute_rule_sop(ctx, facts, bundle['capability_resolver'])
            self.assertEqual(result['label'],'pass')

    def test_pair_duplicates_are_order_independent_and_known_mismatch_wins(self):
        wrong={'component_id':'A','model':'WRONG'};right={'component_id':'A','model':'RIGHT'}
        for actual in ([wrong,right],[right,wrong]):
            result=check_cross_source_consistency({'actual_pairs':actual,'declared_pairs':[right]},'pair_map_exact',{'has_unreadable':True})
            self.assertEqual(result['status'],'reject')
        self.assertEqual(check_cross_source_consistency({'actual_pairs':[right,right],'declared_pairs':[right]},'pair_map_exact')['status'],'pass')
        self.assertEqual(check_cross_source_consistency({'actual_pairs':[right],'declared_pairs':[wrong,right]},'pair_map_exact')['status'],'ambiguous')

    def test_pair_table_occlusion_missing_supplement_and_mismatch(self):
        artifact={'sop':{'applicability':{'op':'always_true'},'checks':[{
            'step_id':'pairs','phase':'compliance','cap_id':'cap.cross_source_match','cap_version':'1.0.0',
            'on_fail':'reject','on_unknown':'ambiguous','args':{'mode':'pair_map_exact','params':{},
            'sources':{'certificate':'$facts.pairs','declared':'$metadata.declared_components'}}}]}}
        ctx=dict(rule_key='any@1',artifact_sha256='x',compiled_rule=artifact,metadata={'declared_components':{'a':'M1','b':'M2'}},review_date='2029-07-12')
        for actual,occlusion,expected in [({'a':'M1'},[.2,.3,.3,.4],'ambiguous'),
                ({'a':'M1'},[.9,.9,1.,1.],'reject'), ({'a':'M1','b':'M2'},[.2,.3,.3,.4],'pass'),
                ({'a':'WRONG'},[.2,.3,.3,.4],'reject')]:
            with self.subTest(actual=actual,occlusion=occlusion):
                facts={'materials':[{'material_id':'m','page_index':1,'label_boxes':[{'bbox':[.1,.1,.8,.8]}],
                    'occlusions':[{'bbox':occlusion}]}], 'bound_steps':{'pairs':{'inputs':{'sources':{'actual_pairs':actual}},
                    'is_unreadable':False,'evidence_refs':[{'material_id':'m','page_index':1,'fact':'a→M1','bbox':[.2,.2,.4,.25]}]}}}
                self.assertEqual(execute_rule_sop(ctx,facts,resolve_capability)['label'],expected)

    def test_builder_rejects_incompatible_member_fields(self):
        errors = _validate_resolved_check_contract('cap.cross_source_match',{'mode':'member_in_list','sources':{'unexpected':'$facts.a'}},'test')
        self.assertTrue(any('target_model' in x for x in errors))
        self.assertTrue(any('covered_models' in x for x in errors))


if __name__ == '__main__':
    unittest.main()
