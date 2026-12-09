"""Focused regressions for durable jobs and whole-claim evidence verification."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import numpy as np
from fastapi.testclient import TestClient
from ui.api_server import create_app
from ui.state_store import StateStore
from ui.evidence_service import run_infer_with_active_version, reconcile_infer_jobs
from ui.infer_worker import run_worker, job_paths, read_checkpoint
from ui.version_plugin_service import register_build_dir_as_version
from engine.official import contracts
from eval_plugins import evidence_grounding as eg

ROOT = Path(__file__).resolve().parents[1]


class TestDurableInference(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = StateStore(self.root/'state.db')
        self.store.init_db_and_recover_interrupted()
        register_build_dir_as_version(build_dir=ROOT/'deliverables/baseline_build',
            store=self.store, version_label='fixture', source_type='build', activate=True)
        self.preds = contracts.read_rows(ROOT/'deliverables/dev_predictions.jsonl')[:3]
        traces = contracts.read_rows(ROOT/'deliverables/dev_predictions.trace.jsonl')
        self.traces = {t['audit_unit_id']: t for t in traces}
        self.input = self.root/'inputs.jsonl'
        self.input.write_text(''.join(json.dumps({k:p[k] for k in ('audit_unit_id','rule_id','rule_version')})+'\n' for p in self.preds), encoding='utf-8')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def submit(self):
        with patch('ui.evidence_service._spawn_infer_worker', return_value=Mock(pid=999999)):
            res = run_infer_with_active_version(self.input, self.root, self.store, no_vlm=True, wait=False)
        return res['job_id']

    def test_api_returns_202_without_waiting_for_worker(self):
        with TestClient(create_app(state_dir=self.root/'api', seed_defaults=False)) as client:
            register_build_dir_as_version(build_dir=ROOT/'deliverables/baseline_build', store=client.app.state.store,
                version_label='fixture', source_type='build', activate=True)
            with patch('ui.evidence_service._spawn_infer_worker', return_value=Mock(pid=999999)):
                response = client.post('/api/infer/run', json={'input_path':str(self.input), 'no_vlm':True})
            self.assertEqual(response.status_code, 202)
            self.assertIsNone(response.json()['run'])
            self.assertEqual(client.app.state.store.get_job(response.json()['job_id'])['status'], 'queued')

    def test_interrupted_worker_resumes_only_missing_and_auto_registers(self):
        jid = self.submit()
        emitted = []
        def first(*args, **kw):
            p = self.preds[0]
            kw['on_result'](p, self.traces[p['audit_unit_id']])
            raise KeyboardInterrupt()  # Simulate process termination after durable progress.
        with patch('ui.infer_worker.run_infer_cli', side_effect=first):
            with self.assertRaises(KeyboardInterrupt):
                run_worker(self.store, jid)
        self.assertEqual(self.store.get_job(jid)['completed_count'], 1)
        cfg, out, checkpoint = job_paths(self.store.get_job(jid))
        with checkpoint.open('ab') as fp:
            fp.write(b'{"torn":')
        def second(*args, **kw):
            self.assertEqual(kw['unit_ids'], {p['audit_unit_id'] for p in self.preds[1:]})
            for p in self.preds[1:]:
                emitted.append(p['audit_unit_id'])
                kw['on_result'](p, self.traces[p['audit_unit_id']])
        with patch('ui.infer_worker.run_infer_cli', side_effect=second):
            run_worker(self.store, jid)
        self.assertEqual(len(emitted), 2)
        self.assertEqual(self.store.get_job(jid)['status'], 'completed')
        self.assertEqual(self.store.get_infer_run(cfg['run_id'])['total_count'], 3)
        self.assertEqual(len(read_checkpoint(checkpoint)), 3)
        self.store.update_job(jid, status='interrupted_recoverable', pid=None, completed_count=0)
        reconcile_infer_jobs(self.store)
        self.assertEqual(self.store.get_job(jid)['status'], 'completed')
        self.assertEqual(len(self.store.list_infer_runs()), 1)

    def test_changed_input_refuses_resume(self):
        jid = self.submit()
        self.input.write_text(self.input.read_text(encoding='utf-8')+'\n', encoding='utf-8')
        with patch('ui.infer_worker.run_infer_cli') as infer:
            with self.assertRaises(ValueError):
                run_worker(self.store, jid)
            infer.assert_not_called()
        self.assertEqual(self.store.get_job(jid)['status'], 'failed')

    def test_completed_files_are_not_rebound_after_input_changes(self):
        jid = self.submit()
        _, output, _ = job_paths(self.store.get_job(jid))
        output.write_text(''.join(json.dumps(p)+'\n' for p in self.preds), encoding='utf-8')
        output.with_suffix('.trace.jsonl').write_text(''.join(json.dumps(self.traces[p['audit_unit_id']])+'\n' for p in self.preds), encoding='utf-8')
        self.input.write_text(self.input.read_text(encoding='utf-8')+'\n', encoding='utf-8')
        self.store.update_job(jid,status='interrupted_recoverable',pid=None)
        reconcile_infer_jobs(self.store)
        self.assertEqual(self.store.get_job(jid)['status'],'interrupted_recoverable')
        self.assertEqual(self.store.list_infer_runs(),[])


class TestWholeClaimGrounding(unittest.TestCase):
    def setUp(self):
        self.lines = [{'text':'型号:ABC-321', 'bbox':[.1,.1,.3,.2]},
                      {'text':'批次:DEF-456', 'bbox':[.1,.25,.3,.35]}]
        self.task = {'audit_unit_id':'arbitrary-unit', 'rule_id':'R021', 'metadata':{}, 'materials':[{'material_id':'m','page_index':1}]}
        self.pred = {'execution_status':'completed','applicability':'applicable', 'label':'pass',
                     'evidence':[{'material_id':'m','page_index':1,'fact':''}]}

    def check(self, fact, client=None):
        pred = copy.deepcopy(self.pred)
        pred['evidence'][0]['fact'] = fact
        entry = {'audits':{}}
        with patch.object(eg, '_load_ocr_for_material', return_value=(np.zeros((5,5,3)),self.lines,self.lines,entry)):
            return eg.verify_evidence_content_grounding(pred,self.task,None,Path('.'),vlm_client=client)

    def test_literal_fields_supported_but_extra_relations_not_token_certified(self):
        self.assertTrue(self.check('型号为 ABC-321，批次 DEF-456')['grounded'])
        for fact in ['型号 ABC-321 与批次 DEF-456 位于两张独立标签',
                     'ABC-321 is above DEF-456', 'ABC-321 和 DEF-456 都是红色',
                     'ABC-321 标签通过细线连接 DEF-456', 'ABC-321 和 DEF-456 各出现两次']:
            with self.subTest(fact=fact):
                self.assertFalse(self.check(fact)['grounded'])

    def test_full_relation_reaches_visual_auditor(self):
        client = Mock()
        client.chat_vision_json.return_value = ('{"verdict":"contradicted","reason":"different relation"}',{})
        result = self.check('ABC-321 位于 DEF-456 上方',client)
        self.assertFalse(result['grounded'])
        client.chat_vision_json.assert_called_once()
        self.assertIn('ABC-321 位于 DEF-456 上方',client.chat_vision_json.call_args.args[0])

    def test_same_image_different_paths_and_many_boxes_only_one_full_ocr(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); (root/'a.png').write_bytes(b'same'); (root/'b.png').write_bytes(b'same')
            cache={}
            with patch.object(eg,'load_material_image',return_value=np.zeros((5,5,3))) as load, patch.object(eg,'extract_ocr_lines',return_value=self.lines) as ocr:
                for name in ['a.png','b.png']:
                    for box in [[0,0,1,1],[.05,.05,.4,.4]]:
                        eg._load_ocr_for_material({'relative_path':name,'page_index':1,'media_type':'image/png','material_id':'m'},root,box,cache)
                self.assertEqual(load.call_count,1)
                self.assertEqual(ocr.call_count,1)

    def test_budget_exhaustion_preserves_denominator_without_false_success(self):
        task = self.task
        pred = {**self.pred, 'audit_unit_id':task['audit_unit_id']}
        pred['evidence'] = [{'material_id':'m','page_index':1,'fact':'ABC-321 above DEF-456'}]
        with patch.object(eg.time,'monotonic',side_effect=[0,2,2]), patch.object(eg,'_load_ocr_for_material') as ocr:
            report=eg.evaluate([task],[pred],[],{'runtime_budget_seconds':1})
        self.assertEqual(report['metrics']['total_units'],1)
        self.assertEqual(report['metrics']['budget_exhausted_count'],1)
        self.assertEqual(report['metrics']['grounded_count'],0)
        ocr.assert_not_called()


if __name__ == '__main__':
    unittest.main()
