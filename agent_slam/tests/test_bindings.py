from pathlib import Path
import tempfile
import unittest
import uuid

from agent_runtime.common import RuntimeErrorA1
from agent_slam.fixture import prepare, REPORT
from rtab_live.workbench import RTABWorkbench


class BindingConfirmation(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=prepare(Path(temp.name)/'case')
        self.app=RTABWorkbench(self.root/'workbench',True)
        self.cid=self.app.state()['conversation']['id']
        self.sid=self.app.conversation(self.cid)['space']
        self.app.publish_map(self.sid,'B',str(uuid.uuid4()),1)

    def tearDown(self):
        self.app.close()

    def request(self, choice=0):
        pending,=self.app.state(self.cid)['binding_reviews']
        self.assertEqual([10,11], [x['reference_node_id'] for x in pending['candidates']])
        return {'form':pending['form'],'option_id':pending['candidates'][choice]['option_id'],
                'request_id':str(uuid.uuid4()),'note':'操作员核对候选位置后确认'}

    def test_operator_can_choose_either_verified_candidate_without_creating_task(self):
        fields=self.request(choice=1)
        before=len(self.app.state(self.cid)['tasks'])
        accepted=self.app.review_action(self.sid,'confirm_binding',fields)
        self.assertEqual(accepted['reference_node_id'],11)
        self.assertFalse(accepted['navigation_dispatched'])
        self.assertEqual(self.app.state(self.cid)['binding_reviews'],[])
        self.assertEqual(len(self.app.state(self.cid)['tasks']),before)
        runtime=self.app.runtime(self.sid)
        row=runtime.db.execute('SELECT id FROM provenance').fetchone()
        self.assertEqual(runtime.report(runtime.begin_turn(self.app.subject),row['id'])['text'],REPORT)

    def test_duplicate_and_response_loss_retry_do_not_migrate_twice(self):
        fields=self.request()
        first=self.app.review_action(self.sid,'confirm_binding',fields)
        self.assertEqual(first['reference_node_id'],10)
        self.assertEqual(first,self.app.review_action(self.sid,'confirm_binding',fields))
        with self.app.db:
            self.app.db.execute('UPDATE binding_confirmations SET response=NULL WHERE id=?',(fields['request_id'],))
        self.app.close()
        self.app=RTABWorkbench(self.root/'workbench',True)
        retried=self.app.review_action(self.sid,'confirm_binding',fields)
        self.assertEqual(first,retried)

    def test_old_confirmation_is_rejected_after_map_change(self):
        fields=self.request()
        self.app.publish_map(self.sid,'A',str(uuid.uuid4()),2)
        with self.assertRaises(RuntimeErrorA1) as error:
            self.app.review_action(self.sid,'confirm_binding',fields)
        self.assertEqual(error.exception.code,'STALE_GENERATION')

    def test_changing_candidate_under_one_request_id_is_rejected(self):
        pending,=self.app.state(self.cid)['binding_reviews']
        fields=self.request()
        self.app.review_action(self.sid,'confirm_binding',fields)
        fields['option_id']=pending['candidates'][1]['option_id']
        with self.assertRaises(RuntimeErrorA1) as error:
            self.app.review_action(self.sid,'confirm_binding',fields)
        self.assertEqual(error.exception.code,'IDEMPOTENCY_KEY_REUSED')

    def test_confirmation_form_survives_restart(self):
        fields=self.request()
        self.app.close()
        self.app=RTABWorkbench(self.root/'workbench',True)
        self.assertEqual(self.app.review_action(self.sid,'confirm_binding',fields)['reference_node_id'],10)

    def test_unavailable_geometry_keeps_history_and_operator_state_readable(self):
        runtime=self.app.runtime(self.sid)
        runtime.provider.available=False
        state=self.app.state(self.cid)
        pending,=state['binding_reviews']
        self.assertEqual(pending['candidates'],[])
        self.assertEqual(pending['reason'],'GEOMETRY_UNAVAILABLE')
        self.assertNotIn('form',pending)
        report=runtime.db.execute('SELECT id FROM provenance').fetchone()[0]
        self.assertEqual(self.app.report_detail(self.sid,report)['text'],REPORT)
