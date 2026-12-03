import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid

from agent_publication.coordinator import provider_for
from agent_runtime.common import encode
from agent_slam.fixture import prepare, REPORT
from agent_slam.nav2_adapter import MAP_KEYS, Nav2Executor, Nav2Inspector
from agent_slam.nav2_workbench import Nav2Workbench
from agent_slam.tests.test_nav2_adapter import Transport


class Nav2WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=prepare(Path(temp.name)/'case')
        provider=provider_for({'kind':'recorded','manifest':str(self.root/'catalog/A_manifest.json')})
        self.config={'execution_mode':'SIMULATION','executor_session':'executor-one',
            'robot_session':'localization-one','robot_map_id':'approved-map','robot_manifest_sha256':'a'*64,
            'robot_alignment_epoch':1,'map_context':{key:provider.context[key] for key in MAP_KEYS}}
        self.store=Nav2Inspector(self.root/'sim')
        self.transport=Transport()
        self.sequence=0
        self.write_config()
        self.engine=Nav2Executor(self.store,self.transport)
        self.refresh()
        self.app=Nav2Workbench(self.root/'workbench',True)
        state=self.app.state()
        self.cid=state['conversation']['id']
        self.sid=state['conversation']['space']

    def tearDown(self):
        self.app.close()
        self.store.close()

    def write_config(self):
        (self.store.root/'executor.json').write_text(encode(self.config))

    def refresh(self):
        self.sequence+=1
        self.engine.update_gate({'schema':'go2edge.mid360.localization.v1',
            'session_id':'localization-one','map_id':'approved-map','map_manifest_sha256':'a'*64,
            'gate_sequence':self.sequence,'bridge_sequence':self.sequence,'source_sequence':self.sequence,
            'adapter_sequence':self.sequence,'alignment_epoch':1,'reliable':True,
            'estimate_available':True,'pose_valid':True,'mode':'mid360_lio',
            'map_base':{'x':0.,'y':0.,'yaw':0.},'pose_unix_ns':1000000000})
        self.engine.health()
        grid={'header':{'frame_id':'map'},'info':{'origin':{'position':{'x':-5.,'y':-5.,'z':0.},
              'orientation':{'x':0.,'y':0.,'z':0.,'w':1.}},'resolution':1.,'width':10,'height':10},
              'data':[0]*100,'executor_session':self.config['executor_session'],
              'map_epoch':self.store.config()['map_epoch'],'received_monotonic':time.monotonic()}
        (self.root/'nav_grid.json').write_text(encode(grid))

    def begin(self,text,allow_navigation=False):
        request=self.app.enqueue(self.cid,text,False,str(uuid.uuid4()),allow_navigation)
        job=self.app.claim_job()
        return request['turn_id'],job

    def call(self,turn,name,args):
        return self.app.tool(turn,name,args)['structuredContent']

    def start(self):
        self.refresh()
        turn,job=self.begin('去配电柜一次',True)
        first=self.call(turn,'start_task',{'template_id':'inspect_place','target_query':'配电柜'})
        self.assertEqual(first['status'],'ACCEPTED',first)
        self.app.complete_job(job['job_id'],'任务已接纳')
        return first['data']['task_id']

    def test_normal_workbench_commits_nav2_result_once(self):
        task=self.start()
        self.engine.step()
        self.transport.callback(4)
        self.app.tick()
        self.app.tick()
        runtime=self.app.runtime(self.sid)
        self.assertEqual(runtime.task(task)['state'],'SUCCEEDED')
        self.assertEqual(len(self.transport.sends),1)
        self.assertEqual(runtime.db.execute("SELECT COUNT(*) FROM provenance WHERE evidence_class='NAV2_SIM'").fetchone()[0],1)

    def test_closed_navigation_keeps_original_report_readable(self):
        self.engine.gate.invalidate('synthetic localization outage')
        self.engine.health()
        turn,job=self.begin('上次说漏水的地方')
        hit,=self.call(turn,'find_places',{'query':'漏水','search_by':'report'})['data']['items']
        report=json.loads((self.root/'fixture.json').read_text())['report_id']
        original=self.call(turn,'read_place',{'place_ref':hit['place_ref'],'view':'report','report_id':report})
        self.assertEqual(original['data']['text'],REPORT)
        self.app.complete_job(job['job_id'],'原文已读回')
        turn,job=self.begin('去配电柜一次',True)
        refused=self.call(turn,'start_task',{'template_id':'inspect_place','target_query':'配电柜'})
        self.assertEqual(refused['error']['code'],'LOCALIZATION_NOT_CONFIRMED')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0],0)
        self.app.complete_job(job['job_id'],'导航关闭')

    def test_executor_outage_is_not_reported_as_a_binding_confirmation(self):
        (self.store.root/'executor.json').unlink()
        runtime=self.app.runtime(self.sid)
        status=self.app.navigation_status(runtime)
        self.assertEqual(status['reason'],'NAVIGATION_EXECUTOR_UNCONFIGURED')
        self.assertFalse(status['requires_operator_confirmation'])
        turn,job=self.begin('现在能去吗')
        context=self.call(turn,'get_system_context',{})['data']
        self.assertEqual(context['navigation']['reason'],'NAVIGATION_EXECUTOR_UNCONFIGURED')
        self.app.complete_job(job['job_id'],'执行器未配置')
        turn,job=self.begin('去配电柜一次',True)
        refused=self.call(turn,'start_task',{'template_id':'inspect_place','target_query':'配电柜'})
        self.assertEqual(refused['error']['code'],'NAVIGATION_EXECUTOR_UNCONFIGURED')
        self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0],0)
        self.app.complete_job(job['job_id'],'未派发')

    def test_new_session_requires_manual_hold_and_late_receipt_closes_once(self):
        task=self.start()
        self.engine.step()
        old_engine=self.engine
        action=self.app.runtime(self.sid).task(task)['action_id']
        self.app.close()
        self.config['executor_session']='executor-two'
        self.write_config()
        self.engine=Nav2Executor(self.store,self.transport)
        self.refresh()
        self.app=Nav2Workbench(self.root/'workbench',True)
        self.assertFalse(self.app.navigation_ready(self.app.runtime(self.sid)))
        self.app.tick()
        review,=self.app.state()['stack_reviews']
        self.assertEqual(review['status'],'WAITING_REVIEW')
        self.assertEqual(review['old_run'],'executor-one')
        self.assertFalse(self.app.navigation_ready(self.app.runtime(self.sid)))
        self.app.review_action(self.sid,'hold_unknown',{'action_id':action,'request_id':str(uuid.uuid4()),'note':'保留未知旧目标'})
        self.assertTrue(self.app.navigation_ready(self.app.runtime(self.sid)))
        old_engine.finish(action,4)
        fields={'action_id':action,'request_id':str(uuid.uuid4()),'note':'核对原 UUID 的迟到终态'}
        first=self.app.review_action(self.sid,'resolve_unknown',fields)
        again=self.app.review_action(self.sid,'resolve_unknown',fields)
        self.assertEqual(first,again)
        self.assertEqual(first['terminal_state'],'SUCCEEDED')
        self.assertEqual(len(self.transport.sends),1)
        runtime=self.app.runtime(self.sid)
        self.assertEqual(runtime.db.execute("SELECT COUNT(*) FROM provenance WHERE evidence_class='NAV2_SIM'").fetchone()[0],1)

    def test_map_publication_closes_navigation_until_approved_config_matches(self):
        result=self.app.publish_map(self.sid,'B',str(uuid.uuid4()),1)
        self.assertTrue(result['published'])
        runtime=self.app.runtime(self.sid)
        self.assertIsNone(runtime.provider.observation())
        self.assertFalse(self.app.navigation_ready(runtime))
        self.assertEqual(runtime.db.execute("SELECT text FROM provenance WHERE evidence_class='USER_REPORT'").fetchone()[0],REPORT)
