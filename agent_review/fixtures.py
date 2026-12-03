"""Build new race fixtures using the unchanged A1 and C4 components."""
import json,uuid
from pathlib import Path
from unittest.mock import patch
from agent_publication.fixtures import synthetic,SUBJECT
from agent_publication.coordinator import Coordinator,provider_for,save,load
from agent_runtime import SimulatedInspector
from agent_review.reconcile import ReviewCoordinator

def prepare(root,multiple=False):
    root=Path(root);synthetic(root);c=Coordinator(root)
    original=SimulatedInspector.cancel
    def racing(s,aid):
        if s.query(aid)['state']=='RUNNING':s.complete_for_test(aid,'Existing completed inspection result; synthetic evidence only.')
        return original(s,aid)
    try:
        if multiple:
            with c.lease() as (p,d):
                r,s=c.runtime(p,d)
                try:
                    first=load(root/'fixture.json')['task_id'];r.run_until_wait(first)
                    def call(name,args):return r.invoke({'name':name,'arguments':args},r.begin_turn(SUBJECT),request_id=str(uuid.uuid4()))
                    t=call('start_task',{'template_id':'register_place','target_query':'第二模拟点'})['data']['task_id'];entity=r.run_until_wait(t)['entity_uuid']
                    r._memory_call('save_place',{'entity_uuid':entity,'expected_entity_revision':1,'sample_time_ns':r.provider.context['pose_stamp_ns']},str(uuid.uuid4()))
                    second=call('start_task',{'template_id':'inspect_place','target_query':'第二模拟点'})['data']['task_id'];r.run_until_wait(second)
                    r.provider=provider_for({'kind':'TEST_FIXTURE','version':2});r.memory.provider=r.provider
                    with patch.object(SimulatedInspector,'cancel',racing):
                        r.run_until_wait(first);r.run_until_wait(second)
                finally:r.close();s.close()
        with patch.object(SimulatedInspector,'cancel',racing):result=c.publish({'kind':'TEST_FIXTURE','version':2})
        assert result['reason']=='WAITING_REVIEW';save(root/'waiting_setup.json',{'result':result,'status':c.status(),'multiple':multiple})
    finally:c.close()

def payload(c,actor,index=0,disposition='accept_completed',available=True):
    item=c.inspect(actor,available)['items'][index]
    return {'request_id':str(uuid.uuid4()),'review_id':item['review_id'],'snapshot_hash':item['snapshot_hash'],
            'disposition':disposition,'note':'Offline authorized review of preserved terminal receipt.'}

def prepare_pending_commit(root):
    root=Path(root);synthetic(root);c=Coordinator(root);fixture=load(root/'fixture.json')
    sim=SimulatedInspector(root/'external.sqlite')
    try:sim.complete_for_test(fixture['old_action_id'],'Existing completed inspection result; synthetic evidence only.')
    finally:sim.close()
    original=c.runtime
    def constrained(*args,**kwargs):
        r,s=original(*args,**kwargs);r.memory.policy['memory_disk_quota']=0;return r,s
    try:
        with patch.object(c,'runtime',constrained):result=c.publish({'kind':'TEST_FIXTURE','version':2})
        assert result['reason']=='WAITING_REVIEW'
        import sqlite3
        with sqlite3.connect(c.directory()/'tasks.sqlite') as db:
            task=json.loads(db.execute('SELECT data FROM tasks WHERE id=?',(fixture['task_id'],)).fetchone()[0])
            job=json.loads(db.execute('SELECT request FROM outbox WHERE id=?',(task['memory_request_id'],)).fetchone()[0])
        assert task['error']=='QUOTA_EXCEEDED'
        save(root/'pending_commit.json',{'task_id':task['id'],'memory_request_id':task['memory_request_id'],'report_id':job['evidence']['report_id']})
    finally:c.close()
