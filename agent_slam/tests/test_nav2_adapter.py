import json
from pathlib import Path
import tempfile
import unittest
import uuid

from agent_runtime.common import RuntimeErrorA1, encode
from agent_slam.go2_contract.gate_contract import GateError
from agent_slam.nav2_adapter import Nav2Executor, Nav2Inspector, Nav2Runtime, configuration
from gazebo_trial.adapter import GazeboInspector
from memory_v2.geometry import fixture_provider, pose


class Clock:
    value=20.

    def __call__(self):
        return self.value


class Transport:
    def __init__(self):
        self.sends=[]
        self.queries=[]
        self.cancels=[]
        self.terminal=None
        self.callback=None
        self.raise_on_send=False

    def ready(self):
        return True

    def send(self,goal,target,accepted,finished):
        self.sends.append(goal)
        if self.raise_on_send:
            raise ConnectionError('synthetic lost send response')
        self.callback=finished
        accepted(True)

    def query(self,goal,finished):
        self.queries.append(goal)
        if self.terminal is not None:
            finished(self.terminal)
        return True

    def cancel(self,goal):
        self.cancels.append(goal)
        return True


class QuadrupedNav2Adapter(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.clock=Clock()
        self.transport=Transport()
        self.store=Nav2Inspector(self.root/'sim',monotonic=self.clock)
        self.addCleanup(self.store.close)
        self.config={'execution_mode':'SIMULATION','executor_session':'nav2-session-1',
                     'robot_session':'robot-localization-1','robot_map_id':'map-a',
                     'robot_manifest_sha256':'a'*64,
                     'robot_alignment_epoch':1,
                     'map_context':{key:fixture_provider().context[key] for key in
                                    ('map_uuid','db_lineage','published_revision','alignment_epoch','graph_revision')}}
        self.write_config()
        self.executor=Nav2Executor(self.store,self.transport,monotonic=self.clock)
        self.gate_sequence=0
        self.gate()

    def write_config(self):
        (self.store.root/'executor.json').write_text(encode(self.config))

    def gate(self,**changes):
        self.gate_sequence+=1
        gate={'schema':'go2edge.mid360.localization.v1','session_id':'robot-localization-1','map_id':'map-a',
              'map_manifest_sha256':'a'*64,'gate_sequence':self.gate_sequence,
              'bridge_sequence':self.gate_sequence,'source_sequence':self.gate_sequence,'adapter_sequence':self.gate_sequence,
              'alignment_epoch':1,'reliable':True,'estimate_available':True,'pose_valid':True,
              'mode':'mid360_lio','map_base':{'x':0.,'y':0.,'yaw':0.},'pose_unix_ns':1000000000}
        gate.update(changes)
        result=self.executor.update_gate(gate)
        self.executor.health()
        return result

    def submit(self,name='action_one'):
        payload={'target_pose':pose((20.,2.,0.)),'map_epoch':self.store.config()['map_epoch'],
                 'execution_mode':'SIMULATION','entity_uuid':'synthetic-place'}
        self.store.submit(name,payload)
        return payload

    def test_submit_and_retries_send_one_goal(self):
        payload=self.submit()
        self.executor.step()
        self.store.submit('action_one',payload)
        self.executor.step()
        self.assertEqual(len(self.transport.sends),1)
        self.transport.callback(4)
        self.executor.finish('action_one',4)
        receipt=self.store.query('action_one')
        self.assertEqual((receipt['state'],receipt['dispatches']),('SUCCEEDED',1))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM events WHERE event='nav2_terminal_result'").fetchone()[0],1)

    def test_stale_gate_requests_cancel_once(self):
        self.submit()
        self.executor.step()
        self.clock.value+=2.
        self.executor.health()
        self.assertFalse(self.store.available)
        self.executor.step()
        self.executor.step()
        self.assertEqual(self.transport.cancels,self.transport.sends)
        self.transport.callback(5)
        self.assertEqual(self.store.query('action_one')['state'],'CANCELLED')

    def test_restart_queries_original_uuid_and_does_not_send_again(self):
        self.submit()
        self.executor.step()
        goal=self.transport.sends[0]
        self.executor=Nav2Executor(self.store,self.transport,monotonic=self.clock)
        self.gate()
        self.transport.terminal=4
        self.executor.step()
        self.assertEqual(self.transport.queries,[goal])
        self.assertEqual(self.transport.sends,[goal])
        self.assertEqual(self.store.query('action_one')['state'],'SUCCEEDED')

    def test_unknown_status_keeps_old_goal_and_blocks_another(self):
        self.submit()
        self.executor.step()
        self.executor=Nav2Executor(self.store,self.transport,monotonic=self.clock)
        self.gate()
        self.submit('action_two')
        self.transport.terminal=0
        self.executor.step()
        self.executor.step()
        self.assertIsNone(self.store.query('action_one'))
        self.assertEqual(len(self.transport.sends),1)

    def test_lost_send_response_never_reissues_goal(self):
        self.transport.raise_on_send=True
        self.submit()
        self.executor.step()
        self.transport.terminal=0
        self.executor.step()
        self.assertEqual(len(self.transport.sends),1)
        self.assertTrue(self.transport.queries)

    def test_new_executor_session_keeps_old_unknown_and_accepts_a_new_action(self):
        self.submit()
        self.executor.step()
        self.config['executor_session']='nav2-session-2'
        self.write_config()
        self.executor=Nav2Executor(self.store,self.transport,monotonic=self.clock)
        self.gate()
        self.submit('action_two')
        self.executor.step()
        self.assertEqual(len(self.transport.sends),2)
        self.assertIsNone(self.store.query('action_one'))

    def test_wrong_robot_map_or_session_invalidates_gate(self):
        for change in ({'session_id':'other-robot-session'},{'map_id':'other-map'},{'alignment_epoch':2}):
            with self.assertRaises(GateError):
                self.gate(**change)
            self.assertFalse(self.executor.health()['ready'])
        self.gate()
        self.assertTrue(self.store.available)

    def test_live_mode_config_is_rejected_in_this_simulation_adapter(self):
        self.config['execution_mode']='LIVE'
        self.write_config()
        with self.assertRaises(RuntimeErrorA1):
            configuration(self.store.root/'executor.json')

    def test_existing_gazebo_ledger_cannot_be_relabelled(self):
        root=self.root/'legacy'
        legacy=GazeboInspector(root)
        try:
            with legacy.db:
                legacy.db.execute("INSERT INTO effects(id,fingerprint,payload,state) VALUES('old','old','{}','UNKNOWN')")
            with self.assertRaises(RuntimeErrorA1):
                Nav2Inspector(root)
            self.assertEqual(legacy.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0],1)
        finally:
            legacy.close()

    def test_runtime_uses_same_report_pipeline_with_nav2_evidence(self):
        self.runtime_terminal(4,'SUCCEEDED',1)

    def test_unsolicited_cancel_retains_native_receipt_without_success_report(self):
        self.runtime_terminal(5,'FAILED',0)

    def runtime_terminal(self,status,state,reports):
        provider=fixture_provider()
        provider.context['execution_session']=self.config['executor_session']
        runtime=Nav2Runtime(self.root/'runtime',provider=provider,mode='SIMULATION',inspector=self.store)
        try:
            context=runtime.begin_turn('operator')
            def call(name,args):
                return runtime.invoke({'name':name,'arguments':args},context,request_id=str(uuid.uuid4()))
            created=call('start_task',{'template_id':'register_place','target_query':'配电柜'})
            entity=runtime.run_until_wait(created['data']['task_id'])['entity_uuid']
            runtime._memory_call('save_place',{'entity_uuid':entity,'expected_entity_revision':1,
                 'sample_time_ns':provider.context['pose_stamp_ns']},str(uuid.uuid4()))
            accepted=call('start_task',{'template_id':'inspect_place','target_query':'配电柜'})
            task=accepted['data']['task_id']
            runtime.run_until_wait(task)
            self.executor.step()
            self.transport.callback(status)
            done=runtime.run_until_wait(task)
            self.assertEqual(done['state'],state)
            self.assertEqual(done['execution_result']['nav2_status'],status)
            self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],reports)
            if status==4:self.assertEqual(done['result']['evidence_class'],'NAV2_SIM')
            else:
                self.assertEqual(done['error'],'ACTION_CANCELLED')
                receipt=runtime.db.execute('SELECT receipt FROM actions').fetchone()[0]
                self.assertEqual(json.loads(receipt)['result']['nav2_status'],5)
        finally:
            runtime.close()
