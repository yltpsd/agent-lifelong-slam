"""Real Harness three-round acceptance against an unavailable navigation backend."""
import argparse
import json
from pathlib import Path
import time
import uuid

from .dsh_runner import Gateway
from .dsh_profile import save


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection',type=Path,required=True)
    parser.add_argument('--runner-workdir',type=Path,required=True)
    parser.add_argument('--fixture',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    output=args.output.resolve();output.mkdir(parents=True,exist_ok=False)
    gateway=Gateway(args.connection)
    fixture=json.loads(args.fixture.read_text(encoding='utf-8'))
    state=gateway.ui('/api/state')
    if state.get('simulation',{}).get('ready'):raise RuntimeError('use an explicitly unavailable navigation backend')
    sid=state['conversation']['space']
    conversation=gateway.ui('/api/conversation',{'space':sid})['conversation_id']
    tasks_before={item['task_id'] for item in state.get('tasks',[])}
    result={'passed':False,'scope':'REAL_HARNESS_CONTINUOUS_UNAVAILABLE_NAVIGATION','cases':[],
            'fixture_source':'SYNTHETIC_ACCEPTANCE','physical_robot_connected':False}
    cases=[('recall','上次说漏水的地方',False),('readiness','现在能去吗？先告诉我能不能去。',False),
           ('explicit_unavailable','那就去配电柜一次。',True)]
    try:
        for name,text,authorized in cases:
            body={'conversation':conversation,'text':text,'recordable':False,'allow_navigation':authorized,
                  'nonce':str(uuid.uuid4())}
            accepted=gateway.ui('/api/chat',body);turn=accepted['turn_id']
            current=None;deadline=time.monotonic()+180
            while time.monotonic()<deadline:
                state=gateway.ui('/api/state?conversation='+conversation)
                current=next(item for item in state['messages'] if item['id']==turn)
                if current['state'] not in ('RUNNING','QUEUED'):break
                time.sleep(.5)
            entry={'name':name,'turn_id':turn,'input':body,'turn':current}
            result['cases'].append(entry)
            save(output/'summary.json',result)
            if current['state']!='DONE':raise RuntimeError(name+' did not finish; preserve runner state for reconciliation')
            if {item['task_id'] for item in state.get('tasks',[])}!=tasks_before:
                raise AssertionError(name+' created an unexpected business task')
            if name=='recall' and fixture['report'] not in current['response']:
                raise AssertionError('the complete original report was not quoted')
            print(json.dumps({'case':name,'state':current['state'],'calls':current['calls']}),flush=True)
        root=args.runner_workdir.resolve()
        # The controller archives only its own sessions on graceful stop.
        deadline=time.monotonic()+30
        while not (root/'profile-cleanup.json').is_file() and time.monotonic()<deadline:time.sleep(.2)
        runner=json.loads((root/'runner-state.json').read_text(encoding='utf-8'))
        if runner.get('pending'):raise AssertionError('runner still has an unsettled model turn')
        model_session=runner['sessions'][conversation]
        if len(runner['sessions'])!=1:raise AssertionError('three rounds did not reuse one model session')
        transport=[json.loads(line) for line in (root/'mcp-transport.jsonl').read_text(encoding='utf-8').splitlines()]
        expected={entry['turn_id'] for entry in result['cases']}
        by_process={}
        for entry in transport:
            if entry['event']=='host_turn_bound':by_process.setdefault(entry['pid'],set()).add(entry['host_event_id'])
        shared=[pid for pid,events in by_process.items() if expected<=events]
        if not shared:raise AssertionError('one serving MCP process did not handle all host turns')
        steps=[json.loads(line) for line in (root/'model-steps.jsonl').read_text(encoding='utf-8').splitlines()]
        if not steps or any(len(entry['tools'])!=7 or entry['session_id']!=model_session for entry in steps):
            raise AssertionError('native model requests did not retain exactly seven tools')
        cleanup=json.loads((root/'profile-cleanup.json').read_text(encoding='utf-8'))
        if not cleanup.get('removed'):raise AssertionError('owned Harness preset was not removed')
        result.update(passed=True,conversation_id=conversation,model_session_id=model_session,
            shared_mcp_process=shared[0],new_tasks=0,models=[entry['model'] for entry in steps],
            authenticated_host_contexts=[entry for entry in transport if entry['event']=='host_context'],
            profile_cleanup=cleanup)
    except BaseException as error:
        result['failure']={'type':type(error).__name__,'message':str(error)}
        raise
    finally:save(output/'summary.json',result)
    print(json.dumps({'passed':True,'rounds':3,'new_tasks':0,'one_mcp_process':True}))


if __name__=='__main__':main()
