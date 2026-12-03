"""Scripted memory growth, portable restore and derived-index rebuild acceptance."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid

from gazebo_trial.acceptance import Client
from workbench.mcp import Server
from .backup import create, restore
from .fixture import prepare


def database(root):
    pointer=next((root/'workbench/spaces').glob('*/publication/CURRENT.json'))
    return pointer.parent/'generations'/json.loads(pointer.read_text())['generation']/'tasks.sqlite'


def bytes_used(root):
    return sum(path.stat().st_size for path in root.rglob('*') if path.is_file())


class Acceptance:
    def __init__(self,output,places,cycles,max_bytes):
        self.output=output
        self.places=places;self.cycles=cycles;self.max_bytes=max_bytes
        self.process=None;self.log=None;self.client=None
        self.records=[];self.locations=[];self.samples=[]
        self.result={'passed':False,'scope':'SCRIPTED_MEMORY_GROWTH_AND_RESTORE','model_inference':False,
                     'requested_places':places,'cycles':cycles,'reports_per_place_per_cycle':2}

    def start(self,root,label):
        self.root=root
        self.log=(self.output/(label+'.log')).open('wb')
        self.process=subprocess.Popen([sys.executable,'-m','agent_slam','--root',str(root/'workbench'),
                                       '--backend','recorded','--test-mode'],stdout=self.log,stderr=subprocess.STDOUT)
        deadline=time.monotonic()+40
        connection=root/'workbench/run/connection.json'
        while not connection.is_file():
            if self.process.poll() is not None:raise RuntimeError('workbench exited; inspect '+label+'.log')
            if time.monotonic()>=deadline:raise TimeoutError('workbench startup')
            time.sleep(.05)
        self.client=Client(root)

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                try:self.client.request('/runner/shutdown',{},runner=True)
                except Exception:self.process.terminate()
                try:self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:self.process.kill();self.process.wait()
            self.log.close();self.process=None

    def sample(self,stage):
        record=self.records[0]
        text='查回'+record['token']+'的原文与旧任务，先不要导航。'
        self.client.request('/api/chat',{'conversation':self.client.cid,'text':text,'recordable':False,
                                        'allow_navigation':False,'nonce':str(uuid.uuid4())})
        job=self.client.request('/runner/claim',{},runner=True)
        server=Server({'url':self.client.url,'ticket':job['ticket']})
        try:
            server.initialize({'protocolVersion':'2025-06-18'})
            def call(name,args):
                value=server.tools_call({'name':name,'arguments':args})['structuredContent']
                assert value['status']!='REJECTED',value
                return value['data']
            started=time.perf_counter()
            found,=call('find_places',{'query':record['token'],'search_by':'report'})['items']
            lookup_ms=(time.perf_counter()-started)*1000
            assert found['entity_uuid']==record['entity']
            raw=call('read_place',{'place_ref':found['place_ref'],'view':'report','report_id':record['report_id']})
            assert raw['text']==record['text']
            first=call('read_place',{'place_ref':found['place_ref'],'view':'tasks'})
            tasks=list(first['tasks']);cursor=first['cursor']
            while cursor:
                page=call('read_place',{'place_ref':found['place_ref'],'view':'tasks','cursor':cursor})
                tasks.extend(page['tasks']);cursor=page['cursor']
            expected={item['task_id'] for item in self.records if item['entity']==record['entity']}
            expected.add(self.locations[0]['task_id'])
            assert {task['task_id'] for task in tasks}==expected
            self.samples.append({'stage':stage,'reports_written':len(self.records),'lookup_ms':lookup_ms,
                'original_exact':True,'place_identity_preserved':True,'old_tasks_exact':len(tasks),
                'state_bytes':bytes_used(self.root)})
        finally:
            server.config.clear()
            self.client.request('/runner/complete',{'job_id':job['job_id'],
                'answer':'自动协议验收已核对原文和任务，不作为模型推理证据。'},runner=True)

    def run(self):
        root=prepare(self.output/'case')
        self.start(root,'workbench-growth')
        for index in range(self.places):
            saved,_=self.client.action('register',{'name':'长期记忆检查点%03d'%index})
            task=saved['result']['execution']
            self.locations.append({'entity':task['entity_uuid'],'task_id':task['task_id']})
        for cycle in range(self.cycles):
            sid=self.client.state()['conversation']['space']
            self.client.cid=self.client.request('/api/conversation',{'space':sid})['conversation_id']
            for index,place in enumerate(self.locations):
                for observation in range(2):
                    token='观测索引-%03d-%03d-%d'%(cycle,index,observation)
                    text='  '+token+'：'+('报告漏水。' if observation==0 else '更正说明：来源仍待核实。')+'\n原文路径 '+str(root)+'/maps  '
                    saved,_=self.client.action('report',{'entity_uuid':place['entity'],'text':text})
                    task=saved['result']['execution'];assert task['state']=='SUCCEEDED'
                    self.records.append({'entity':place['entity'],'task_id':task['task_id'],
                        'report_id':task['result']['report_id'],'text':text,'token':token})
            state=self.client.state()
            publication=self.client.request('/api/map',{'space':sid,'map':'B' if cycle%2==0 else 'A',
                'request_id':str(uuid.uuid4()),'expected_revision':state['publication']['revision']})
            assert publication['published']
            self.sample('cycle-'+str(cycle+1))
            if bytes_used(root)>self.max_bytes:raise RuntimeError('growth acceptance exceeded its state budget')
        self.stop()
        with closing(sqlite3.connect(database(root))) as db:
            assert db.execute('SELECT COUNT(*) FROM actions').fetchone()[0]==0
            assert db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0]==len(self.records)+1
        snapshot=create(root,self.output/'backup',self.max_bytes)
        root.rename(self.output/'source-unavailable')
        restored=self.output/'restored';restore(self.output/'backup',restored,self.max_bytes)
        removed=0
        for memory in (restored/'workbench/spaces').glob('*/publication/generations/*/memory'):
            for name in ('index.tsv','.state/entity_index.json'):
                path=memory/name
                if path.is_file():path.unlink();removed+=1
        self.start(restored,'workbench-restored')
        sid=self.client.state()['conversation']['space']
        self.client.cid=self.client.request('/api/conversation',{'space':sid})['conversation_id']
        self.sample('restored-and-index-rebuilt')
        for record in self.records:
            detail=self.client.request('/api/report',{'space':sid,'report_id':record['report_id']})
            assert detail['text']==record['text'] and detail['entity_uuid']==record['entity']
        self.stop()
        with closing(sqlite3.connect(database(restored))) as db:
            assert db.execute('SELECT COUNT(*) FROM actions').fetchone()[0]==0
            assert db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0]==len(self.records)+1
        self.result.update(passed=True,reports_exact=len(self.records),backup=snapshot,
            map_publications=self.cycles,derived_indices_removed=removed,navigation_actions=0,
            original_source_available=False,samples=self.samples,
            files_verified_after_restore=len(self.records),state_bytes=bytes_used(restored))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--places',type=int,default=12)
    parser.add_argument('--cycles',type=int,default=8)
    parser.add_argument('--max-state-bytes',type=int,default=512*1024**2)
    parser.add_argument('--cpu-count',type=int,default=4)
    args=parser.parse_args()
    if not (1<=args.places<=32 and 1<=args.cycles<=8 and args.places*(2*args.cycles+1)+2<=900):
        parser.error('use 1-32 places, 1-8 cycles and fewer than 900 generated tasks')
    if not 1<=args.cpu_count<=4:parser.error('--cpu-count must be between 1 and 4')
    cpus=sorted(os.sched_getaffinity(0))[:args.cpu_count]
    os.sched_setaffinity(0,cpus);os.nice(10)
    output=args.output.resolve();output.mkdir(parents=True,exist_ok=False)
    acceptance=Acceptance(output,args.places,args.cycles,args.max_state_bytes)
    acceptance.result.update(cpus=cpus,gpu_used=False)
    try:acceptance.run()
    except BaseException as error:
        acceptance.result.update(failure={'type':type(error).__name__,'message':str(error)},samples=acceptance.samples)
        raise
    finally:
        acceptance.stop()
        files=('agent_slam/backup.py','agent_slam/growth_acceptance.py','agent_runtime/storage_paths.py',
               'agent_lifecycle/bridge.py','agent_publication/coordinator.py','workbench/core.py','workbench/bindings.py')
        source=Path(__file__).resolve().parents[1]
        acceptance.result['source_sha256']={name:hashlib.sha256((source/name).read_bytes()).hexdigest() for name in files}
        (output/'summary.json').write_text(json.dumps(acceptance.result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({key:acceptance.result[key] for key in ('passed','reports_exact','map_publications','navigation_actions')}))


if __name__=='__main__':main()
