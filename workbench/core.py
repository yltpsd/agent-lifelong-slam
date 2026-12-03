import contextlib,copy,getpass,json,secrets,sqlite3,time,uuid
from pathlib import Path
from agent_runtime import Runtime
from agent_runtime.common import require,encode,digest,RuntimeErrorA1
from agent_runtime.storage_paths import StoragePaths
from agent_runtime.runtime import WRITES
from agent_mcp.server import Server as BaseAdapter,DESCRIPTIONS
from agent_review.reconcile import ReviewCoordinator

def uid():return str(uuid.uuid4())
def now():return time.time()

def navigation_operation(name, arguments, runtime):
    if name=='start_task':return arguments.get('template_id')=='inspect_place'
    if name=='respond_to_task' and arguments.get('action') in ('resume','select'):
        return runtime.task(arguments['task_id'])['template']=='inspect_place'
    return False

class WorkbenchCoordinator(ReviewCoordinator):
    def runtime(self,p,folder,receipts=True):
        if p['map']['kind']=='WORKBENCH_OFFLINE':return Runtime(folder,mode='OFFLINE'),None
        return super().runtime(p,folder,receipts)

class TurnAdapter(BaseAdapter):
    """Reuse seven-tool enforcement, adding a real host event and durable turn scope."""
    def __init__(self,app,turn,runtime):
        self.app=app;self.turn=turn;self.runtime=runtime;self.ledger=app.db
        self.intent=turn['id'];self.context=runtime.begin_turn(app.subject,write=True)
        self.host={'report':{'text':turn['text'],'event_id':turn['id'],'origin':app.origin}}
        self.message_ref=runtime.add_user_message(self.context,turn['text'],True) if turn['recordable'] else None
        self.place_refs={x['ref']:x['entity'] for x in app.db.execute('SELECT ref,entity FROM issued_places WHERE conversation=?',(turn['conversation'],))}
        self.known_tasks={x[0] for x in app.db.execute('SELECT task FROM issued_tasks WHERE conversation=?',(turn['conversation'],))}
        self.task_revisions={};self.selection=None;self.initialized=True;self.calls=turn['calls']
        self.grant=json.loads(turn['selection_json']) if turn['selection_json'] else None
        if self.grant:self.known_tasks.add(self.grant['task_id'])
        with app.db:
            app.db.execute('INSERT OR IGNORE INTO intents VALUES(?,?)',(self.intent,digest(self.host)))
            if self.message_ref:app.db.execute('INSERT INTO message_links VALUES(?,?,?)',(self.message_ref,self.intent,app.origin))
    def close(self):self.runtime.contexts.pop(self.context.session_id,None)
    def _observe(self,result):
        self.app.project_agent_result(self.turn, result)
        if isinstance(result.get('data'),dict) and 'capabilities' in result['data']:
            result['data']['host_input']={'message_ref':self.message_ref,'recordable':bool(self.turn['recordable']),
                                        'event_id':self.turn['id'],'origin':self.app.origin}
        super()._observe(result)
        with self.app.db:
            for ref,entity in self.place_refs.items():self.app.db.execute('INSERT OR IGNORE INTO issued_places VALUES(?,?,?)',(self.turn['conversation'],ref,entity))
            for task in self.known_tasks:self.app.db.execute('INSERT OR IGNORE INTO issued_tasks VALUES(?,?)',(self.turn['conversation'],task))
    def _mutation(self,name,args):
        action,rid=super()._mutation(name,args)
        # If enqueue/request-results never committed, the same host intent can
        # bind fresh ephemeral refs after restart. Accepted writes retain old args.
        cached=self.runtime.db.execute('SELECT 1 FROM request_results WHERE subject=? AND scope=? AND request_id=?',
                                      (self.context.subject,self.context.scope,rid)).fetchone()
        if not cached and action!={'name':name,'arguments':args}:
            action={'name':name,'arguments':args}
            with self.ledger:self.ledger.execute('UPDATE mutations SET action=? WHERE intent=? AND request_id=?',(encode(action),self.intent,rid))
        return action,rid
    def tools_call(self,params):
        args=params.get('arguments',{});name=params.get('name')
        if name=='respond_to_task' and isinstance(args,dict):
            task_id=args.get('task_id')
            if task_id in self.known_tasks:
                task=self.runtime._public_task(self.runtime.task(task_id))
                if self.grant and self.grant['task_id']==task_id:
                    self.task_revisions[task_id]=self.grant['revision']
                    if args.get('action')=='select':
                        require(args.get('option_id')==self.grant.get('option_id'),'NOT_AUTHORIZED')
                        _,rid=self._mutation(name,args)
                        cached=self.runtime.db.execute('SELECT 1 FROM request_results WHERE subject=? AND scope=? AND request_id=?',
                              (self.context.subject,self.context.scope,rid)).fetchone()
                        if not cached:self.selection=self.runtime.selection_receipt(self.context,task_id,args['option_id'],self.grant['revision'])
        return super().tools_call(params)

