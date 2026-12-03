"""Trusted Harness host: durable turn dispatch and seven-tool capability rotation."""
import argparse
from contextlib import contextmanager
import http.cookiejar
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.request
import uuid

from .dsh_profile import ProfileLease, linux_path, save
from .dsh_rpc import HarnessControl, ControlError, local_url, opener


DEFAULT_MODEL={'provider':'deepseek-official','model':'deepseek-flash','reasoningEffort':'high'}


@contextmanager
def owner(path):
    with Path(path).open('a+b') as stream:
        stream.seek(0);stream.write(b'0');stream.flush();stream.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


class Gateway:
    def __init__(self,path):
        self.path=Path(path)
        self.config=json.loads(self.path.read_text(encoding='utf-8'))
        self.url=local_url(self.config['url'])
        self.http=opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def post(self,path,body):
        request=urllib.request.Request(self.url+path,data=json.dumps(body,ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type':'application/json','Authorization':'Bearer '+self.config['runner_token']})
        with self.http.open(request,timeout=30) as response:value=json.load(response)
        if not value.get('ok'):raise ControlError('workbench host refused the operation')
        return value['data']

    def mode(self):
        value=self.ui('/api/state')
        simulation=value.get('simulation')
        return simulation.get('evidence_class','GAZEBO_SIM') if simulation else 'OFFLINE'

    def ui(self,path,body=None):
        if not hasattr(self,'csrf'):
            self.http.open(self.url+'/').close()
            with self.http.open(self.url+'/api/session',timeout=30) as response:self.csrf=json.load(response)['csrf']
        headers={'Content-Type':'application/json','Origin':self.url,'X-WB-CSRF':self.csrf}
        request=urllib.request.Request(self.url+path,data=None if body is None else json.dumps(body,ensure_ascii=False).encode('utf-8'),headers=headers)
        with self.http.open(request,timeout=30) as response:value=json.load(response)
        if body is not None:
            if not value.get('ok'):raise ControlError('workbench UI request refused')
            return value['data']
        return value


@contextmanager
def heartbeat(runner):
    stop=threading.Event()
    def pulse():
        while not stop.wait(2):
            pending=runner.state.get('pending')
            if pending:
                try:runner.gateway.post('/runner/status',{'job_id':pending['job']['job_id']})
                except (OSError,ControlError):pass
    thread=threading.Thread(target=pulse,daemon=True,name='agent-slam-host-heartbeat');thread.start()
    try:yield
    finally:stop.set();thread.join(timeout=3)


def last_seq(transcript):
    return max([0,*[item.get('seq',0) for item in transcript.get('messages',[])],
                *[item.get('seq',0) for item in transcript.get('toolCalls',[])]])


def recovered_reply(transcript,pending):
    messages=[item for item in transcript.get('messages',[]) if item.get('seq',0)>pending['before_seq']]
    users=[item for item in messages if item.get('role')=='user']
    endings=[item for item in messages if item.get('role')=='turn-end']
    if len(endings)!=1:return None
    ending=endings[0];reason=ending.get('reason')
    if reason not in ('completed','cancelled','canceled','failed','error','interrupted'):return None
    if not users and reason in ('failed','error','cancelled','canceled','interrupted'):
        return {'status':'completed','timedOut':False,'turn':ending['turn'],'answer':'',
                'error':'Harness turn ended before committed model input: '+reason,
                'recovered_from_transcript':True}
    if len(users)!=1 or users[0].get('text')!=pending['prompt']:return None
    assistants=[item for item in messages if item.get('role')=='assistant' and item.get('turn')==ending['turn']]
    return {'status':'completed','timedOut':False,'turn':ending['turn'],
        'answer':'\n\n'.join(item.get('text','') for item in assistants if item.get('text')),
        'error':None if reason=='completed' else 'Harness model turn ended: '+reason,
        'recovered_from_transcript':True}


class Runner:
    def __init__(self,gateway,harness,work,model_selection=None):
        self.gateway=gateway;self.harness=harness
        self.work=Path(work).resolve();self.work.mkdir(parents=True,exist_ok=True)
        self.work.chmod(0o700)
        self.state_path=self.work/'runner-state.json';self.ticket=self.work/'host-ticket.json'
        self.state=json.loads(self.state_path.read_text(encoding='utf-8')) if self.state_path.exists() else {
            'schema':'agent-slam-harness-host-v1','bridge_id':uuid.uuid4().hex,'sessions':{},'pending':None,'claim_id':None}
        if self.state.get('schema')!='agent-slam-harness-host-v1':raise ValueError('unsupported runner state')
        self.model_selection=dict(DEFAULT_MODEL if model_selection is None else model_selection)
        saved=self.state.get('model_selection')
        if saved is None and (self.state.get('sessions') or self.state.get('pending')):
            raise ControlError('legacy runner has unpinned model sessions; preserve it and use a new workdir')
        if saved is not None and saved!=self.model_selection:
            raise ControlError('model route changed; preserve this runner and use a new workdir')
        self.state['model_selection']=self.model_selection
        self.mode='OFFLINE';self.persist();self.publish(None)
        self.active_capability=False

    @property
    def preset(self):return 'agent-slam-'+self.state['bridge_id'][:16]

    def persist(self):save(self.state_path,self.state)

    def publish(self,job):
        save(self.ticket,{'url':self.gateway.url,'ticket':None if job is None else job['ticket'],
                          'host_event_id':None if job is None else job['turn_id'],'execution_mode':self.mode})
        self.ticket.chmod(0o600)
        self.active_capability=job is not None

    def activate(self,pending):
        if self.active_capability:return
        current=self.gateway.post('/runner/claim',{'claim_id':self.state['claim_id']})
        expected=pending['job']
        if (not current or current['job_id']!=expected['job_id'] or current.get('job_state')!='RUNNING'
                or current['attempt']!=expected['attempt'] or not current.get('ticket')):
            raise ControlError('the claimed host turn is no longer live')
        self.publish(current)

    def output(self,pending):
        job=pending['job'];path=self.work/'runs'/job['turn_id']/str(job['attempt'])
        path.mkdir(parents=True,exist_ok=True)
        return path

    def prepare(self,job):
        public={key:value for key,value in job.items() if key!='ticket'}
        pending={'job':public,'host_boot':self.gateway.config['boot'],'stage':'CLAIMED','session_id':None}
        self.state['pending']=pending;self.persist()
        save(self.output(pending)/'input.json',public)
        self.publish(job)
        return pending

    def ensure_session(self,pending):
        conversation=pending['job']['conversation_id']
        existing=self.state['sessions'].get(conversation)
        if existing:
            if existing in self.state.get('archived_sessions',[]):
                self.harness.call('dsh_session_unarchive',{'sessionId':existing})
                self.state['archived_sessions'].remove(existing);self.persist()
            pending['session_id']=existing;pending['stage']='SESSION_READY';self.persist();return
        if pending['stage']=='SESSION_CREATE_INTENT':
            inventory=self.harness.call('dsh_session_list',{'limit':200,'includeArchived':True})
            matches=[item for item in inventory.get('items',[]) if item.get('title')==pending['session_title']
                     and item.get('cwd')==str(self.work)]
            if len(matches)!=1:
                self.waiting('session creation result is not confirmed');return
            identifier=matches[0].get('sessionId',matches[0].get('id'))
            if self.harness.call('dsh_session_read',{'sessionId':identifier,'limit':1}).get('agentPreset')!=self.preset:
                self.waiting('recovered session preset does not match this runner');return
        else:
            pending['stage']='SESSION_CREATE_INTENT'
            pending['session_title']='Agent SLAM '+self.state['bridge_id'][:8]+' '+uuid.uuid4().hex[:12]
            self.persist()
            created=self.harness.call('dsh_session_create',{'cwd':str(self.work),'title':pending['session_title'],
                                                         'agentPreset':self.preset,**self.model_selection})
            identifier=created['sessionId']
        if not identifier:raise ControlError('Harness did not identify the created session')
        self.state['sessions'][conversation]=identifier
        pending['session_id']=identifier;pending['stage']='SESSION_READY';self.persist()

    def wait_model_tools(self,identifier,timeout=90):
        if not isinstance(identifier,str) or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._' for c in identifier):
            raise ControlError('invalid model session identifier')
        path=self.work/'session-readiness'/(identifier+'.json')
        deadline=time.monotonic()+timeout
        expected=sorted('mcp__lifelong_memory__'+name for name in (
            'get_system_context','find_places','read_place','start_task','get_task','respond_to_task','record_user_report'))
        while time.monotonic()<deadline:
            if path.is_file():
                value=json.loads(path.read_text(encoding='utf-8'))
                if value.get('ready') and sorted(value.get('tools',[]))==expected:return
                raise ControlError('the owned model session did not acquire its exact seven-tool set')
            time.sleep(.1)
        raise ControlError('model tool discovery is not confirmed; no prompt was sent')

    def waiting(self,reason):
        self.state['phase']='WAITING_MODEL_REVIEW';self.state['review_reason']=reason
        self.persist();self.publish(None)

    def settle(self,pending,reply):
        if reply.get('timedOut') or reply.get('status')!='completed':return False
        if not isinstance(reply.get('answer'),str):raise ControlError('model completion has no answer')
        pending['reply']=reply;pending['stage']='MODEL_COMPLETED';self.persist()
        save(self.output(pending)/'model-result.json',reply)
        return self.commit(pending)

    def commit(self,pending):
        reply=pending['reply'];job=pending['job']
        status=self.gateway.post('/runner/status',{'job_id':job['job_id']})['state']
        if status not in ('RUNNING','CANCEL_REQUESTED','DONE','FAILED'):
            self.waiting('workbench turn changed before model result reconciliation');return False
        self.gateway.post('/runner/complete',{'job_id':job['job_id'],'answer':reply['answer'],
            'error':reply.get('error')})
        pending['stage']='HOST_COMPLETED';save(self.output(pending)/'completion.json',{
            'job_id':job['job_id'],'session_id':pending['session_id'],'state':'HOST_COMPLETED'})
        if pending.get('session_id'):
            try:
                transcript=self.harness.call('dsh_session_read',{'sessionId':pending['session_id'],'limit':200})
                save(self.output(pending)/'session-transcript.json',transcript)
            except (ControlError,OSError,ValueError):pass
        self.state.update(pending=None,claim_id=None,phase='READY')
        self.state.pop('review_reason',None);self.persist();self.publish(None)
        return True

    def reconcile(self):
        pending=self.state['pending']
        if pending['host_boot']!=self.gateway.config['boot']:
            self.waiting('workbench restarted; preserve the old model and business results for review');return False
        if pending['stage']=='MODEL_COMPLETED':return self.commit(pending)
        if pending['stage']=='SESSION_CREATE_INTENT':
            self.ensure_session(pending)
            # Finding a session proves creation, but does not prove a prompt was sent.
            if pending['stage']!='SESSION_READY':return False
            return self.dispatch(pending)
        if pending['stage'] in ('CLAIMED','SESSION_READY'):
            self.ensure_session(pending)
            if pending['stage']!='SESSION_READY':return False
            return self.dispatch(pending)
        if not pending.get('session_id'):
            self.waiting('model dispatch has no confirmed session identity');return False
        transcript=self.harness.call('dsh_session_read',{'sessionId':pending['session_id'],'limit':200})
        save(self.output(pending)/'reconciliation-transcript.json',transcript)
        reply=recovered_reply(transcript,pending)
        if reply:return self.settle(pending,reply)
        self.waiting('model end boundary is not confirmed; prompt will not be resent');return False

    def dispatch(self,pending,timeout_ms=60000):
        self.activate(pending)
        identifier=pending['session_id'];job=pending['job']
        self.wait_model_tools(identifier)
        transcript=self.harness.call('dsh_session_read',{'sessionId':identifier,'limit':200})
        pending['before_seq']=last_seq(transcript)
        controls={'event_id':job['turn_id'],'recordable':job['recordable'],
                  'navigation_authorized':job.get('navigation_authorized',False),'origin':job['origin']}
        pending['prompt']='本轮用户原文：\n'+job['text']+'\n\n宿主本轮控制信息：\n'+json.dumps(controls,ensure_ascii=False)
        pending['stage']='MODEL_DISPATCH_INTENT';self.persist()
        save(self.output(pending)/'model-input.json',{'session_id':identifier,'message':pending['prompt']})
        reply=self.harness.call('dsh_session_prompt',{'sessionId':identifier,'message':pending['prompt'],
                                                    'timeoutMs':timeout_ms})
        if self.settle(pending,reply):return True
        self.waiting('Harness wait budget elapsed; model may still be running')
        return False

    def tick(self,timeout_ms=60000):
        if self.state['pending']:return self.reconcile()
        if not self.state['claim_id']:
            self.state['claim_id']=str(uuid.uuid4());self.persist()
        job=self.gateway.post('/runner/claim',{'claim_id':self.state['claim_id']})
        if not job:return None
        if job.get('job_state','RUNNING')!='RUNNING' or not job.get('ticket'):
            self.waiting('previous claim belongs to a finished or interrupted host turn');return False
        pending=self.prepare(job)
        self.ensure_session(pending)
        if pending['stage']!='SESSION_READY':return False
        return self.dispatch(pending,timeout_ms)

    def cancel_pending(self):
        pending=self.state['pending']
        if not pending:raise ControlError('no pending host turn to cancel')
        self.publish(None)
        if pending['stage'] in ('CLAIMED','SESSION_CREATE_INTENT','SESSION_READY'):
            if pending.get('session_id'):self.harness.call('dsh_session_cancel',{'sessionId':pending['session_id']})
            return self.settle(pending,{'status':'completed','timedOut':False,'answer':'',
                'error':'Host stopped before model prompt dispatch','host_cancelled_before_dispatch':True})
        if not pending.get('session_id'):raise ControlError('no confirmed owned model session to cancel')
        self.harness.call('dsh_session_cancel',{'sessionId':pending['session_id']})
        return self.reconcile()

    def archive_owned_sessions(self):
        archived=set(self.state.get('archived_sessions',[]))
        for identifier in self.state['sessions'].values():
            if identifier not in archived:
                self.harness.call('dsh_session_archive',{'sessionId':identifier,'stopActivity':True})
                archived.add(identifier)
                self.state['archived_sessions']=sorted(archived);self.persist()


def proxy_command(runner,args):
    if args.wsl_python:
        command=str(Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/wsl.exe')
        prefix=['-d',args.wsl_distro,'--']
        if args.proxy_pythonpath:prefix+=['env','PYTHONPATH='+args.proxy_pythonpath]
        return command,[*prefix,args.wsl_python,'-m','agent_slam.host_mcp',
                       '--ticket-file',linux_path(runner.ticket),'--audit-file',linux_path(runner.work/'mcp-transport.jsonl')]
    return sys.executable,['-m','agent_slam.host_mcp','--ticket-file',str(runner.ticket),
                          '--audit-file',str(runner.work/'mcp-transport.jsonl')]


def main():
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection',type=Path,required=True)
    parser.add_argument('--workdir',type=Path,required=True)
    parser.add_argument('--profile',type=Path,default=Path.home()/'.dsh/profiles/desktop/cordis.patch.yml')
    parser.add_argument('--harness-url',default='http://127.0.0.1:8391/mcp')
    parser.add_argument('--provider',default=DEFAULT_MODEL['provider'])
    parser.add_argument('--model',default=DEFAULT_MODEL['model'])
    parser.add_argument('--reasoning-effort',default=DEFAULT_MODEL['reasoningEffort'])
    parser.add_argument('--wsl-distro',default='Ubuntu-22.04')
    parser.add_argument('--wsl-python')
    parser.add_argument('--proxy-pythonpath',help='optional Linux module directory for source-tree proxy development')
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--max-jobs',type=int,default=0)
    parser.add_argument('--timeout-ms',type=int,default=60000)
    parser.add_argument('--cancel-pending',action='store_true')
    args=parser.parse_args()
    if not 1000<=args.timeout_ms<=300000:parser.error('--timeout-ms must be between 1000 and 300000')
    if args.max_jobs<0:parser.error('--max-jobs must be nonnegative')
    args.workdir.mkdir(parents=True,exist_ok=True)
    with owner(args.workdir/'runner.lock'):
        gateway=Gateway(args.connection);harness=HarnessControl(args.harness_url)
        capabilities=gateway.post('/runner/capabilities',{})
        if not capabilities.get('durable_claims') or not capabilities.get('idempotent_completion'):
            raise ControlError('upgrade the workbench before using this host runner')
        harness.initialize()
        available={item['name'] for item in harness.rpc('tools/list',{})['tools']}
        required={'dsh_model_catalog','dsh_session_create','dsh_session_prompt','dsh_session_read',
                  'dsh_session_list','dsh_session_archive','dsh_session_unarchive','dsh_session_cancel'}
        if not required<=available:raise ControlError('Harness control service lacks required session lifecycle tools')
        catalog=harness.call('dsh_model_catalog',{})
        selection={'provider':args.provider,'model':args.model,'reasoningEffort':args.reasoning_effort}
        provider=next((item for item in catalog.get('providers',[]) if item['id']==args.provider),None)
        model=next((item for item in (provider or {}).get('models',[]) if item['id']==args.model),None)
        if model is None:raise ControlError('selected model is unavailable; configure the API provider, no default fallback is allowed')
        efforts=model.get('reasoning',{}).get('efforts',[])
        if efforts and args.reasoning_effort not in {item['id'] for item in efforts}:
            raise ControlError('selected reasoning effort is unavailable for this model')
        runner=Runner(gateway,harness,args.workdir,selection);runner.mode=gateway.mode();runner.publish(None)
        save(runner.work/'model-default.json',{'default':catalog.get('default')})
        save(runner.work/'model-selection.json',{'selected':selection,'fallback_allowed':False})
        command,transport_args=proxy_command(runner,args)
        lease=ProfileLease(args.profile,runner.work,runner.preset,command,transport_args,selection)
        lease.apply()
        try:
            lease.wait_ready()
            completed=0;last_report=None
            with heartbeat(runner):
                while True:
                    try:
                        value=runner.cancel_pending() if args.cancel_pending else runner.tick(args.timeout_ms)
                        report={'phase':runner.state.get('phase','READY'),'completed':value,'workdir':str(runner.work)}
                        if value is True:completed+=1
                        if report!=last_report or value is True:
                            print(json.dumps(report,ensure_ascii=False),flush=True);last_report=report
                        if args.once or args.cancel_pending or args.max_jobs and completed>=args.max_jobs:break
                    except (ControlError,OSError,ValueError,KeyError) as error:
                        runner.waiting(type(error).__name__+': '+str(error)[:300])
                        print(json.dumps({'phase':'WAITING_MODEL_REVIEW','error':type(error).__name__}),flush=True)
                        break
                    time.sleep(1)
        except KeyboardInterrupt:pass
        finally:
            runner.publish(None)
            if not runner.state.get('pending'):
                try:runner.archive_owned_sessions()
                finally:save(runner.work/'profile-cleanup.json',lease.close())
            else:
                save(runner.work/'profile-cleanup.json',{'removed':False,'reason':'pending model result retained for reconciliation'})


if __name__=='__main__':main()
