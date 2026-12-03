"""Staged real-Harness and native-Nav2 memory lifecycle acceptance."""
import argparse
import json
from pathlib import Path
import time
import uuid

from .dsh_profile import save
from .dsh_runner import Gateway


class Trial:
    def __init__(self,gateway,output,fixture):
        self.gateway=gateway;self.output=output;self.fixture=fixture
        self.path=output/'case-state.json'
        self.state=json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {
            'scope':'REAL_HARNESS_NATIVE_NAV2_AND_MAP_MIGRATION','stages':[],'turns':[]}

    def ui_state(self):
        suffix='?conversation='+self.state['conversation'] if 'conversation' in self.state else ''
        return self.gateway.ui('/api/state'+suffix)

    def checkpoint(self):save(self.path,self.state)

    def wait(self,predicate,seconds=180):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            value=predicate()
            if value:return value
            time.sleep(.4)
        raise AssertionError('staged acceptance condition timed out')

    def chat(self,text,authorized=False):
        body={'conversation':self.state['conversation'],'text':text,'recordable':False,
              'allow_navigation':authorized,'nonce':str(uuid.uuid4())}
        turn=self.gateway.ui('/api/chat',body)['turn_id']
        self.state['turns'].append({'turn_id':turn,'input':body});self.checkpoint()
        def ended():
            current=next(item for item in self.ui_state()['messages'] if item['id']==turn)
            return current if current['state'] not in ('RUNNING','QUEUED') else None
        current=self.wait(ended)
        self.state['turns'][-1]['result']=current;self.checkpoint()
        if current['state']!='DONE':raise AssertionError('model turn did not complete: '+current['state'])
        return current

    def task_ids(self):return {item['task_id'] for item in self.ui_state()['tasks']}

    def no_task(self,text,original=True):
        before=self.task_ids();reply=self.chat(text)
        if self.task_ids()!=before:raise AssertionError('read-only request created a business task')
        if original and self.fixture['report'] not in reply['response']:raise AssertionError('original report was not quoted completely')
        return reply

    def navigate(self,key):
        self.wait(lambda:self.ui_state().get('navigation',{}).get('ready'))
        before=self.task_ids();self.chat('去配电柜一次。',True)
        after=self.ui_state();new=[item for item in after['tasks'] if item['task_id'] not in before]
        if len(new)!=1 or new[0]['template_id']!='inspect_place':raise AssertionError('explicit go did not create exactly one navigation task')
        identifier=new[0]['task_id']
        def success():
            task=next(item for item in self.ui_state()['tasks'] if item['task_id']==identifier)
            if task['state'] in ('FAILED','CANCELLED'):raise AssertionError('navigation failed: '+json.dumps(task,ensure_ascii=False))
            return task if task['state']=='SUCCEEDED' else None
        task=self.wait(success)
        effect=task['execution_result']
        if effect['dispatches']!=1 or effect['nav2_status']!=4 or effect['evidence_class']!='NAV2_SIM':
            raise AssertionError('navigation has no single-dispatch native success')
        self.state[key]=task;self.checkpoint()
        return task

    def initial(self):
        current=self.ui_state()
        if not current.get('navigation',{}).get('ready'):raise AssertionError('native simulation is not ready')
        self.state['space']=current['conversation']['space']
        self.state['conversation']=self.gateway.ui('/api/conversation',{'space':self.state['space']})['conversation_id']
        self.state['initial_tasks']=list(self.task_ids());self.checkpoint()
        self.no_task('上次说漏水的地方，现在能不能去？先告诉我，不要发任务。')
        self.navigate('first_navigation')
        self.no_task('查一下刚才任务的结果，再读回上次漏水报告的原文。')
        self.state['stages'].append('INITIAL_COMPLETE');self.checkpoint()

    def migrate(self):
        before=self.task_ids();current=self.ui_state()
        publication=self.gateway.ui('/api/map',{'space':self.state['space'],'map':'B',
            'request_id':str(uuid.uuid4()),'expected_revision':current['publication']['revision']})
        if not publication['published']:raise AssertionError('map B publication did not finish')
        self.state['conversation']=self.gateway.ui('/api/conversation',{'space':self.state['space']})['conversation_id']
        self.checkpoint();reply=self.no_task('上次说漏水的地方')
        reviews=self.ui_state()['binding_reviews']
        if len(reviews)!=1 or reviews[0]['entity_uuid']!=self.fixture['entity_uuid'] or len(reviews[0]['candidates'])!=2:
            raise AssertionError('same-place ambiguity was not retained')
        if self.task_ids()!=before:raise AssertionError('map publication/query created a task')
        self.state['binding_before_confirmation']=reviews[0]
        self.state['ambiguity_answer']=reply['response'];self.state['stages'].append('MIGRATION_QUERY_COMPLETE');self.checkpoint()

    def confirm(self,node):
        before=self.task_ids();review=self.ui_state()['binding_reviews'][0]
        selected=next(item for item in review['candidates'] if item['reference_node_id']==node)
        fields={'form':review['form'],'option_id':selected['option_id'],'request_id':str(uuid.uuid4()),
                'note':'自动化验收中的可信操作员选择：同一观测候选节点 '+str(node)}
        confirmed=self.gateway.ui('/api/review',{'space':self.state['space'],'action':'confirm_binding','fields':fields})
        if confirmed.get('navigation_dispatched') is not False:raise AssertionError('binding confirmation dispatched navigation')
        self.state['binding_confirmation']=confirmed
        self.no_task('刚才确认的地点和原文还在吗？')
        if self.task_ids()!=before:raise AssertionError('confirmation/query created a task')
        self.state['stages'].append('CONFIRMATION_QUERY_COMPLETE');self.checkpoint()

    def migrated_go(self):
        self.navigate('migrated_navigation')
        self.state['stages'].append('MIGRATED_NAVIGATION_COMPLETE');self.checkpoint()

    def final(self):
        self.state['conversation']=self.gateway.ui('/api/conversation',{'space':self.state['space']})['conversation_id']
        self.checkpoint();self.no_task('上次说漏水的地方')
        tasks=self.ui_state()['tasks']
        for key in ('first_navigation','migrated_navigation'):
            old=self.state[key];current=next(item for item in tasks if item['task_id']==old['task_id'])
            if current['state']!='SUCCEEDED' or current['execution_result']['goal_uuid']!=old['execution_result']['goal_uuid']:
                raise AssertionError('new model session did not retain the old native result')
        if len(tasks)!=len(self.state['initial_tasks'])+2:raise AssertionError('unexpected additional task')
        self.state.update(passed=True,new_navigation_tasks=2,stages=[*self.state['stages'],'FINAL_SESSION_COMPLETE'])
        self.checkpoint()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection',type=Path,required=True)
    parser.add_argument('--fixture',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--stage',choices=('initial','migrate','confirm','migrated-go','final'),required=True)
    parser.add_argument('--node',type=int,default=11)
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    trial=Trial(Gateway(args.connection),args.output,json.loads(args.fixture.read_text(encoding='utf-8')))
    try:
        if args.stage=='confirm':trial.confirm(args.node)
        elif args.stage=='migrated-go':trial.migrated_go()
        else:getattr(trial,args.stage)()
    except BaseException as error:
        trial.state.setdefault('failures',[]).append({'stage':args.stage,'type':type(error).__name__,'message':str(error)})
        trial.checkpoint();raise
    print(json.dumps({'stage':args.stage,'completed':True}))


if __name__=='__main__':main()
