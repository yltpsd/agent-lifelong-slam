"""Scripted HTTP/7-tool integration with genuine Nav2 simulation receipts."""
import argparse
import json
from pathlib import Path
import sqlite3
import time
import urllib.request
import uuid

from gazebo_trial.acceptance import Client
from .fixture import REPORT


class Trial(Client):
    def turn(self,text,allow=False):
        self.request('/api/chat',{'conversation':self.cid,'text':text,'recordable':False,
                                  'allow_navigation':allow,'nonce':str(uuid.uuid4())})
        return self.request('/runner/claim',{},runner=True)

    def tool(self,job,name,args):
        body={'name':name,'arguments':args,'call_id':str(uuid.uuid4())}
        request=urllib.request.Request(self.url+'/mcp/call',data=json.dumps(body,ensure_ascii=False).encode(),
            headers={'Content-Type':'application/json','Authorization':'Bearer '+job['ticket']})
        with self.opener.open(request,timeout=30) as response:value=json.load(response)
        result=value['data']['structuredContent']
        assert result['status']!='REJECTED',result
        self.events.append({'tool':name,'arguments':args,'result':result})
        return result

    def done(self,job):
        self.request('/runner/complete',{'job_id':job['job_id'],'answer':'自动集成验收回合结束；不作为模型行为证据。'},runner=True)

    def until(self,predicate,timeout=60):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            value=predicate()
            if value:return value
            time.sleep(.2)
        raise AssertionError('integration condition timed out')

    def effect(self,task_id):
        with sqlite3.connect(self.root/'sim/effects.sqlite') as effects:
            effects.row_factory=sqlite3.Row
            with sqlite3.connect(next((self.root/'workbench/spaces').glob('*/publication/generations/*/tasks.sqlite'))) as tasks:
                action=tasks.execute('SELECT id FROM actions WHERE task_id=?',(task_id,)).fetchone()
            return dict(effects.execute('SELECT * FROM effects WHERE id=?',action).fetchone()) if action else None

    def start(self):
        job=self.turn('去配电柜一次',True)
        args={'template_id':'inspect_place','target_query':'配电柜'}
        first=self.tool(job,'start_task',args)
        second=self.tool(job,'start_task',args)
        assert first['data']['task_id']==second['data']['task_id']
        self.done(job)
        task=first['data']['task_id']
        self.until(lambda:self.effect(task) and self.effect(task)['state']=='RUNNING')
        return task

    def recall(self):
        job=self.turn('上次说漏水的地方，现在能去吗？')
        system=self.tool(job,'get_system_context',{})
        hit,=self.tool(job,'find_places',{'query':'漏水','search_by':'report'})['data']['items']
        report=json.loads((self.root/'fixture.json').read_text())['report_id']
        text=self.tool(job,'read_place',{'place_ref':hit['place_ref'],'view':'report','report_id':report})['data']['text']
        tasks=self.tool(job,'read_place',{'place_ref':hit['place_ref'],'view':'tasks'})['data']
        self.done(job)
        assert text==REPORT
        return {'entity_uuid':hit['entity_uuid'],'original_exact':True,'navigation_ready':system['data']['navigation_ready'],'tasks':tasks}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    args=parser.parse_args()
    root=args.root.resolve()
    result={'passed':False,'scope':'SCRIPTED_PROTOCOL_AND_NATIVE_NAV2_SIMULATION',
            'model_inference':False,'physical_robot_connected':False}
    trial=None
    try:
        trial=Trial(root);trial.events=[]
        trial.until(lambda:trial.state().get('simulation',{}).get('ready'))
        with sqlite3.connect(root/'sim/effects.sqlite') as db:
            assert db.execute('SELECT COUNT(*) FROM effects').fetchone()[0]==0
        result['first_recall']=trial.recall()
        with sqlite3.connect(root/'sim/effects.sqlite') as db:
            assert db.execute('SELECT COUNT(*) FROM effects').fetchone()[0]==0
        cancelled=trial.start()
        job=trial.turn('取消刚才的任务')
        trial.tool(job,'get_task',{'task_id':cancelled})
        trial.tool(job,'respond_to_task',{'task_id':cancelled,'action':'cancel'})
        trial.done(job)
        trial.until(lambda:trial.task(cancelled)['state']=='CANCELLED')
        result['cancelled_effect']=trial.effect(cancelled)
        assert json.loads(result['cancelled_effect']['result'])['nav2_status']==5
        restarted=trial.start()
        old=trial.effect(restarted)
        (root/'restart-executor').touch(exist_ok=False)
        trial.until(lambda:not (root/'restart-executor').exists())
        settled={'SUCCEEDED','CANCELLED','FAILED','WAITING_CAPABILITY','NEEDS_REVALIDATION'}
        trial.until(lambda:trial.task(restarted)['state'] in settled,timeout=120)
        trial.until(lambda:trial.effect(restarted)['state'] in ('SUCCEEDED','CANCELLED'))
        result['recovered_effect']=trial.effect(restarted)
        result['recovered_task_state']=trial.task(restarted)['state']
        result['recovered_task']=trial.task(restarted)
        if result['recovered_task_state']=='FAILED':
            assert result['recovered_task']['error']=='ACTION_CANCELLED'
        assert result['recovered_effect']['goal_uuid']==old['goal_uuid']
        assert result['recovered_effect']['dispatches']==result['cancelled_effect']['dispatches']==1
        if result['recovered_task_state']!='SUCCEEDED':
            assert json.loads(result['recovered_effect']['result'])['nav2_status']==5
            # A fresh gate may arrive after the restart interlock cancels the old goal.
            # Keep that native outcome; only a new explicit user request may start again.
            if result['recovered_task_state'] not in ('CANCELLED','FAILED'):
                job=trial.turn('取消上一个等待恢复的任务')
                trial.tool(job,'get_task',{'task_id':restarted})
                trial.tool(job,'respond_to_task',{'task_id':restarted,'action':'cancel'})
                trial.done(job)
                trial.until(lambda:trial.task(restarted)['state']=='CANCELLED')
            succeeded=trial.start()
            trial.until(lambda:trial.task(succeeded)['state']=='SUCCEEDED',timeout=120)
            result['explicit_new_effect']=trial.effect(succeeded)
            assert result['explicit_new_effect']['dispatches']==1
        with sqlite3.connect(root/'sim/effects.sqlite') as db:
            queries=db.execute("SELECT COUNT(*) FROM events WHERE action_id=? AND event='nav2_result_query'",(old['id'],)).fetchone()[0]
            assert queries>=1
            result['native_uuid_recovery_queries']=queries
            result['goal_count']=db.execute('SELECT COUNT(*) FROM effects').fetchone()[0]
            assert result['goal_count']==(3 if 'explicit_new_effect' in result else 2)
        state=trial.state()
        new=trial.request('/api/conversation',{'space':state['conversation']['space']})
        trial.cid=new['conversation_id']
        result['new_session_recall']=trial.recall()
        assert result['new_session_recall']['entity_uuid']==result['first_recall']['entity_uuid']
        with sqlite3.connect(root/'sim/effects.sqlite') as db:
            assert db.execute('SELECT COUNT(*) FROM effects').fetchone()[0]==result['goal_count']
        with sqlite3.connect(next((root/'workbench/spaces').glob('*/publication/generations/*/tasks.sqlite'))) as db:
            assert db.execute("SELECT COUNT(*) FROM provenance WHERE evidence_class='NAV2_SIM'").fetchone()[0]==1
            result['navigation_reports']=1
        result['passed']=True
    except BaseException as error:
        result['failure']={'type':type(error).__name__,'message':str(error)}
        raise
    finally:
        result['tool_trace']=trial.events if trial else []
        (root/'nav2_acceptance.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'passed':True,'navigation_reports':1,'goal_count':result['goal_count']}))


if __name__=='__main__':main()
