import copy
import json
from pathlib import Path
import tempfile
import unittest
import uuid

import yaml

from agent_slam.dsh_profile import ProfileLease,configuration_rows
from agent_slam.dsh_runner import Runner
from agent_slam.dsh_rpc import ControlError
from workbench.core import Workbench


class LocalGateway:
    url='http://127.0.0.1:12345'

    def __init__(self,app):
        self.app=app;self.config={'boot':app.boot};self.claims=0;self.lose_completion=False

    def post(self,path,body):
        if path=='/runner/claim':
            self.claims+=1;return self.app.claim_job(claim_id=body['claim_id'])
        if path=='/runner/status':return {'state':self.app.db.execute('SELECT state FROM jobs WHERE id=?',(body['job_id'],)).fetchone()[0]}
        if path=='/runner/complete':
            result=self.app.complete_job(body['job_id'],body['answer'],body.get('error'))
            if self.lose_completion:
                self.lose_completion=False;raise OSError('synthetic lost host completion response')
            return result
        raise AssertionError(path)


class ModelControl:
    def __init__(self):
        self.sessions={};self.prompts=0;self.creates=0
        self.create_arguments=[]
        self.lose_prompt=False;self.lose_create=False;self.hide_end=False;self.reject_before_enqueue=False
        self.preflight_error=False

    def call(self,name,args):
        if name=='dsh_session_create':
            self.create_arguments.append(copy.deepcopy(args))
            self.creates+=1;identifier='session-'+uuid.uuid4().hex
            self.sessions[identifier]={'sessionId':identifier,'cwd':args['cwd'],'title':args['title'],
                'agentPreset':args['agentPreset'],'messages':[],'toolCalls':[]}
            readiness=Path(args['cwd'])/'session-readiness';readiness.mkdir(exist_ok=True)
            tools=['mcp__lifelong_memory__'+item for item in (
                'get_system_context','find_places','read_place','start_task','get_task','respond_to_task','record_user_report')]
            (readiness/(identifier+'.json')).write_text(json.dumps({'ready':True,'tools':tools}))
            if self.lose_create:self.lose_create=False;raise OSError('synthetic lost create response')
            return {'sessionId':identifier}
        if name=='dsh_session_list':return {'items':copy.deepcopy(list(self.sessions.values()))}
        session=self.sessions[args['sessionId']]
        if name=='dsh_session_read':
            value=copy.deepcopy(session)
            if self.hide_end:value['messages']=[m for m in value['messages'] if m['role']!='turn-end']
            return value
        if name=='dsh_session_prompt':
            self.prompts+=1
            if self.reject_before_enqueue:raise OSError('synthetic dispatch uncertainty')
            if self.preflight_error:
                session['messages'].append({'role':'turn-end','seq':1,'turn':1,'reason':'error'})
                raise ControlError('model preflight failed before input commit')
            sequence=max([0,*[m['seq'] for m in session['messages']]])
            turn=sum(m['role']=='user' for m in session['messages'])+1
            session['messages'].extend([{'role':'user','seq':sequence+1,'text':args['message']},
                {'role':'assistant','seq':sequence+2,'turn':turn,'text':'基于工具回执的模型答复'},
                {'role':'turn-end','seq':sequence+3,'turn':turn,'reason':'completed'}])
            if self.lose_prompt:self.lose_prompt=False;raise OSError('synthetic lost model response')
            return {'status':'completed','timedOut':False,'answer':'基于工具回执的模型答复','error':None}
        raise AssertionError(name)