class Workbench:
    supports_simulation = False
    requires_navigation_consent = False

    def project_agent_result(self, turn, result):
        from .bindings import public_review, available_review
        data=result.get('data')
        if not isinstance(data,dict):return
        space=self.conversation(turn['conversation'])['space']
        coordinator=self.coordinator(space)
        review_db=getattr(coordinator,'review_db',None)
        runtime=self.adapter(turn['id']).runtime
        for task in [data,*data.get('tasks',[]),*data.get('active_tasks',[])]:
            if 'task_id' not in task or review_db is None:continue
            row=review_db.execute("""SELECT status,release_status,json_extract(plan,'$.action_id')
                FROM requests WHERE json_extract(plan,'$.task_id')=? AND status='APPLIED'
                ORDER BY rowid DESC LIMIT 1""",(task['task_id'],)).fetchone()
            if row:
                task['reconciliation']={'status':row[0],'release_status':row[1],'result_known':True}
                inspector=getattr(runtime,'inspector',None)
                if inspector and getattr(inspector,'kind',None) in ('GAZEBO_SIM','NAV2_SIM'):
                    effect=inspector.db.execute('SELECT cancel_requested FROM effects WHERE id=?',(row[2],)).fetchone()
                    if effect:task['cancel_requested']=bool(effect[0])
        if data.get('geometry',{}).get('reason') in ('NEEDS_REVIEW','ANCHOR_ORPHAN'):
            binding=available_review(self,space,runtime,data['entity_uuid'])
            if binding:
                data['geometry'].update(operator_confirmation_required=True,binding_review=public_review(binding))

    def check_tool(self, turn, name, arguments, runtime):
        """Enforce host-specific prerequisites inside the tool call budget."""

    def navigation_authorized(self, turn):
        row = self.db.execute('SELECT payload FROM ui_requests WHERE turn_id=?', (turn['id'],)).fetchone()
        return bool(row and json.loads(row[0]).get('allow_navigation') is True)
    def __init__(self,root,test_mode=False):
        self.root=Path(root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        import fcntl
        self.lock=(self.root/'workbench.lock').open('a+b')
        try:fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('This workbench already has an owner')
        self.test_mode=bool(test_mode);self.subject=('test-ui:' if test_mode else 'local-user:')+getpass.getuser()
        self.origin='UI_TEST_INPUT' if test_mode else 'LOCAL_USER_INPUT'
        self.db=sqlite3.connect(self.root/'workbench.sqlite');self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS spaces(id TEXT PRIMARY KEY,label TEXT,synthetic INTEGER,root TEXT);
          CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY,space TEXT,title TEXT,created REAL);
          CREATE TABLE IF NOT EXISTS turns(id TEXT PRIMARY KEY,conversation TEXT,text TEXT,recordable INTEGER,kind TEXT,
            selection_json TEXT,state TEXT,attempt INTEGER,calls INTEGER,response TEXT,error TEXT,created REAL);
          CREATE TABLE IF NOT EXISTS tickets(hash TEXT PRIMARY KEY,turn_id TEXT,attempt INTEGER,boot TEXT);
          CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,turn_id TEXT,attempt INTEGER,state TEXT,answer TEXT,error TEXT);
          CREATE TABLE IF NOT EXISTS runner_claims(id TEXT PRIMARY KEY,job TEXT NOT NULL UNIQUE,fingerprint TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS runner_completions(job TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,response TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS ui_requests(id TEXT PRIMARY KEY,fingerprint TEXT,turn_id TEXT,payload TEXT,response TEXT);
          CREATE TABLE IF NOT EXISTS forms(id TEXT PRIMARY KEY,space TEXT,kind TEXT,target TEXT,version TEXT,data TEXT,used TEXT,result TEXT,
            UNIQUE(space,kind,target,version));
          CREATE TABLE IF NOT EXISTS intents(id TEXT PRIMARY KEY,fingerprint TEXT);
          CREATE TABLE IF NOT EXISTS mutations(intent TEXT,slot TEXT,fingerprint TEXT,action TEXT,request_id TEXT,PRIMARY KEY(intent,slot));
          CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,intent TEXT,tool TEXT,arguments TEXT,result TEXT);
          CREATE TABLE IF NOT EXISTS message_links(message_ref TEXT PRIMARY KEY,turn_id TEXT,origin TEXT);
          CREATE TABLE IF NOT EXISTS issued_places(conversation TEXT,ref TEXT,entity TEXT,PRIMARY KEY(conversation,ref));
          CREATE TABLE IF NOT EXISTS issued_tasks(conversation TEXT,task TEXT,PRIMARY KEY(conversation,task));
          CREATE TABLE IF NOT EXISTS transport_calls(id TEXT PRIMARY KEY,turn_id TEXT,attempt INTEGER,fingerprint TEXT,result TEXT);
          CREATE TABLE IF NOT EXISTS binding_confirmations(id TEXT PRIMARY KEY,fingerprint TEXT,response TEXT,principal TEXT,payload TEXT);
        ''')
        columns={row[1] for row in self.db.execute('PRAGMA table_info(binding_confirmations)')}
        for name in ('principal','payload'):
            if name not in columns:self.db.execute('ALTER TABLE binding_confirmations ADD COLUMN '+name+' TEXT')
        with self.db:
            for key,value in {'schema':'1','subject':self.subject,'test_mode':str(test_mode)}.items():
                old=self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone();require(not old or old[0]==value,'WORKBENCH_IDENTITY_MISMATCH')
                self.db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)',(key,value))
            self.db.execute("UPDATE turns SET state='INTERRUPTED',error='工作台重启；请查看任务状态后重试原请求。' WHERE state IN ('QUEUED','RUNNING')")
            self.db.execute("UPDATE jobs SET state='INTERRUPTED' WHERE state IN ('QUEUED','RUNNING')")
        self.boot=uid();self.coords={};self.runtimes={};self.runtime_generations={};self.adapters={};self.reviewactors={}
        self.runner_token=secrets.token_urlsafe(32);self.runner_seen=0
        if not self.db.execute('SELECT 1 FROM spaces').fetchone():self.create_space('我的离线工作区')
    def close(self):
        with self.db:
            self.db.execute("UPDATE turns SET state='INTERRUPTED',error='工作台已停止；已接纳任务以任务状态为准。' WHERE state IN ('RUNNING','QUEUED')")
            self.db.execute("UPDATE jobs SET state='INTERRUPTED' WHERE state IN ('RUNNING','QUEUED','CANCEL_REQUESTED')")
        for adapter in self.adapters.values():adapter.close()
        for runtime,sim in self.runtimes.values():runtime.close();sim.close() if sim else None
        for c in self.coords.values():c.close()
        self.db.close();self.lock.close()
    def _space(self,sid):
        row=self.db.execute('SELECT * FROM spaces WHERE id=?',(sid,)).fetchone();require(row is not None,'NOT_FOUND')
        value=dict(row);value['root']=str(StoragePaths(self.root).resolve(value['root']));return value
    def coordinator(self,sid):
        if sid not in self.coords:self.coords[sid]=WorkbenchCoordinator(self._space(sid)['root'])
        return self.coords[sid]
    def create_space(self,label,review_fixture=False):
        sid=uid();path=self.root/'spaces'/sid/'publication'
        if review_fixture:
            require(self.test_mode,'NOT_AUTHORIZED')
            from agent_review.fixtures import prepare
            prepare(path)
        else:
            seed=self.root/'spaces'/sid/'seed';r=Runtime(seed);r.close()
            c=WorkbenchCoordinator(path);c.initialize(seed,{'kind':'WORKBENCH_OFFLINE'});c.close()
        with self.db:self.db.execute('INSERT INTO spaces VALUES(?,?,?,?)',(sid,label,int(review_fixture),str(path)))
        conv=uid()
        with self.db:self.db.execute('INSERT INTO conversations VALUES(?,?,?,?)',(conv,sid,'默认会话',now()))
        return {'space_id':sid,'conversation_id':conv}
    def conversation(self,cid):
        row=self.db.execute('SELECT * FROM conversations WHERE id=?',(cid,)).fetchone();require(row is not None,'NOT_FOUND');return dict(row)
    def _drop_runtime(self,sid):
        for tid,adapter in list(self.adapters.items()):
            if self.conversation(adapter.turn['conversation'])['space']==sid:adapter.close();del self.adapters[tid]
        pair=self.runtimes.pop(sid,None)
        self.runtime_generations.pop(sid,None)
        if pair:pair[0].close();pair[1].close() if pair[1] else None
    def runtime(self,sid):
        c=self.coordinator(sid);require(c.status()['business_ready'],'PUBLICATION_IN_PROGRESS')
        pointer=c.pointer()
        if sid in self.runtimes and self.runtime_generations.get(sid)!=pointer['generation']:self._drop_runtime(sid)
        if sid not in self.runtimes:
            self.runtimes[sid]=c.runtime(pointer,c.directory(pointer));self.runtime_generations[sid]=pointer['generation']
        return self.runtimes[sid][0]
    def _turn(self,tid):
        row=self.db.execute('SELECT * FROM turns WHERE id=?',(tid,)).fetchone();require(row is not None,'NOT_FOUND');return dict(row)
    def adapter(self,tid):
        if tid not in self.adapters:
            t=self._turn(tid);sid=self.conversation(t['conversation'])['space'];require(not self._space(sid)['synthetic'],'NOT_AUTHORIZED')
            self.adapters[tid]=TurnAdapter(self,t,self.runtime(sid))
        return self.adapters[tid]
    def _finish_turn(self,tid,response=None,error=None):
        with self.db:self.db.execute('UPDATE turns SET state=?,response=?,error=? WHERE id=?',('FAILED' if error else 'DONE',response,error,tid))
        a=self.adapters.pop(tid,None)
        if a:a.close()
    def _busy(self,cid):return self.db.execute("SELECT 1 FROM turns WHERE conversation=? AND state IN ('QUEUED','RUNNING')",(cid,)).fetchone() is not None
    def _begin(self,cid,text,recordable,kind,selection=None):
        require(isinstance(text,str) and text.strip() and len(text.encode())<=4096,'INVALID_ARGUMENT')
        require(type(recordable)is bool,'INVALID_ARGUMENT');self.conversation(cid);require(not self._busy(cid),'TURN_BUSY')
        tid=uid()
        with self.db:self.db.execute('INSERT INTO turns VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (tid,cid,text,int(recordable),kind,encode(selection) if selection else None,'RUNNING',0,0,None,None,now()))
        return tid
    def tool(self,tid,name,args,call_id=None):
        turn=self._turn(tid);require(turn['state'] in ('QUEUED','RUNNING'),'TURN_CLOSED')
        require(name in DESCRIPTIONS and isinstance(args,dict),'UNSUPPORTED_TOOL')
        call_id=call_id or uid();fingerprint=digest({'name':name,'args':args})
        cached=self.db.execute('SELECT * FROM transport_calls WHERE id=?',(call_id,)).fetchone()
        if cached:
            require(cached['turn_id']==tid and cached['attempt']==turn['attempt'] and cached['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
            return json.loads(cached['result'])
        require(turn['calls']<8,'RESOURCE_EXHAUSTED')
        sid=self.conversation(turn['conversation'])['space'];c=self.coordinator(sid)
        with self.db:self.db.execute('UPDATE turns SET calls=calls+1 WHERE id=?',(tid,))
        try:
            with c.lease():
                runtime=self.runtime(sid);self.check_tool(turn,name,args,runtime)
                adapter=self.adapter(tid);adapter.calls=turn['calls']
                result=adapter.tools_call({'name':name,'arguments':args})
        except RuntimeErrorA1 as e:
            data={'api_version':'0.1.1','status':'REJECTED','data':None,'error':{'code':e.code,'message':str(e)},'allowed_actions':[],'trace_id':uid()}
            result={'content':[{'type':'text','text':encode(data)}],'structuredContent':data,'isError':True}
            with self.db:
                self.db.execute('INSERT INTO audit(intent,tool,arguments,result) VALUES(?,?,?,?)', (tid,name,encode(args),encode(data)))
        with self.db:self.db.execute('INSERT INTO transport_calls VALUES(?,?,?,?,?)',(call_id,tid,turn['attempt'],fingerprint,encode(result)))
        return result
    def _call(self,tid,name,args):
        result=self.tool(tid,name,args)['structuredContent'];require(result['status']!='REJECTED',result['error']['code'] if result.get('error') else 'REJECTED',str(result.get('error')))
        return result
    def _form(self,sid,kind,target,version,data):
        row=self.db.execute('SELECT id FROM forms WHERE space=? AND kind=? AND target=? AND version=?',(sid,kind,target,str(version))).fetchone()
        if row:return row[0]
        fid=uid()
        with self.db:self.db.execute('INSERT INTO forms VALUES(?,?,?,?,?,?,NULL,NULL)',(fid,sid,kind,target,str(version),encode(data)))
        return fid
    def _form_row(self,fid,sid,kind):
        row=self.db.execute('SELECT * FROM forms WHERE id=?',(fid,)).fetchone();require(row and row['space']==sid and row['kind']==kind,'NOT_AUTHORIZED');return dict(row)
    def perform(self,cid,action,fields,nonce):
        require(isinstance(fields,dict) and isinstance(nonce,str),'INVALID_ARGUMENT');conv=self.conversation(cid);sid=conv['space']
        require(not self._space(sid)['synthetic'],'NOT_AUTHORIZED')
        fingerprint=digest({'conversation':cid,'action':action,'fields':fields})
        old=self.db.execute('SELECT * FROM ui_requests WHERE id=?',(nonce,)).fetchone()
        if old:
            require(old['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
            if old['response']:return json.loads(old['response'])
            prior=self._turn(old['turn_id']);require(prior['state'] in ('FAILED','INTERRUPTED'),'REQUEST_PENDING')
        selection=None
        if action=='task_action':
            form=self._form_row(fields['form'],sid,'task');data=json.loads(form['data'])
            require(fields['action'] in data['allowed_actions'],'INVALID_ARGUMENT')
            selection={'task_id':data['task_id'],'revision':int(data['revision'])}
            if fields['action']=='select':
                chosen=next((x for x in data['choices'] if x['option_id']==fields.get('option_id')),None);require(chosen,'INVALID_ARGUMENT')
                selection['option_id']=chosen['option_id'];text='用户选择：'+chosen['name']
            else:text='用户请求'+fields['action']+'任务 '+data['task_id']
            form_fingerprint=digest(fields)
            if form['used']:
                require(form['used']==form_fingerprint,'FORM_ALREADY_USED');return json.loads(form['result'])
        elif action=='report':text=fields['text']
        elif action in ('register','review','history','inspect'):
            require(action!='inspect' or self.supports_simulation,'NOT_AUTHORIZED')
            text=fields.get('name') or fields.get('text') or '查看地点历史'
        else:raise RuntimeErrorA1('INVALID_ARGUMENT')
        if old:
            tid=old['turn_id'];require(not self._busy(cid),'TURN_BUSY')
            with self.db:self.db.execute("UPDATE turns SET state='RUNNING',calls=0,attempt=attempt+1,error=NULL WHERE id=?",(tid,))
        else:
            tid=self._begin(cid,text,action=='report','UI_FORM',selection)
            with self.db:self.db.execute('INSERT INTO ui_requests VALUES(?,?,?,?,NULL)',(nonce,fingerprint,tid,encode({'conversation':cid,'action':action,'fields':fields})))
        try:
            adapter=self.adapter(tid)
            if action=='register':result=self._call(tid,'start_task',{'template_id':'register_place','target_query':fields['name']})
            elif action=='review':result=self._call(tid,'start_task',{'template_id':'review_place_history','target_query':fields['name'],'compare_with':'last_observation'})
            elif action=='inspect':result=self._call(tid,'start_task',{'template_id':'inspect_place','target_query':fields['name']})
            elif action in ('report','history'):
                entity=fields['entity_uuid'];adapter.runtime._entity(entity,adapter.context.scope)
                ref=adapter.runtime._ref(adapter.context,entity);adapter.place_refs[ref]=entity
                if action=='report':result=self._call(tid,'record_user_report',{'place_ref':ref,'message_ref':adapter.message_ref})
                else:
                    args={'place_ref':ref,'view':'history'}
                    if fields.get('cursor'):args['cursor']=fields['cursor']
                    result=self._call(tid,'read_place',args)
            else:
                args={'task_id':selection['task_id'],'action':fields['action']}
                if fields['action']=='select':args['option_id']=selection['option_id']
                result=self._call(tid,'respond_to_task',args)
            response={'turn_id':tid,'result':result};self._finish_turn(tid,encode(result))
            with self.db:
                self.db.execute('UPDATE ui_requests SET response=? WHERE id=?',(encode(response),nonce))
                if action=='task_action':self.db.execute('UPDATE forms SET used=?,result=? WHERE id=?',(form_fingerprint,encode(response),fields['form']))
            return response
        except RuntimeErrorA1 as e:
            self._finish_turn(tid,error=str(e));raise
    def enqueue(self,cid,text,recordable,nonce,allow_navigation=False):
        conv=self.conversation(cid);require(not self._space(conv['space'])['synthetic'],'NOT_AUTHORIZED')
        require(type(allow_navigation) is bool and (not allow_navigation or self.requires_navigation_consent), 'INVALID_ARGUMENT')
        fingerprint = [cid,text,recordable,'chat']
        if allow_navigation:
            fingerprint.append('allow_navigation')
        fp=digest(fingerprint);old=self.db.execute('SELECT * FROM ui_requests WHERE id=?',(nonce,)).fetchone()
        if old:require(old['fingerprint']==fp,'IDEMPOTENCY_KEY_REUSED');return {'turn_id':old['turn_id']}
        tid=self._begin(cid,text,recordable,'UI_CHAT')
        with self.db:
            self.db.execute('INSERT INTO ui_requests VALUES(?,?,?,?,?)',(nonce,fp,tid,encode({'conversation':cid,'text':text,'recordable':recordable,'allow_navigation':allow_navigation}),encode({'turn_id':tid})))
            self.db.execute('INSERT INTO jobs VALUES(?,?,?,?,NULL,NULL)',(uid(),tid,0,'QUEUED'))
            self.db.execute("UPDATE turns SET state='QUEUED' WHERE id=?",(tid,))
        return {'turn_id':tid}
    def retry_turn(self,tid):
        turn=self._turn(tid);require(turn['kind']=='UI_CHAT' and turn['state'] in ('FAILED','INTERRUPTED'),'INVALID_ARGUMENT')
        require(not self._busy(turn['conversation']),'TURN_BUSY')
        with self.db:
            self.db.execute("UPDATE turns SET attempt=attempt+1,calls=0,state='QUEUED',error=NULL WHERE id=?",(tid,))
            self.db.execute('INSERT INTO jobs VALUES(?,?,?,?,NULL,NULL)',(uid(),tid,turn['attempt']+1,'QUEUED'))
        return {'turn_id':tid}
    def claim_job(self,turn_id=None,claim_id=None):
        self.runner_seen=now()
        cached=None
        if claim_id is not None:
            try:valid=isinstance(claim_id,str) and str(uuid.UUID(claim_id))==claim_id
            except (ValueError,TypeError,AttributeError):valid=False
            require(valid,'INVALID_ARGUMENT')
            cached=self.db.execute('SELECT job,fingerprint FROM runner_claims WHERE id=?',(claim_id,)).fetchone()
            if cached:require(cached['fingerprint']==digest([turn_id]),'IDEMPOTENCY_KEY_REUSED')
        if cached:
            row=self.db.execute('SELECT * FROM jobs WHERE id=?',(cached['job'],)).fetchone()
            require(row is not None,'RECOVERY_REQUIRED')
        elif turn_id is None:
            row=self.db.execute("SELECT * FROM jobs WHERE state='QUEUED' ORDER BY rowid LIMIT 1").fetchone()
        else:
            row=self.db.execute("SELECT * FROM jobs WHERE state='QUEUED' AND turn_id=? ORDER BY rowid LIMIT 1",(turn_id,)).fetchone()
        if not row:return None
        turn=self._turn(row['turn_id'])
        live=(row['state'] in ('QUEUED','RUNNING') and turn['attempt']==row['attempt']
              and turn['state'] in ('QUEUED','RUNNING'))
        adapter=self.adapter(turn['id']) if live else None
        token=secrets.token_urlsafe(32) if live else None
        with self.db:
            if claim_id and not cached:
                self.db.execute('INSERT INTO runner_claims VALUES(?,?,?)',(claim_id,row['id'],digest([turn_id])))
            if live:
                if cached:self.db.execute('DELETE FROM tickets WHERE turn_id=? AND attempt=?',(turn['id'],turn['attempt']))
                self.db.execute('INSERT INTO tickets VALUES(?,?,?,?)',(digest(token),turn['id'],turn['attempt'],self.boot))
                self.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",(row['id'],));self.db.execute("UPDATE turns SET state='RUNNING' WHERE id=?",(turn['id'],))
        history=[{'text':x['text'][:800],'answer':(x['response'] or '')[:1600],'state':x['state']} for x in self.db.execute('SELECT text,response,state FROM turns WHERE conversation=? AND id!=? ORDER BY rowid DESC LIMIT 4',(turn['conversation'],turn['id']))][::-1]
        # Context is factual history and authorized source, never a prescribed tool.
        return {'job_id':row['id'],'turn_id':turn['id'],'attempt':row['attempt'],'ticket':token,'text':turn['text'],
                'recordable':bool(turn['recordable']),'message_ref':adapter.message_ref if adapter else None,'origin':self.origin,
                'history':history,'test_mode':self.test_mode,'conversation_id':turn['conversation'],
                'navigation_authorized':self.navigation_authorized(turn),'job_state':'RUNNING' if live else row['state']}
    def ticket_turn(self,token):
        row=self.db.execute('SELECT * FROM tickets WHERE hash=?',(digest(token),)).fetchone();require(row and row['boot']==self.boot,'NOT_AUTHORIZED')
        turn=self._turn(row['turn_id']);require(turn['attempt']==row['attempt'] and turn['state']=='RUNNING','TURN_CLOSED');return turn['id']
    def complete_job(self,job_id,answer,error=None):
        require(isinstance(answer,str) and (error is None or isinstance(error,str)),'INVALID_ARGUMENT')
        fingerprint=digest([answer,error])
        prior=self.db.execute('SELECT fingerprint,response FROM runner_completions WHERE job=?',(job_id,)).fetchone()
        if prior:
            require(prior['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
            return json.loads(prior['response'])
        row=self.db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone();require(row and row['state'] in ('RUNNING','CANCEL_REQUESTED'),'JOB_NOT_RUNNING')
        cancelled=row['state']=='CANCEL_REQUESTED'
        if cancelled:error='本轮Agent已停止；已接纳任务以任务状态为准。'
        current=self._turn(row['turn_id'])['attempt']==row['attempt']
        with self.db:
            self.db.execute('UPDATE jobs SET state=?,answer=?,error=? WHERE id=?',('FAILED' if error else 'DONE',answer,error,job_id))
            if current:self.db.execute('UPDATE turns SET state=?,response=?,error=? WHERE id=?',('FAILED' if error else 'DONE',answer,error,row['turn_id']))
            self.db.execute('INSERT INTO runner_completions VALUES(?,?,?)',(job_id,fingerprint,encode({'ok':True})))
        if current:
            adapter=self.adapters.pop(row['turn_id'],None)
            if adapter:adapter.close()
        return {'ok':True}
    def stop_turn(self,tid):
        turn=self._turn(tid);require(turn['kind']=='UI_CHAT' and turn['state'] in ('QUEUED','RUNNING'),'TURN_CLOSED')
        with self.db:
            self.db.execute("UPDATE jobs SET state='CANCEL_REQUESTED' WHERE turn_id=? AND state='RUNNING'",(tid,))
            self.db.execute("UPDATE jobs SET state='CANCELLED' WHERE turn_id=? AND state='QUEUED'",(tid,))
            self.db.execute("UPDATE turns SET state='INTERRUPTED',error='本轮Agent已停止；请查看已接纳任务。' WHERE id=?",(tid,))
        adapter=self.adapters.pop(tid,None)
        if adapter:adapter.close()
        return {'turn_id':tid,'state':'INTERRUPTED'}
    def report_detail(self,sid,report_id):
        c=self.coordinator(sid)
        with c.lease():
            r=self.runtime(sid);context=r.begin_turn(self.subject,write=False)
            try:return r.report(context,report_id)
            finally:r.contexts.pop(context.session_id,None)

    def review_enabled(self, sid):
        return bool(self._space(sid)['synthetic'])

    def state(self,cid=None):
        spaces=[{k:x[k] for k in ('id','label','synthetic')} for x in self.db.execute('SELECT * FROM spaces ORDER BY rowid')]
        if cid is None:cid=self.db.execute('SELECT id FROM conversations ORDER BY rowid LIMIT 1').fetchone()[0]
        conv=self.conversation(cid);sid=conv['space'];space=self._space(sid);c=self.coordinator(sid);publication=c.status()
        tasks=[];places=[];reviews=None
        review_enabled=self.review_enabled(sid)
        if review_enabled:
            if space['synthetic'] or not publication['business_ready']:
                self._drop_runtime(sid)
            if sid not in self.reviewactors:self.reviewactors[sid]=c.reviewer(self.subject)
            actor=self.reviewactors[sid]
            reviews=c.inspect(actor)
            decision_count=c.review_db.execute('SELECT COUNT(*) FROM requests').fetchone()[0]
            for item in reviews['items']:
                item['form']=self._form(sid,'review',item['review_id'],item['snapshot_hash']+':'+str(decision_count),item)
            for decision in reviews['decisions']:
                stored=c.review_db.execute('SELECT payload,response,release_response FROM requests WHERE id=?',(decision['id'],)).fetchone()
                original=json.loads(stored['payload']);response=json.loads(stored['response']) if stored['response'] else {}
                released=json.loads(stored['release_response']) if stored['release_response'] else {}
                decision.update(note=original['note'],disposition=original['disposition'],report_id=response.get('report_id'),release_outcome=released.get('outcome'))
        if review_enabled and (space['synthetic'] or not publication['business_ready']):
            folder=c.directory(publication['published'])
            with contextlib.closing(sqlite3.connect(folder.resolve().joinpath('tasks.sqlite').as_uri()+'?mode=ro',uri=True)) as db:
                tasks=[json.loads(x[0]) for x in db.execute('SELECT data FROM tasks ORDER BY rowid DESC LIMIT 30')]
                tasks=[{'task_id':t['id'],'name':t['target_query'],'state':t['state'],'revision':str(t['revision']),'template_id':t['template'],'allowed_actions':[],'choices':[]} for t in tasks]
        elif publication['business_ready']:
            r=self.runtime(sid)
            tasks=[r._public_task(json.loads(x[0])) for x in r.db.execute('SELECT data FROM tasks WHERE subject=? ORDER BY rowid DESC LIMIT 50',(self.subject,))]
            for task in tasks:
                task['name']=r.task(task['task_id'])['target_query'];task['form']=self._form(sid,'task',task['task_id'],task['revision'],task)
            places=[{'entity_uuid':x['entity_uuid'],'name':x['display_name']} for x in r.memory.entities.values() if x['kind']!='report' and x['state']=='ACTIVE']
        messages=[dict(x) for x in self.db.execute('SELECT id,text,recordable,kind,state,attempt,calls,response,error FROM turns WHERE conversation=? ORDER BY rowid DESC LIMIT 50',(cid,))][::-1]
        bindings=[]
        if publication['business_ready'] and not space['synthetic']:
            from .bindings import list_reviews
            with c.lease():bindings=list_reviews(self,sid,self.runtime(sid))
        return {'subject':self.subject,'test_mode':self.test_mode,'spaces':spaces,'conversations':[dict(x) for x in self.db.execute('SELECT * FROM conversations ORDER BY rowid')],
                'conversation':conv,'publication':{'phase':publication['phase'],'business_ready':publication['business_ready'],'revision':publication['published']['revision']},
                'tasks':tasks if publication['business_ready'] or review_enabled else None,
                'task_state_available':bool(publication['business_ready'] or review_enabled),
                'places':places,'reviews':reviews,'binding_reviews':bindings,'messages':messages,'busy':self._busy(cid),'agent_available':now()-self.runner_seen<10}
    def review_action(self,sid,action,fields):
        if action=='confirm_binding':
            from .bindings import confirm
            return confirm(self,sid,fields)
        require(self.review_enabled(sid),'NOT_AUTHORIZED');self._drop_runtime(sid)
        c=self.coordinator(sid)
        if sid not in self.reviewactors:self.reviewactors[sid]=c.reviewer(self.subject)
        actor=self.reviewactors[sid]
        if action=='resolve':
            form=self._form_row(fields['form'],sid,'review');item=json.loads(form['data'])
            request={'request_id':form['id'],'review_id':item['review_id'],'snapshot_hash':item['snapshot_hash'],
                     'disposition':fields['disposition'],'note':fields['note']}
            return c.resolve(actor,request)
        if action=='retry':return c.retry(actor,fields['request_id'])
        if action=='finish':return c.finish(actor,fields['request_id'])
        raise RuntimeErrorA1('INVALID_ARGUMENT')
