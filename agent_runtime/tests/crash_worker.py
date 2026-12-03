"""Real abrupt-process test worker; no exception unwinding on the failure path."""
import json,os,sys,uuid
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from agent_runtime import Runtime,SimulatedInspector
from memory_v2.geometry import fixture_provider

root=Path(sys.argv[1]);scenario=sys.argv[2]
sim=SimulatedInspector(root/'external.sqlite') if scenario=='action' else None
r=Runtime(root,provider=fixture_provider() if sim else None,mode='SIMULATION' if sim else 'OFFLINE',inspector=sim)
c=r.begin_turn('operator')
def invoke(name,args):return r.invoke({'name':name,'arguments':args},c,request_id=str(uuid.uuid4()))
if scenario in ('report','report_child','action'):
    task=invoke('start_task',{'template_id':'register_place','target_query':'柜'})['data']['task_id']
    e=r.run_until_wait(task)['entity_uuid']
    if scenario=='action':
        r._memory_call('save_place',{'entity_uuid':e,'expected_entity_revision':r.memory.entity(e)['entity_revision'],'sample_time_ns':r.provider.context['pose_stamp_ns']},str(uuid.uuid4()))
        action={'name':'start_task','arguments':{'template_id':'inspect_place','target_query':'柜'}}
    else:
        ref=invoke('find_places',{'query':'柜'})['data']['items'][0]['place_ref']
        msg=r.add_user_message(c,'用户原文：今天指示灯未亮。',recordable=True)
        action={'name':'record_user_report','arguments':{'place_ref':ref,'message_ref':msg}}
else:action={'name':'start_task','arguments':{'template_id':'register_place','target_query':'柜'}}
rid=str(uuid.uuid4());(root/'control.json').write_text(json.dumps({'action':action,'request_id':rid},ensure_ascii=False))
stage='after_action_dispatch' if scenario=='action' else 'after_gateway_commit' if scenario=='accept' else 'after_outbox_persisted' if scenario=='prepare' else 'after_report_body_commit' if scenario=='report' else 'after_memory_commit'
r.fault=lambda point:os._exit(73) if point==stage else None
result=r.invoke(action,c,request_id=rid)
r.run_until_wait(result['data']['task_id'])
raise RuntimeError('fault point was not reached')
