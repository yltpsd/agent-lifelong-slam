from pathlib import Path
import tempfile
import unittest
import uuid

from workbench.core import Workbench
from rtab_nav_trial.stack_recovery import StackWorkbench


class IsolatedStack(StackWorkbench):
    """Exercise the production turn/permission path without a ROS process."""
    create_space = Workbench.create_space
    coordinator = Workbench.coordinator
    state = Workbench.state

    def navigation_ready(self, runtime):
        return False


class MemoryDuringOutage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'workbench'
        self.app = IsolatedStack(self.root, True)
        self.cid = self.app.state()['conversation']['id']

    def tearDown(self):
        self.app.close()

    def begin(self, text, recordable=False, allow_navigation=False):
        nonce = str(uuid.uuid4())
        result = self.app.enqueue(self.cid, text, recordable, nonce, allow_navigation)
        self.assertEqual(result, self.app.enqueue(self.cid, text, recordable, nonce, allow_navigation))
        job = self.app.claim_job()
        return result['turn_id'], job

    def test_save_report_and_query_after_restart_while_navigation_is_closed(self):
        tid, job = self.begin('登记配电柜')
        result = self.app.tool(tid, 'start_task', {'template_id':'register_place','target_query':'配电柜'})
        self.assertEqual(result['structuredContent']['execution']['state'], 'SUCCEEDED')
        entity = result['structuredContent']['execution']['entity_uuid']
        self.app.complete_job(job['job_id'], '登记完成')

        text = '  配电柜旁有漏水。\n定位中断时记录的原话。  '
        tid, job = self.begin(text, recordable=True)
        data = self.app.tool(tid, 'find_places', {'query':'配电柜'})['structuredContent']['data']
        ref = data['items'][0]['place_ref']
        args = {'place_ref':ref, 'message_ref':job['message_ref']}
        first = self.app.tool(tid, 'record_user_report', args)['structuredContent']['execution']
        second = self.app.tool(tid, 'record_user_report', args)['structuredContent']['execution']
        self.assertEqual(first['state'], 'SUCCEEDED')
        self.assertEqual(first['task_id'], second['task_id'])
        report_id = first['result']['report_id']
        self.app.complete_job(job['job_id'], '保存完成')

        self.app.close()
        self.app = IsolatedStack(self.root, True)
        sid = self.app.conversation(self.cid)['space']
        self.cid = self.app.db.execute('SELECT id FROM conversations').fetchone()[0]
        tid, job = self.begin('上次说漏水的地方')
        hit, = self.app.tool(tid, 'find_places', {'query':'漏水','search_by':'report'})['structuredContent']['data']['items']
        self.assertEqual(hit['entity_uuid'], entity)
        full = self.app.tool(tid, 'read_place', {'place_ref':hit['place_ref'],'view':'report','report_id':report_id})['structuredContent']['data']
        self.assertEqual(full['text'], text)
        runtime = self.app.runtime(sid)
        self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0], 1)
        self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0], 0)
        self.app.complete_job(job['job_id'], '查询完成')

        tid, job = self.begin('去配电柜一次', allow_navigation=True)
        denied = self.app.tool(tid, 'start_task', {'template_id':'inspect_place','target_query':'配电柜'})
        self.assertEqual(denied['structuredContent']['error']['code'], 'NAVIGATION_AWAITING_MAP_CONFIRMATION')
        self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0], 0)
        self.app.complete_job(job['job_id'], '导航关闭')
