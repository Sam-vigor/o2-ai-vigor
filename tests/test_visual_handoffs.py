"""Bounded vision-role and producer/consumer regression checks; no API calls."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from engine.capabilities import resolve_capability
from runtime.cross_verifier import DeepSeekVisionClient, run_closed_verification_slot
from runtime.exceptions import PerceptionToolError
from runtime.perception import extract_facts_for_task
from runtime.sop_executor import execute_rule_sop, _invoke_capability
from runtime.cli_infer import _process_one_task
from runtime.cache import VersionedCache
from runtime.annotate.grounding_agent import ground_target_with_som
from tests.test_infer_phase3_brain import _make_b001_ctx


class SlotClient:
    def __init__(self, response):
        self.response = response
    def chat_vision_json(self, prompt, image, slot_name='', **kwargs):
        response = self.response[slot_name] if slot_name in self.response else self.response
        return json.dumps(response), {}


def visual_fixture(text='型号: BAD', verify=True):
    line = {'line_id': 'l', 'text': text, 'bbox': [.2,.2,.5,.3], 'conf': .8, 'needs_verify': verify}
    box = {'label_box_id':'b', 'bbox':[.1,.1,.8,.8], 'ocr_lines':[line], 'void_mark_candidate':{}}
    return {'material_id':'m1', 'page_index':1, 'ocr_lines':[line], 'label_boxes':[box],
            'page_void_candidate':{}, 'occlusions':[], 'attachments':[], 'geometry_shapes':[],
            'is_grayscale':False, 'spatial_relations':{}, 'matrix_grid':None}


def extract(visual, client, budget=6):
    ctx, raw = _make_b001_ctx('3.0',100)
    ctx['materials'][0]['abs_path'] = 'fixture.png'
    ctx['compiled_rule']['sop']['checks'] = []
    with patch('runtime.perception.run_visual_toolbox',return_value=copy.deepcopy(visual)), patch(
            'runtime.perception.load_material_image',return_value=np.zeros((100,100,3),dtype=np.uint8)):
        return ctx, extract_facts_for_task(ctx,vlm_client=client,max_vlm_slots_per_task=budget)[0]


class TestVisualHandoffs(unittest.TestCase):
    def test_image_in_chat_json_cannot_bypass_model_guard_but_text_can_use_pro(self):
        c=DeepSeekVisionClient(api_key='test',base_url='https://api.deepseek.com',model='deepseek-v4-pro')
        with patch.object(c,'_post',return_value=('{}',{})) as post:
            with self.assertRaises(PerceptionToolError) as err:
                c.chat_json([{'role':'user','content':[{'type':'image_url','image_url':{'url':'data:image/png;base64,AA'}}]}])
            self.assertEqual(err.exception.error_code,'ERR_VISION_MODEL_UNSUPPORTED')
            post.assert_not_called()
            c.chat_json([{'role':'user','content':'text only'}])
            post.assert_called_once()

    def test_visual_slot_without_image_fails_instead_of_guessing_from_ocr(self):
        client=Mock()
        with self.assertRaises(PerceptionToolError) as err:
            run_closed_verification_slot('verify_char_exact',None,None,{'text':'guess'},client)
        self.assertEqual(err.exception.error_code,'ERR_VISION_IMAGE_MISSING')
        client.chat_json.assert_not_called()

    def test_corrected_field_reaches_page_label_binder_and_executor(self):
        ctx,graph=extract(visual_fixture(),SlotClient({'exact_text':'型号: NEW-123','status':'readable'}))
        mat=graph['materials'][0]
        self.assertEqual(mat['parsed_fields']['型号'][0]['value'],'NEW-123')
        self.assertEqual(mat['label_boxes'][0]['parsed_fields']['型号'][0]['value'],'NEW-123')
        self.assertEqual(mat['label_boxes'][0]['ocr_lines'][0]['text'],'型号: NEW-123')
        self.assertNotIn('BAD',json.dumps(graph))
        ctx['metadata']['declared_model']='NEW-123'
        ctx['compiled_rule']['sop']['checks']=[{'step_id':'model','phase':'compliance','cap_id':'cap.model_norm',
          'cap_version':'1.0.0','args':{'declared':'$metadata.declared_model'},'source_quote':'model matches','on_fail':'reject'}]
        graph['bound_steps']={'model':{'inputs':{'actual':mat['label_boxes'][0]['parsed_fields']['型号'][0]['value']}}}
        self.assertEqual(execute_rule_sop(ctx,graph,resolve_capability)['label'],'pass')

    def test_unreadable_and_unverified_values_are_not_exposed_as_readable(self):
        for response,budget in (({'status':'unreadable','exact_text':None},6), ({},0)):
            _,graph=extract(visual_fixture(),SlotClient(response),budget)
            mat=graph['materials'][0]
            for fields in (mat['parsed_fields'],mat['label_boxes'][0]['parsed_fields']):
                self.assertIsNone(fields['型号'][0]['value'])
                self.assertEqual(fields['型号'][0]['status'],'unreadable')
            self.assertNotIn('BAD',json.dumps(graph))

    def test_clear_absent_and_occluded_remain_distinct_at_both_levels(self):
        for verdict,status in (('clear','absent'),('occluded','occluded')):
            _,graph=extract(visual_fixture('型号:',False),SlotClient({'verdict':verdict}))
            mat=graph['materials'][0]
            self.assertEqual(mat['parsed_fields']['型号'][0]['status'],status)
            self.assertEqual(mat['label_boxes'][0]['parsed_fields']['型号'][0]['status'],status)

    def test_page_void_is_verified_and_local_mark_does_not_void_other_labels(self):
        visual=visual_fixture('型号: A',False)
        visual['page_void_candidate']={'detected':True}
        visual['label_boxes'][0]['void_mark_candidate']={'detected':True}
        for scope,expected in (('local_mark','not_voided'),('whole_page','voided_clear'),('uncertain','voided_blurry')):
            c=SlotClient({'verify_void_mark':{'verdict':'voided_clear'},
                          'verify_page_void_mark':{'verdict':'voided_clear','scope':scope}})
            _,graph=extract(visual,c)
            self.assertEqual(graph['materials'][0]['is_voided'],expected)
            self.assertEqual(graph['materials'][0]['label_boxes'][0]['is_voided'],'voided_clear')
        _,graph=extract(visual,None,0)
        self.assertEqual(graph['materials'][0]['is_voided'],'voided_blurry')
        self.assertEqual(graph['materials'][0]['label_boxes'][0]['is_voided'],'voided_blurry')

    def test_cache_hit_returns_full_visual_context(self):
        ctx,raw=_make_b001_ctx('3.0',100)
        ctx['cache_key']='fixture-cache'
        graph={'materials':[{'material_id':'m1'}],'bound_steps':{},'clarification_facts':{}}
        visual=[visual_fixture()]
        verdict={'label':'pass','applicability':'applicable','reason_code':'ok','reason_summary':'ok'}
        cache=VersionedCache()
        with patch('runtime.cli_infer.validate_and_resolve_task',return_value=ctx), patch(
            'runtime.cli_infer.run_metadata_preflight',return_value={'skip_vision':False,'short_circuit_verdict':None}), patch(
            'runtime.cli_infer.extract_facts_for_task',return_value=(graph,visual)) as perception, patch(
            'runtime.cli_infer.execute_rule_sop',return_value=verdict), patch(
            'runtime.cli_infer.assemble_evidence_chain',return_value=[]), patch(
            'runtime.cli_infer.validate_and_repair_prediction',side_effect=lambda p,*a:p):
            bundle={'capability_resolver':resolve_capability}
            _,first=_process_one_task(raw,Path('.'),bundle,cache,None,None)
            _,second=_process_one_task(raw,Path('.'),bundle,cache,None,None)
        self.assertTrue(second['cache_hit'])
        self.assertEqual(second['fact_graph'],first['fact_graph'])
        self.assertEqual(second['visual_outputs'],first['visual_outputs'])
        self.assertEqual(perception.call_count,1)

    def test_grounding_rejects_unknown_candidate_and_propagates_char_failure(self):
        target={'annotation_id':'a','audit_unit_id':'u','material_id':'m','page_index':1,'target':'read text'}
        pool={'som_image_bytes':b'png','candidates':[{'cid':'C0','kind':'text_line','bbox':[.1,.1,.5,.3]}]}
        payload={'selected_cids':['C0','ghost'],'raw_value':'abc','visual_readability':'readable','target_kind':'phrase','fallback_bbox':None}
        c=Mock()
        c.chat_json.return_value=(json.dumps(payload),{})
        with self.assertRaises(PerceptionToolError):
            ground_target_with_som(target,pool,np.zeros((100,100,3),dtype=np.uint8),c,max_retries=0)
        payload.update(selected_cids=['C0'],raw_value='A01')
        c.chat_json.return_value=(json.dumps(payload),{})
        c.chat_vision_json.side_effect=PerceptionToolError('timeout',error_code='TEST_TIMEOUT',retryable=False)
        with self.assertRaises(PerceptionToolError) as err:
            ground_target_with_som(target,pool,np.zeros((100,100,3),dtype=np.uint8),c,max_retries=0)
        self.assertEqual(err.exception.error_code,'TEST_TIMEOUT')

    def test_all_spatial_modes_receive_wrapped_facts_and_missing_cut_is_not_absent(self):
        cases=[('upper_half',{'bbox':[.1,.1,.2,.2]},{}),
               ('left_of',{'bbox_a':[.1,.1,.2,.2],'bbox_b':[.5,.1,.6,.2]},{}),
               ('min_height_ratio',{'mark_bbox':[.1,.1,.2,.4],'text_bbox':[.5,.1,.6,.2]},{'ratio':2}),
               ('icon_count_exact',{'count':2},{'expected_count':2}),
               ('same_label_box',{'label_box_ids':['b','b']},{}),
               ('no_cut_line_cross',{'cut_line':None,'field_bbox':[.1,.1,.2,.2]}, {})]
        cap=resolve_capability('cap.spatial_visual','1.0.0')
        def call(mode,facts,params):
            return _invoke_capability('cap.spatial_visual',cap,{'mode':mode,'visual_facts':facts,'params':params},[], '', 'generic@1', '', 's', 'cap.spatial_visual@1.0.0')
        for mode,facts,params in cases:
            self.assertEqual(call(mode,{mode:facts},params)['status'],'pass',mode)
        self.assertEqual(call('no_cut_line_cross',{'field_bbox':[.1,.1,.2,.2]}, {})['status'],'ambiguous')

    def test_annotation_role_is_not_reused_as_infer_binder(self):
        from runtime.annotate.cli_annotate import run_annotate_cli
        with tempfile.TemporaryDirectory() as td, patch('runtime.annotate.cli_annotate.load_and_validate_targets',return_value=({},[],[])), patch(
                'runtime.annotate.cli_annotate.resolve_unit_infer_contexts',return_value=({}, {}, {})) as resolve:
            run_annotate_cli(Path(td)/'in',Path(td)/'targets',Path(td),Path(td)/'out',vlm_client=Mock(),use_deepseek=True)
            self.assertIsNone(resolve.call_args.kwargs['binder_client'])
            self.assertTrue(resolve.call_args.kwargs['use_deepseek'])

    def test_annotation_pool_does_not_reuse_other_task_image_with_same_material_id(self):
        from runtime.annotate.cli_annotate import _get_or_build_pool
        target={'material_id':'m','page_index':1}
        def context(uid,path):
            return {'raw_task':{'audit_unit_id':uid,'materials':[{'material_id':'m','page_index':1,
                    'relative_path':path,'media_type':'image/png'}]}}
        pool_cache={}
        with patch('runtime.annotate.cli_annotate.load_material_image',side_effect=['image-a','image-b']) as load, patch(
                'runtime.annotate.cli_annotate.run_visual_toolbox',return_value={}), patch(
                'runtime.annotate.cli_annotate.build_som_candidate_pool',side_effect=['pool-a','pool-b']):
            self.assertEqual(_get_or_build_pool(pool_cache,context('a','a.png'),target,Path('.')),('image-a','pool-a'))
            self.assertEqual(_get_or_build_pool(pool_cache,context('b','b.png'),target,Path('.')),('image-b','pool-b'))
            self.assertEqual(_get_or_build_pool(pool_cache,context('a','a.png'),target,Path('.')),('image-a','pool-a'))
            self.assertEqual(load.call_count,2)


if __name__=='__main__': unittest.main()
