"""Durable review saga reusing frozen A1 completion/commit paths and C4 publish.

Review state is outside COW generations. All operations are trusted-host only.
No execution command is sent while accounting for an existing completion.
"""
import contextlib,contextvars,copy,json,sqlite3,time,uuid
from dataclasses import dataclass
from pathlib import Path
from agent_publication.coordinator import Coordinator,load,save
from agent_runtime import Runtime,SimulatedInspector
from agent_runtime.common import require,digest,encode,RuntimeErrorA1
from agent_runtime.runtime import TERMINAL


@dataclass(frozen=True)
class Reviewer:
    principal:str
    can_resolve:bool

class _ReleaseAlreadyActive(Exception):
    """The same original publication completed before this retry got ownership."""


class ReceiptOnlyInspector:
    kind='TEST_FIXTURE';idempotent=True;available=True
    def __init__(self,inspector,action_id,receipt_hash):
        self.inspector=inspector;self.kind=inspector.kind;self.action_id=action_id;self.receipt_hash=receipt_hash
    def query(self,action_id):
        require(action_id==self.action_id,'RECEIPT_CONFLICT')
        receipt=self.inspector.query(action_id)
        require(receipt is not None,'RECEIPT_UNAVAILABLE')
        require(digest(receipt)==self.receipt_hash and receipt['state']=='SUCCEEDED','RECEIPT_CONFLICT')
        return receipt
    def cancel(self,action_id):return self.query(action_id)
    def submit(self,*args,**kwargs):raise RuntimeErrorA1('REVIEW_DISPATCH_FORBIDDEN')


class ReviewRuntime(Runtime):
    def adopt_completion(self,task_id,action_id,request_id,receipt_hash,expected_text):
        """Restore a verified, dropped association; never assign a terminal state."""
        with self.lock,self.db:
            task=self._task(task_id)
            marker={'request_id':request_id,'action_id':action_id,'receipt_hash':receipt_hash}
            if task.get('memory_request_id'):
                row=self.db.execute('SELECT task_id,kind,request FROM outbox WHERE id=?',(task['memory_request_id'],)).fetchone()
                job=json.loads(row['request']) if row else {};e=job.get('evidence') or {}
                require(row and row['task_id']==task_id and row['kind']=='MEMORY' and job.get('operation') in ('create_entity','write_notes')
                        and e.get('task_id')==task_id and e.get('entity')==task['entity'] and e.get('evidence_class')==self.inspection_evidence
                        and e.get('text')==expected_text,'RECEIPT_CONFLICT')
            if task.get('review_adoption'):
                require(task['review_adoption']==marker,'REVIEW_ALREADY_DECIDED')
                if task['state']=='RECOVERING' and task.get('memory_request_id'):
                    task['error']=None;self._save(task,'review_commit_retry_requested')
                return
            require(task['state']=='RECOVERING' and not task.get('pending_result'),'REVIEW_STATE_CHANGED')
            require(any(x.get('action_id')==action_id and digest(x)==receipt_hash for x in task['partial_results']),'RECEIPT_CONFLICT')
            if task.get('memory_request_id'):
                require(task.get('action_id')==action_id,'RECEIPT_CONFLICT')
                task.update(error=None,review_adoption=marker);self._save(task,'review_existing_commit_adopted');return
            require(not task.get('action_id'),'REVIEW_STATE_CHANGED')
            task.update(action_id=action_id,cancel_requested=True,recovery_from='CANCELLING',error=None,review_adoption=marker)
            self._save(task,'review_completion_adopted')


