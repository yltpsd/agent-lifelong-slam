import contextlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
import uuid

from agent_runtime.common import RuntimeErrorA1, encode
from gazebo_trial.adapter import GazeboInspector, GazeboRuntime
from memory_v2.geometry import fixture_provider
from rtab_nav_trial.unknown_review import resolve


class LateReceiptReview(unittest.TestCase):
    """Synthetic executor evidence exercises the real commit and task engines."""
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        sim=self.root/'sim'
        sim.mkdir()
        (sim/'health.json').write_text(encode({'ready':True,'monotonic_stamp':time.monotonic(),'run_id':'old-world'}))
        self.inspector=GazeboInspector(sim)
        self.r=GazeboRuntime(self.root/'runtime',provider=fixture_provider(),mode='SIMULATION',inspector=self.inspector)
        ctx=self.r.begin_turn('operator')
        def call(name,args):
            return self.r.invoke({'name':name,'arguments':args},ctx,request_id=str(uuid.uuid4()))
        registered=call('start_task',{'template_id':'register_place','target_query':'配电柜'})
        entity=self.r.run_until_wait(registered['data']['task_id'])['entity_uuid']
        self.r._memory_call('save_place',{'entity_uuid':entity,'expected_entity_revision':1,
            'sample_time_ns':self.r.provider.context['pose_stamp_ns']},str(uuid.uuid4()))
        pending=call('start_task',{'template_id':'inspect_place','target_query':'配电柜'})
        self.tid=pending['data']['task_id']
        self.r.run_until_wait(self.tid)
        self.aid=self.r.task(self.tid)['action_id']
        self.goal=str(uuid.uuid4())
        with self.inspector.db:
            self.inspector.db.execute("UPDATE effects SET state='UNKNOWN',dispatches=1,goal_uuid=? WHERE id=?",(self.goal,self.aid))
            self.inspector.event(self.aid,'nav2_send_intent')
        self.r.tick(self.tid)
        self.assertEqual(self.r.task(self.tid)['state'],'RECOVERING')
        db=sqlite3.connect(self.root/'operator.sqlite')
        db.row_factory=sqlite3.Row
        db.executescript('''CREATE TABLE stack_unknown_effects(action_id TEXT PRIMARY KEY,task_id TEXT,goal_uuid TEXT,old_run TEXT,status TEXT);
            CREATE TABLE stack_unknown_resolutions(id TEXT PRIMARY KEY,action_id TEXT UNIQUE,fingerprint TEXT,receipt TEXT,response TEXT,principal TEXT,payload TEXT);''')
        with db:
            db.execute('INSERT INTO stack_unknown_effects VALUES(?,?,?,?,?)',(self.aid,self.tid,self.goal,'old-world','HELD'))
        self.app=SimpleNamespace(db=db,subject='operator',runtime=lambda _:self.r,
                                 coordinator=lambda _:SimpleNamespace(lease=contextlib.nullcontext))
        self.fields={'action_id':self.aid,'request_id':str(uuid.uuid4()),'note':'核对原执行器回执'}

    def tearDown(self):
        self.r.close()
        self.inspector.close()
        self.app.db.close()

    def terminal(self,state):
        value={'text':'合成执行器终态回执','nav2_status':{'SUCCEEDED':4,'FAILED':6,'CANCELLED':5}[state],
               'simulator_run':'old-world'}
        with self.inspector.db:
            self.inspector.db.execute('UPDATE effects SET state=?,result=? WHERE id=?',(state,encode(value),self.aid))
            self.inspector.event(self.aid,'nav2_terminal_result',value)

    def test_unknown_without_terminal_evidence_stays_held(self):
        with self.assertRaises(RuntimeErrorA1) as error:
            resolve(self.app,'space',self.fields)
        self.assertEqual(error.exception.code,'RECEIPT_UNAVAILABLE')
        self.assertEqual(self.app.db.execute('SELECT status FROM stack_unknown_effects').fetchone()[0],'HELD')
        self.assertEqual(self.r.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],0)

    def test_success_commits_once_even_if_operator_response_is_lost(self):
        self.terminal('SUCCEEDED')
        first=resolve(self.app,'space',self.fields)
        self.assertEqual(first['terminal_state'],'SUCCEEDED')
        self.assertFalse(first['navigation_dispatched'])
        self.assertEqual(first,resolve(self.app,'space',self.fields))
        with self.app.db:
            self.app.db.execute('UPDATE stack_unknown_resolutions SET response=NULL')
        self.assertEqual(first,resolve(self.app,'space',self.fields))
        self.assertEqual(self.r.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],1)
        self.assertEqual(self.inspector.db.execute('SELECT dispatches FROM effects').fetchone()[0],1)

    def test_failed_receipt_closes_without_success_report(self):
        self.terminal('FAILED')
        done=resolve(self.app,'space',self.fields)
        self.assertEqual(done['terminal_state'],'FAILED')
        self.assertEqual(self.r.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],0)

    def test_restart_after_report_body_commit_recovers_same_result(self):
        self.terminal('SUCCEEDED')
        def stop_after_body(stage):
            if stage=='after_report_body_commit':
                raise InterruptedError('synthetic post-commit interruption')
        self.r.fault=stop_after_body
        with self.assertRaises(InterruptedError):
            resolve(self.app,'space',self.fields)
        self.r.close()
        self.r=GazeboRuntime(self.root/'runtime',provider=fixture_provider(),mode='SIMULATION',inspector=self.inspector)
        completed=resolve(self.app,'space',self.fields)
        self.assertEqual(completed['terminal_state'],'SUCCEEDED')
        self.assertEqual(self.r.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],1)
        self.assertEqual(self.inspector.db.execute('SELECT dispatches FROM effects').fetchone()[0],1)

    def test_cancelled_receipt_closes_without_success_report(self):
        self.terminal('CANCELLED')
        done=resolve(self.app,'space',self.fields)
        self.assertEqual(done['terminal_state'],'CANCELLED')
        self.assertEqual(self.r.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],0)