class DurableHarnessRunner(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);self.app=Workbench(self.root/'workbench',True)
        self.addCleanup(self.app.close)
        self.cid=self.app.state()['conversation']['id']
        self.gateway=LocalGateway(self.app);self.model=ModelControl()
        self.runner=Runner(self.gateway,self.model,self.root/'runner')

    def queue(self,text):return self.app.enqueue(self.cid,text,False,str(uuid.uuid4()))['turn_id']

    def restart(self):self.runner=Runner(self.gateway,self.model,self.root/'runner')

    def test_two_rounds_reuse_one_model_session_and_preserve_raw_input(self):
        first=self.queue('上次说漏水的地方');self.assertTrue(self.runner.tick())
        second=self.queue('现在能去吗');self.assertTrue(self.runner.tick())
        self.assertEqual((self.model.creates,self.model.prompts),(1,2))
        self.assertEqual(self.app._turn(first)['state'],'DONE');self.assertEqual(self.app._turn(second)['state'],'DONE')
        messages=next(iter(self.model.sessions.values()))['messages']
        self.assertIn('本轮用户原文：\n现在能去吗',messages[3]['text'])
        self.assertIsNone(json.loads(self.runner.ticket.read_text())['ticket'])

    def test_model_is_explicit_official_api_and_persisted_across_restart(self):
        self.queue('只查询记忆');self.assertTrue(self.runner.tick())
        selection={'provider':'deepseek-official','model':'deepseek-flash','reasoningEffort':'high'}
        self.assertEqual({k:self.model.create_arguments[0][k] for k in selection},selection)
        self.restart();self.assertEqual(self.runner.state['model_selection'],selection)
        self.assertEqual(self.model.creates,1)

    def test_changed_route_cannot_adopt_old_model_session(self):
        with self.assertRaisesRegex(ControlError,'route changed'):
            Runner(self.gateway,self.model,self.root/'runner',{'provider':'other','model':'other'})
        self.assertEqual((self.model.creates,self.model.prompts),(0,0))

    def test_legacy_unpinned_sessions_are_preserved_and_rejected(self):
        state=self.runner.state;state.pop('model_selection');state['sessions']={'old':'session-old'}
        self.runner.persist()
        with self.assertRaisesRegex(ControlError,'legacy runner'):self.restart()
        saved=json.loads(self.runner.state_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['sessions'],{'old':'session-old'})

    def test_lost_model_response_is_read_back_after_restart_without_resending(self):
        turn=self.queue('读回原文');self.model.lose_prompt=True;self.model.hide_end=True
        with self.assertRaises(OSError):self.runner.tick()
        self.restart();self.assertFalse(self.runner.tick())
        self.assertEqual(self.runner.state['phase'],'WAITING_MODEL_REVIEW')
        self.assertEqual((self.model.prompts,self.gateway.claims),(1,1))
        self.model.hide_end=False;self.assertTrue(self.runner.tick())
        self.assertEqual(self.model.prompts,1);self.assertEqual(self.app._turn(turn)['state'],'DONE')

    def test_uncertain_dispatch_with_no_message_does_not_retry_prompt(self):
        self.queue('不要重复执行');self.model.reject_before_enqueue=True
        with self.assertRaises(OSError):self.runner.tick()
        self.restart();self.assertFalse(self.runner.tick());self.assertFalse(self.runner.tick())
        self.assertEqual(self.model.prompts,1);self.assertEqual(self.gateway.claims,1)

    def test_lost_completion_response_retries_same_result_without_second_model_turn(self):
        turn=self.queue('查询记忆');self.gateway.lose_completion=True
        with self.assertRaises(OSError):self.runner.tick()
        self.assertEqual(self.app._turn(turn)['state'],'DONE')
        self.restart();self.assertTrue(self.runner.tick())
        self.assertEqual(self.model.prompts,1)
        self.assertEqual(self.app.db.execute('SELECT COUNT(*) FROM runner_completions').fetchone()[0],1)

    def test_lost_create_response_adopts_the_owned_session(self):
        self.queue('查询地点');self.model.lose_create=True
        with self.assertRaises(OSError):self.runner.tick()
        self.restart();self.assertTrue(self.runner.tick())
        self.assertEqual((self.model.creates,self.model.prompts),(1,1))

    def test_preflight_error_boundary_settles_failure_without_resending(self):
        turn=self.queue('查询地点');self.model.preflight_error=True
        with self.assertRaises(ControlError):self.runner.tick()
        self.restart();self.assertTrue(self.runner.tick())
        self.assertEqual(self.model.prompts,1)
        self.assertEqual(self.app._turn(turn)['state'],'FAILED')

    def test_explicit_host_cancel_before_dispatch_never_sends_prompt(self):
        self.queue('只做准备');self.runner.state['claim_id']=str(uuid.uuid4());self.runner.persist()
        job=self.gateway.post('/runner/claim',{'claim_id':self.runner.state['claim_id']})
        self.runner.prepare(job)
        self.assertTrue(self.runner.cancel_pending())
        self.assertEqual(self.model.prompts,0)


class ScopedProfileLease(unittest.TestCase):
    def reformat(self,lease):
        begin=('# BEGIN '+lease.preset+'\n').encode();end=('# END '+lease.preset+'\n').encode()
        payload=lease.block[lease.block.index(begin)+len(begin):lease.block.index(end)]
        formatted=('\n'+begin.decode()+yaml.safe_dump(configuration_rows(payload),default_flow_style=True,width=50,allow_unicode=True)+end.decode()).encode('utf-8')
        lease.profile.write_bytes(lease.profile.read_bytes().replace(lease.block,formatted))

    def test_harness_formatting_change_preserves_other_settings_on_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);profile=root/'profile.yml';original=b'# original settings\n- id: existing\n'
            profile.write_bytes(original)
            lease=ProfileLease(profile,root/'runner','agent-slam-unit','python',[]);lease.apply()
            self.reformat(lease)
            with profile.open('ab') as stream:stream.write(b'# changed default model\n')
            result=lease.close()
            self.assertTrue(result['formatting_normalized'])
            self.assertNotIn(b'agent-slam-unit',profile.read_bytes())
            self.assertTrue(profile.read_bytes().startswith(original))
            self.assertTrue(profile.read_bytes().endswith(b'# changed default model\n'))

    def test_resume_accepts_own_reformatted_block_but_rejects_semantic_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);profile=root/'profile.yml';profile.write_text('- id: existing\n')
            lease=ProfileLease(profile,root/'runner','agent-slam-unit','python',[]);lease.apply();self.reformat(lease)
            resumed=ProfileLease(profile,root/'runner','agent-slam-unit','python',[]);resumed.apply()
            profile.write_bytes(profile.read_bytes().replace(b'complete: false',b'complete: true'))
            with self.assertRaises(RuntimeError):resumed.close()

    def test_cleanup_preserves_another_user_edit(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);profile=root/'profile.yml';original=b'# original settings\n- id: existing\n'
            profile.write_bytes(original)
            lease=ProfileLease(profile,root/'runner','agent-slam-unit','python',['-m','agent_slam.host_mcp'])
            lease.apply()
            with profile.open('ab') as stream:stream.write(b'\n# another edit\n')
            result=lease.close()
            self.assertTrue(result['other_edits_preserved'])
            self.assertEqual(profile.read_bytes(),original+b'\n# another edit\n')

    def test_changed_owned_block_is_left_for_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);profile=root/'profile.yml';profile.write_text('- id: existing\n')
            lease=ProfileLease(profile,root/'runner','agent-slam-unit','python',[]);lease.apply()
            changed=profile.read_bytes().replace(b'"complete": false',b'"complete": true')
            profile.write_bytes(changed)
            with self.assertRaises(RuntimeError):lease.close()
            self.assertEqual(profile.read_bytes(),changed)