class ReviewCoordinator(Coordinator):
    review_map_kind = 'TEST_FIXTURE'
    review_runtime = ReviewRuntime

    def open_review_inspector(self):
        return SimulatedInspector(self.root/'external.sqlite') if (self.root/'external.sqlite').is_file() else None

    def __init__(self,root):
        super().__init__(root);self.reviewers={}
        self._release_expected=contextvars.ContextVar('review_release_expected',default=None)
        self.review_db=sqlite3.connect(str(self.root/'review.sqlite'),timeout=10);self.review_db.row_factory=sqlite3.Row
        self.review_db.execute('PRAGMA synchronous=FULL')
        self.review_db.executescript('''
          CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,principal TEXT,fingerprint TEXT,payload TEXT,plan TEXT,
            status TEXT,response TEXT,release_status TEXT DEFAULT 'NOT_STARTED',release_response TEXT);
          CREATE TABLE IF NOT EXISTS owners(review_id TEXT PRIMARY KEY,request_id TEXT UNIQUE);
          CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,request_id TEXT,event TEXT,detail TEXT,stamp_ns TEXT);
        ''')
    @contextlib.contextmanager
    def lock(self,owner=False,exclusive=False,nonblocking=False):
        with super().lock(owner=owner,exclusive=exclusive,nonblocking=nonblocking):
            expected=self._release_expected.get() if hasattr(self,'_release_expected') else None
            if owner and expected is not None:
                # This check is inside the actual base publisher's owner lock,
                # not merely in the earlier review preflight.
                with super().lock():
                    phase,txn=self._phase();p=self.pointer()
                    if phase=='ACTIVE' and p in (expected['previous'],expected['candidate']):raise _ReleaseAlreadyActive()
                    require(txn and txn['id']==expected['id'] and txn['candidate']==expected['candidate'],'REVIEW_STATE_CHANGED')
            yield
    def close(self):
        if hasattr(self,'review_db'):self.review_db.close()
        super().close()
    def reviewer(self,principal,can_resolve=True):
        require(isinstance(principal,str) and 0<len(principal)<=128 and type(can_resolve)is bool,'NOT_AUTHORIZED')
        actor=Reviewer(principal,can_resolve);self.reviewers[id(actor)]=actor;return actor
    def _auth(self,actor,write=False):
        require(isinstance(actor,Reviewer) and self.reviewers.get(id(actor)) is actor and (not write or actor.can_resolve),'NOT_AUTHORIZED')
    def _audit(self,rid,event,detail):
        self.review_db.execute('INSERT INTO audit(request_id,event,detail,stamp_ns) VALUES(?,?,?,?)',
                              (rid,event,encode(detail),str(time.time_ns())))
    def _source_rows(self,txn):
        dbpath=self.directory(txn['previous'])/'tasks.sqlite'
        with contextlib.closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory=sqlite3.Row
            tasks=[json.loads(x[0]) for x in db.execute('SELECT data FROM tasks')]
            actions={x['id']:dict(x) for x in db.execute('SELECT * FROM actions')}
            outbox={x['id']:dict(x) for x in db.execute('SELECT * FROM outbox')}
        return tasks,actions,outbox
    def _pending(self,txn):
        tasks,actions,outbox=self._source_rows(txn);pending=[]
        for task in tasks:
            if task['state'] in TERMINAL:continue
            completed=[x for x in task['partial_results'] if x.get('state')=='SUCCEEDED']
            for aid in sorted({x.get('action_id') for x in completed if isinstance(x.get('action_id'),str)}):
                receipts=[x for x in completed if x.get('action_id')==aid]
                rid=str(uuid.uuid5(uuid.UUID(txn['id']),task['id']+':'+aid))
                pending.append({'review_id':rid,'task':task,'action_id':aid,'receipts':receipts,
                                'action':actions.get(aid),'outbox':outbox.get(aid)})
        return pending
    def _receipt(self,item,available=True):
        s=self.open_review_inspector() if available else None
        if s is None:return None,None
        try:
            receipt=s.query(item['action_id'])
            row=s.db.execute('SELECT fingerprint FROM effects WHERE id=?',(item['action_id'],)).fetchone()
            return receipt,row[0] if row else None
        finally:s.close()
    def _check(self,item,receipt,fingerprint):
        require(receipt is not None,'RECEIPT_UNAVAILABLE')
        require(receipt.get('state')=='SUCCEEDED' and receipt.get('evidence_class')==self.review_runtime.inspection_evidence,'RECEIPT_CONFLICT')
        require(isinstance(receipt.get('result'),dict) and isinstance(receipt['result'].get('text'),str)
                and len(receipt['result']['text'].encode())<=4096,'RECEIPT_CONFLICT')
        task,action,outbox=item['task'],item['action'],item['outbox']
        require(task['template']=='inspect_place' and task['mode']=='SIMULATION','UNSUPPORTED_REVIEW')
        require(action and outbox and action['task_id']==outbox['task_id']==task['id'] and outbox['kind']=='SIMULATED_ACTION','RECEIPT_CONFLICT')
        require(action['state']=='SUCCEEDED' and json.loads(action['receipt'])==receipt and json.loads(outbox['receipt'])==receipt,'RECEIPT_CONFLICT')
        require(all(x==receipt for x in item['receipts']),'RECEIPT_CONFLICT')
        require(digest(json.loads(action['payload']))==fingerprint and json.loads(outbox['request'])==json.loads(action['payload']),'RECEIPT_CONFLICT')
        require(receipt['action_id']==item['action_id'],'RECEIPT_CONFLICT')
    def _snapshot_evidence(self,item,txn,receipt,fingerprint):
        return {'transaction':txn['id'],'generation':txn['previous']['generation'],'item':item,
                'external_receipt':receipt,'external_fingerprint':fingerprint}
    def _snapshot(self,item,txn,receipt,fingerprint):
        return digest(self._snapshot_evidence(item,txn,receipt,fingerprint))
    def inspect(self,actor,available=True):
        self._auth(actor)
        with self.lock():
            phase,txn=self._phase();items=[]
            if txn and phase in ('WAITING_REVIEW','WAITING_TASK'):
                require(txn['previous']['map']['kind']==self.review_map_kind,'UNSUPPORTED_REVIEW')
                for item in self._pending(txn):
                    receipt,fp=self._receipt(item,available);error=None
                    try:self._check(item,receipt,fp)
                    except RuntimeErrorA1 as e:error=e.code
                    owner=self.review_db.execute('SELECT request_id FROM owners WHERE review_id=?',(item['review_id'],)).fetchone()
                    allowed=[] if owner or not actor.can_resolve else ['hold'] if error else ['hold','accept_completed']
                    items.append({'review_id':item['review_id'],'task_id':item['task']['id'],'action_id':item['action_id'],
                      'task_revision':item['task']['revision'],'receipt':receipt,'validation_error':error,
                      'snapshot_hash':self._snapshot(item,txn,receipt,fp),'allowed_decisions':allowed,
                      'retry_request_id':owner['request_id'] if owner else None})
            decisions=[]
            for row in self.review_db.execute('SELECT id,principal,status,release_status,plan FROM requests ORDER BY rowid DESC LIMIT 20'):
                d={k:row[k] for k in ('id','principal','status','release_status')};d['task_id']=json.loads(row['plan'])['task_id']
                d['next_action']='retry' if row['status']=='PENDING' else 'finish' if row['status']=='APPLIED' and row['release_status']!='DONE' else 'none'
                decisions.append(d)
            return {'phase':phase,'can_resolve':actor.can_resolve,'items':items,'decisions':decisions}
    def retry(self,actor,request_id,available=True,fault=lambda p:None):
        self._auth(actor,True)
        row=self.review_db.execute('SELECT principal,payload FROM requests WHERE id=?',(request_id,)).fetchone()
        require(row is not None,'REVIEW_NOT_FOUND');require(row['principal']==actor.principal,'NOT_AUTHORIZED')
        return self.resolve(actor,json.loads(row['payload']),available,fault)
    def _apply(self,row,fault,available):
        plan=json.loads(row['plan']);payload=json.loads(row['payload']);txn=plan['transaction']
        raw=self.open_review_inspector() if available else None
        require(raw is not None,'RECEIPT_UNAVAILABLE');r=None
        try:
            facade=ReceiptOnlyInspector(raw,plan['action_id'],plan['receipt_hash']);facade.query(plan['action_id'])
            from agent_publication.coordinator import provider_for
            r=self.review_runtime(self.directory(txn['previous']),provider=provider_for(txn['previous']['map'],self.root),mode='SIMULATION',inspector=facade,fault=fault)
            r.adopt_completion(plan['task_id'],plan['action_id'],row['id'],plan['receipt_hash'],plan['receipt']['result']['text']);fault('after_adoption')
            task=r.run_until_wait(plan['task_id']);require(task['state']=='SUCCEEDED','REVIEW_COMMIT_PENDING',task.get('error') or task['state'])
            report=r.report(r.begin_turn(r.task(plan['task_id'])['subject']),task['result']['report_id'])
            require(report['text']==plan['receipt']['result']['text'] and report['evidence_class']==self.review_runtime.inspection_evidence,'RECEIPT_CONFLICT')
            facade.query(plan['action_id']);fault('after_task_completed')
            response={'review_id':payload['review_id'],'request_id':row['id'],'review_resolved':True,'task_id':plan['task_id'],
                      'action_id':plan['action_id'],'report_id':report['report_id'],'state':'SUCCEEDED','publication_released':False}
            with self.review_db:
                self.review_db.execute('UPDATE requests SET status=?,response=? WHERE id=?',('APPLIED',encode(response),row['id']))
                self._audit(row['id'],'review_applied',response)
            fault('after_applied');return response
        finally:
            if r:r.close()
            raw.close()
    def resolve(self,actor,payload,available=True,fault=lambda p:None):
        try:return self._resolve(actor,payload,available,fault)
        except RuntimeErrorA1 as e:
            rid=payload.get('request_id','invalid') if isinstance(payload,dict) else 'invalid'
            with self.review_db:self._audit(str(rid)[:128],'request_rejected',{'code':e.code,'principal':actor.principal if self.reviewers.get(id(actor)) is actor else None})
            raise
    def _resolve(self,actor,payload,available=True,fault=lambda p:None):
        self._auth(actor,True)
        require(isinstance(payload,dict) and set(payload)=={'request_id','review_id','snapshot_hash','disposition','note'},'INVALID_ARGUMENT')
        require(payload['disposition'] in ('hold','accept_completed') and isinstance(payload['note'],str) and 0<len(payload['note'])<=1000,'INVALID_ARGUMENT')
        try:rid=str(uuid.UUID(payload['request_id']));uuid.UUID(payload['review_id'])
        except (ValueError,TypeError,AttributeError):raise RuntimeErrorA1('INVALID_ARGUMENT')
        fingerprint=digest({'actor':actor.principal,'payload':payload})
        with self.lock(owner=True,nonblocking=True),self.lock(exclusive=True):
            row=self.review_db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
            if row:
                require(row['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
                if row['status'] in ('APPLIED','HELD'):return json.loads(row['response'])
                phase,txn=self._phase();plan=json.loads(row['plan'])
                require(phase=='WAITING_REVIEW' and txn['id']==plan['transaction']['id'] and self.pointer()==plan['transaction']['previous'],'REVIEW_STATE_CHANGED')
                return self._apply(row,fault,available)
            phase,txn=self._phase();require(phase=='WAITING_REVIEW' and self.pointer()==txn['previous'],'REVIEW_STATE_CHANGED')
            owner=self.review_db.execute('SELECT request_id FROM owners WHERE review_id=?',(payload['review_id'],)).fetchone()
            require(not owner,'REVIEW_ALREADY_DECIDED')
            require(txn['previous']['map']['kind']==self.review_map_kind,'UNSUPPORTED_REVIEW')
            item=next((x for x in self._pending(txn) if x['review_id']==payload['review_id']),None);require(item is not None,'REVIEW_NOT_FOUND')
            receipt,fp=self._receipt(item,available)
            require(self._snapshot(item,txn,receipt,fp)==payload['snapshot_hash'],'REVIEW_STALE')
            if payload['disposition']=='accept_completed':self._check(item,receipt,fp)
            plan={'transaction':txn,'task_id':item['task']['id'],'action_id':item['action_id'],'receipt':receipt,
                  'receipt_hash':digest(receipt),'snapshot_task_revision':item['task']['revision'],
                  'evidence_snapshot':self._snapshot_evidence(item,txn,receipt,fp)}
            response={'review_id':item['review_id'],'request_id':rid,'review_resolved':False,'publication_released':False,'status':'HELD'} if payload['disposition']=='hold' else None
            with self.review_db:
                self.review_db.execute('INSERT INTO requests(id,principal,fingerprint,payload,plan,status,response) VALUES(?,?,?,?,?,?,?)',
                    (rid,actor.principal,fingerprint,encode(payload),encode(plan),'HELD' if response else 'PENDING',encode(response) if response else None))
                if response is None:self.review_db.execute('INSERT INTO owners VALUES(?,?)',(item['review_id'],rid))
                self._audit(rid,'decision_recorded',{'actor':actor.principal,'payload':payload,'receipt_hash':plan['receipt_hash']})
            fault('after_decision')
            if response:return response
            return self._apply(self.review_db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone(),fault,available)
    def finish(self,actor,request_id,fault=lambda p:None):
        try:return self._finish(actor,request_id,fault)
        except RuntimeErrorA1 as e:
            with self.review_db:self._audit(str(request_id)[:128],'release_rejected',{'code':e.code,'principal':actor.principal if self.reviewers.get(id(actor)) is actor else None})
            raise
    def _finish(self,actor,request_id,fault=lambda p:None):
        self._auth(actor,True);operation=None;txn=None
        with self.lock(owner=True,nonblocking=True),self.lock(exclusive=True):
            row=self.review_db.execute('SELECT * FROM requests WHERE id=?',(request_id,)).fetchone()
            require(row and row['principal']==actor.principal and row['status']=='APPLIED','REVIEW_PENDING')
            if row['release_status']=='DONE':return json.loads(row['release_response'])
            plan=json.loads(row['plan']);txn=plan['transaction'];phase,current=self._phase();p=self.pointer()
            if phase=='ACTIVE':
                require(p==txn['candidate'] or row['release_status']=='STARTED','REVIEW_STATE_CHANGED')
                require(p in (txn['candidate'],txn['previous']),'RELEASE_OUTCOME_UNKNOWN');operation='already_active'
            else:
                require(current['id']==txn['id'],'REVIEW_STATE_CHANGED')
                require(not self._pending(current),'UNRESOLVED_REVIEWS')
                require(not any(json.loads(x['plan'])['transaction']['id']==txn['id'] for x in self.review_db.execute("SELECT plan FROM requests WHERE status='PENDING'")),
                        'UNRESOLVED_REVIEWS','accepted decision has not been reconciled to its task commit')
                # Recheck the terminal receipt immediately before releasing.
                inspector=self.open_review_inspector()
                require(inspector is not None,'RECEIPT_UNAVAILABLE')
                try:
                    for other in self.review_db.execute("SELECT plan FROM requests WHERE status='APPLIED'"):
                        check=json.loads(other['plan'])
                        if check['transaction']['id']==txn['id']:
                            ReceiptOnlyInspector(inspector,check['action_id'],check['receipt_hash']).query(check['action_id'])
                finally:inspector.close()
                # Recheck committed report bodies, not just the external terminal flag.
                runtime,sim=self.runtime(txn['previous'],self.directory(txn['previous']))
                try:
                    for other in self.review_db.execute("SELECT id,plan,response FROM requests WHERE status='APPLIED'"):
                        check=json.loads(other['plan'])
                        if check['transaction']['id']!=txn['id']:continue
                        task=runtime.task(check['task_id']);response=json.loads(other['response'])
                        require(task['state']=='SUCCEEDED' and task['result']['report_id']==response['report_id'],'REVIEW_STATE_CHANGED')
                        body=runtime.report(runtime.begin_turn(task['subject']),response['report_id'])
                        require(body['text']==check['receipt']['result']['text'] and body['evidence_class']==self.review_runtime.inspection_evidence,'RECEIPT_CONFLICT')
                finally:runtime.close();sim.close() if sim else None
                with self.review_db:
                    self.review_db.execute('UPDATE requests SET release_status=? WHERE id=?',('STARTED',request_id))
                    self._audit(request_id,'release_intent',{'transaction_id':txn['id']})
                fault('after_release_intent')
                if phase=='WAITING_REVIEW':
                    current.pop('reason',None);self._set('WAITING_TASK',current);fault('after_review_ready');operation='publish'
                elif phase in ('WAITING_TASK','QUIESCING','WAITING_OWNER','WAITING_RECEIPTS'):operation='publish'
                elif phase in ('QUIESCED','VALIDATED'):operation='recover'
                else:raise RuntimeErrorA1('REVIEW_STATE_CHANGED')
        # Base coordinator owns its own lock; never nest the publication owner.
        fault('before_publication_dispatch')
        guard=self._release_expected.set(txn)
        try:
            try:
                if operation=='publish':
                    outcome=super().publish(txn['candidate']['map'],fault=fault)
                    if not outcome['published']:return {'review_resolved':True,'publication_released':False,'reason':outcome['reason']}
                elif operation=='recover':outcome=super().recover()
                else:outcome={'already_active':True}
            except _ReleaseAlreadyActive:outcome={'already_active':True}
        finally:self._release_expected.reset(guard)
        fault('after_publication_returned')
        with self.lock(owner=True,nonblocking=True),self.lock(exclusive=True):
            phase,_=self._phase();p=self.pointer();require(phase=='ACTIVE' and p in (txn['candidate'],txn['previous']),'RELEASE_OUTCOME_UNKNOWN')
            response={'request_id':request_id,'review_resolved':True,'publication_released':True,
                      'outcome':'published_candidate' if p==txn['candidate'] else 'retained_previous','published':p}
            with self.review_db:
                self.review_db.execute('UPDATE requests SET release_status=?,release_response=? WHERE id=?',('DONE',encode(response),request_id))
                self._audit(request_id,'release_completed',response)
            return response
