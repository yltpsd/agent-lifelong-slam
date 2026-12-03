"""Trusted acceptance setup; never exposed to Codex as a tool."""
import argparse,json,os,sqlite3,sys,uuid
from pathlib import Path
from agent_runtime import Runtime,SimulatedInspector
from agent_publication.coordinator import Coordinator,provider_for,save,load,clone_closed

HERE=Path(__file__).resolve().parent;OFFLINE=HERE.parent
OLD=OFFLINE/'agent_lifecycle/reports/native_01'
SUBJECT='publication-test-operator'

def real_spec(index):return {'kind':'recorded','manifest':str((OLD/'maps'/f'{index}.json').resolve())}

def real(root):
    c=Coordinator(root);c.initialize(OLD/'state_map',real_spec(2));c.close()

def synthetic(root,complete=False):
    root=Path(root);c=Coordinator(root);seed=root/'seed';p=provider_for({'kind':'TEST_FIXTURE','version':1})
    sim=SimulatedInspector(root/'external.sqlite');r=Runtime(seed,provider=p,mode='SIMULATION',inspector=sim)
    def invoke(name,args):return r.invoke({'name':name,'arguments':args},r.begin_turn(SUBJECT),request_id=str(uuid.uuid4()))
    try:
        reg=invoke('start_task',{'template_id':'register_place','target_query':'模拟在途检查点'})
        e=r.run_until_wait(reg['data']['task_id'])['entity_uuid']
        r._memory_call('save_place',{'entity_uuid':e,'expected_entity_revision':1,'sample_time_ns':p.context['pose_stamp_ns']},str(uuid.uuid4()))
        task=invoke('start_task',{'template_id':'inspect_place','target_query':'模拟在途检查点'})['data']['task_id']
        t=r.run_until_wait(task);assert t['state']=='RUNNING'
        raw=r.task(task);aid=raw['action_id'];assert sim.query(aid)['state']=='RUNNING'
        if complete:sim.complete_for_test(aid,'Synthetic old-version inspection receipt; no physical observation.')
        save(root/'fixture.json',{'task_id':task,'entity_uuid':e,'old_action_id':aid,'old_epoch':raw['map_epoch'],'old_target':raw['target_pose']})
    finally:r.close();sim.close()
    c.initialize(seed,{'kind':'TEST_FIXTURE','version':1});c.close()

def main():
    p=argparse.ArgumentParser();p.add_argument('command',choices=['real','synthetic','crash','recover','publish']);p.add_argument('root');p.add_argument('--point');p.add_argument('--map',type=int,default=4)
    a=p.parse_args();root=Path(a.root).resolve()
    if a.command=='real':real(root)
    elif a.command=='synthetic':synthetic(root)
    else:
        c=Coordinator(root)
        try:
            if a.command=='recover':out=c.recover()
            else:
                def fault(point):
                    if point==a.point:os._exit(73)
                out=c.publish(real_spec(a.map),fault=fault if a.command=='crash' else lambda p:None)
            print(json.dumps(out))
        finally:c.close()

if __name__=='__main__':main()
