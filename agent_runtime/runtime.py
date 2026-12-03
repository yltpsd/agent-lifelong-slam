"""Seven-tool Gateway, durable task machine, outbox and M0 commit reconciliation.

The Python host is the trusted application boundary. Contexts, source messages,
selection receipts and worker ticks are not model-controlled tool arguments.
"""
import copy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
import jsonschema
from memory_v2.service import MemoryService, match as evergreen_match
from memory_v2.errors import MemoryErrorV2
from memory_v2.persistence import file_sha, atomic
from .common import RuntimeErrorA1, require, encode, digest, token, normalized, snippet

HERE = Path(__file__).resolve().parent
CONTRACT = HERE.parent / 'agent_contract'
TERMINAL = {'SUCCEEDED', 'FAILED', 'CANCELLED'}
WRITES = {'start_task', 'respond_to_task', 'record_user_report'}
PLACE_REFERENCE = re.compile(r'place_[0-9a-f]{32}')
# The report search and detail/task read views add no write action or state transition.
READ_ONLY_CONTRACT_UPGRADES = {
    '00262edd6c90fde22bcbfb0a54de89a0591cdb7768ad4f55ec18ff86dd6f10a2':
        '82f480b144c7efa1e6492822c14c0d6dfa04921988de737bdf6a1c856f593e13',
}


@dataclass(frozen=True)
class TrustedContext:
    session_id: str
    subject: str
    scope: str
    write: bool


class Runtime:
    # Trusted host subclasses may install a different simulation adapter.
    # The default Gateway still accepts only the original test fixture.
    inspection_evidence = 'TEST_FIXTURE'
    inspection_source = 'fixture:simulated-inspector'

    def __init__(self, root, provider=None, mode='OFFLINE', inspector=None, clock=time.time,
                 fault=None, memory_policy=None, max_tasks=1000):
        require(mode in ('OFFLINE', 'SIMULATION'), 'NOT_AUTHORIZED', 'LIVE is not implemented in A1')
        require(inspector is None or (mode == 'SIMULATION' and inspector.kind == self.inspection_evidence), 'NOT_AUTHORIZED')
        self.root = Path(root).resolve()
        # M0 owns the single-writer lock; acquire it before accessing the task DB.
        self.memory = MemoryService(self.root / 'memory', provider=provider, policy=memory_policy)
        self.provider = self.memory.provider
        self.mode, self.inspector, self.clock = mode, inspector, clock
        self.fault = fault or (lambda stage: None)
        self.max_tasks, self.failed = max_tasks, False
        self.lock = threading.RLock()
        self.contexts = {}
        self.schema = json.loads((HERE / 'agent_api.schema.json').read_text(encoding='utf-8'))
        self.validator = jsonschema.Draft7Validator(self.schema)
        fsm = json.loads((CONTRACT / 'task_states.json').read_text(encoding='utf-8'))
        self.transitions = {(x['from'], x['event']): x['to'] for x in fsm['transitions']}
        for rule in fsm['shared_rules']:
            for state in rule['from']:
                self.transitions[(state, rule['event'])] = rule['to']
        # A0 lacked a recovery edge for a task that crashed before target resolution.
        extension=json.loads((HERE/'state_extensions.json').read_text(encoding='utf-8'))
        for item in extension['transitions']:
            require((item['from'],item['event']) not in self.transitions,'RECOVERY_REQUIRED')
            self.transitions[(item['from'],item['event'])]=item['to']
        self.db = None
        try:
            marker=self.root/'runtime.identity.json'
            require(not marker.exists() or (self.root/'tasks.sqlite').is_file(),'RECOVERY_REQUIRED','task database missing; do not create an empty replacement')
            self.db = sqlite3.connect(str(self.root / 'tasks.sqlite'), check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            require(self.db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'RECOVERY_REQUIRED')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,subject TEXT NOT NULL,scope TEXT NOT NULL,state TEXT NOT NULL,revision INTEGER NOT NULL,data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS task_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT NOT NULL,revision INTEGER NOT NULL,event TEXT NOT NULL,state TEXT NOT NULL,detail TEXT NOT NULL,recorded_at_ns TEXT NOT NULL,UNIQUE(task_id,revision));
                CREATE TABLE IF NOT EXISTS request_results(subject TEXT,scope TEXT,request_id TEXT,fingerprint TEXT NOT NULL,response TEXT NOT NULL,PRIMARY KEY(subject,scope,request_id));
                CREATE TABLE IF NOT EXISTS refs(id TEXT PRIMARY KEY,subject TEXT,scope TEXT,entity TEXT,expires REAL);
                CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,session TEXT,subject TEXT,scope TEXT,text TEXT,expires REAL,recordable INTEGER,recorded_at_ns TEXT);
                CREATE TABLE IF NOT EXISTS selections(id TEXT PRIMARY KEY,subject TEXT,scope TEXT,task_id TEXT,revision INTEGER,option_id TEXT,used INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS names(scope TEXT,name TEXT,task_id TEXT,PRIMARY KEY(scope,name));
                CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY,task_id TEXT,state TEXT,payload TEXT,receipt TEXT);
                CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,task_id TEXT,kind TEXT,state TEXT,request TEXT,receipt TEXT);
                CREATE TABLE IF NOT EXISTS provenance(id TEXT PRIMARY KEY,task_id TEXT UNIQUE,entity TEXT,evidence_class TEXT,message_ref TEXT,text TEXT,receipt TEXT,source_subject TEXT,source_recorded_at_ns TEXT,committed_at_ns TEXT,storage_entity_uuid TEXT);
                CREATE TABLE IF NOT EXISTS report_intents(entity TEXT,message_ref TEXT,task_id TEXT NOT NULL,PRIMARY KEY(entity,message_ref));
                CREATE TABLE IF NOT EXISTS cursors(id TEXT PRIMARY KEY,subject TEXT,scope TEXT,entity TEXT,memory_revision INTEGER,provenance_count INTEGER,offset INTEGER,expires REAL);
                CREATE TABLE IF NOT EXISTS map_snapshots(id TEXT PRIMARY KEY,subject TEXT,scope TEXT,content TEXT);
                CREATE TABLE IF NOT EXISTS task_cursors(id TEXT PRIMARY KEY,subject TEXT,scope TEXT,entity TEXT,
                    event_highwater INTEGER,offset INTEGER,expires REAL);
            ''')
            expected = {'schema_version': '3', 'memory_space': self.memory.space, 'mode': mode,
                        'action_contract': digest(self.schema), 'fsm_contract': digest([fsm,extension])}
            prior_contract = None
            with self.db:
                for key, value in expected.items():
                    row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
                    if key == 'action_contract' and row and READ_ONLY_CONTRACT_UPGRADES.get(row[0]) == value:
                        prior_contract = row[0]
                    else:
                        require(row is None or row[0] == value, 'RECOVERY_REQUIRED', 'runtime metadata mismatch: '+key)
                    self.db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)', (key, value))
                instance=self.db.execute("SELECT value FROM meta WHERE key='instance_id'").fetchone()
                if not instance:self.db.execute('INSERT INTO meta VALUES(?,?)',('instance_id',str(uuid.uuid4())))
                instance_id=self.db.execute("SELECT value FROM meta WHERE key='instance_id'").fetchone()[0]
            identity={'instance_id':instance_id,'memory_space':self.memory.space}
            if marker.exists():require(json.loads(marker.read_text())==identity,'RECOVERY_REQUIRED','runtime identity mismatch')
            else:
                require(self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]==0,'RECOVERY_REQUIRED','runtime identity marker missing')
                atomic(marker,encode(identity).encode())
            with self.db:
                if prior_contract is not None:
                    self.db.execute("UPDATE meta SET value=? WHERE key='action_contract' AND value=?",
                                    (expected['action_contract'], prior_contract))
                for row in self.db.execute('SELECT data FROM tasks').fetchall():
                    task = json.loads(row[0])
                    if task['state'] not in TERMINAL and task['state'] != 'RECOVERING':
                        task['recovery_from'] = task['state']
                        self._move(task, 'restart_or_unknown_effect')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        self.memory.close()

    def _now_ns(self):
        return str(int(self.clock()*1_000_000_000))

    def begin_turn(self, subject, scope=None, write=True):
        """Trusted host supplies authenticated subject/scope, never the model JSON."""
        with self.lock:
            require(isinstance(subject, str) and 0 < len(subject) <= 128, 'NOT_AUTHORIZED')
            self.contexts={k:v for k,v in self.contexts.items() if v['expires']>=self.clock() and v['calls']<8}
            require(len(self.contexts)<256,'RESOURCE_EXHAUSTED','too many active application turns')
            if scope:
                self.memory.active(self.memory.entity(scope))
            c = TrustedContext(token('session'), subject, scope or '', bool(write))
            self.contexts[c.session_id] = {'context': c, 'calls': 0,'expires':self.clock()+3600}
            return c

    def _auth(self, c, write=False):
        require(isinstance(c, TrustedContext) and self.contexts.get(c.session_id, {}).get('context') is c, 'NOT_AUTHORIZED')
        require(self.contexts[c.session_id]['expires']>=self.clock(),'NOT_AUTHORIZED')
        require(not write or c.write, 'NOT_AUTHORIZED')
        require(not self.failed and not self.memory.failed, 'RECOVERY_REQUIRED')

    def add_user_message(self, c, text, recordable=False):
        with self.lock:
            self._auth(c)
            require(isinstance(text, str) and 0 < len(text.encode()) <= 4096, 'INVALID_ARGUMENT')
            require(self.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0]<10000,'RESOURCE_EXHAUSTED')
            mid = token('message')
            with self.db:
                self.db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)',
                                (mid, c.session_id, c.subject, c.scope, text, self.clock()+3600, int(recordable),self._now_ns()))
            return mid

    def selection_receipt(self, c, task_id, option_id, revision):
        """Trusted UI/user-choice receipt; not an exposed model tool."""
        with self.lock:
            self._auth(c, True)
            task = self._owned_task(c, task_id)
            require(task['state'] == 'WAITING_SELECTION' and task['revision'] == revision, 'REVISION_CONFLICT')
            require(option_id in task['choices'], 'STALE_REFERENCE')
            sid = token('selection')
            with self.db:
                self.db.execute('INSERT INTO selections VALUES(?,?,?,?,?,?,0)', (sid,c.subject,c.scope,task_id,revision,option_id))
            return sid

    def _entity(self, entity, scope):
        n = self.memory.entity(entity)
        self.memory.active(n)
        if scope:
            parent = self.memory.entity(scope)
            self.memory.active(parent)
            require(n['_path'] == parent['_path'] or n['_path'].startswith(parent['_path']+'/'), 'NOT_AUTHORIZED')
        return n

    def _find(self, query, scope, exact=False):
        q = normalized(query)
        rows = []
        for n in self.memory.entities.values():
            if n['kind']=='report':continue
            try:
                self._entity(n['entity_uuid'], scope)
            except (MemoryErrorV2, RuntimeErrorA1):
                continue
            names = [normalized(n['display_name'])] + [normalized(x) for x in n.get('aliases', [])]
            parent = self.memory.parent_path(scope or None)
            if exact:
                matched = q in names and n['_path'].rsplit('/',1)[0] == parent
                ranked=None;substring=False
            else:
                ranked=evergreen_match(query,n['display_name'],n) if q else None
                substring=any(q in name for name in names)
                matched=not q or ranked is not None or substring
            if matched:
                rows.append({'entity_uuid': n['entity_uuid'], 'name': n['display_name'],
                             'path': n['_path'], 'exact': q in names,'rank':ranked[0] if ranked else 3,
                             'requires_selection':bool(ranked and ranked[0]==4 and not substring)})
        return sorted(rows, key=lambda x:(not x['exact'],x['rank'],x['path'],x['entity_uuid']))

    def _ref(self, c, entity):
        require(self.db.execute('SELECT COUNT(*) FROM refs').fetchone()[0]<10000,'RESOURCE_EXHAUSTED')
        ref = token('place')
        self.db.execute('INSERT INTO refs VALUES(?,?,?,?,?)', (ref,c.subject,c.scope,entity,self.clock()+300))
        return ref

    def _find_report_places(self, query, scope):
        term = normalized(query)
        matches = {}
        rows = self.db.execute("SELECT id,entity,text FROM provenance WHERE evidence_class='USER_REPORT' ORDER BY rowid DESC")
        for row in rows:
            entity = row['entity']
            if entity in matches or term not in normalized(row['text']):
                continue
            try:
                node = self._entity(entity, scope)
            except (MemoryErrorV2, RuntimeErrorA1):
                continue
            matches[entity] = {'entity_uuid':entity, 'name':node['display_name'], 'report_id':row['id']}
        return list(matches.values())

    def _place_tasks(self, c, entity, cursor=None):
        keys=(c.subject,c.scope,entity)
        highwater=self.db.execute('''SELECT COALESCE(MAX(e.seq),0) FROM task_events e JOIN tasks t ON t.id=e.task_id
            WHERE t.subject=? AND t.scope=? AND json_extract(t.data,'$.entity')=?''',keys).fetchone()[0]
        offset=0
        if cursor:
            row=self.db.execute('SELECT * FROM task_cursors WHERE id=?',(cursor,)).fetchone()
            require(row and (row['subject'],row['scope'],row['entity'])==keys
                    and row['expires']>=self.clock() and row['event_highwater']==highwater,'STALE_REFERENCE')
            offset=row['offset']
        rows=self.db.execute('''SELECT data FROM tasks WHERE subject=? AND scope=? AND json_extract(data,'$.entity')=?
            ORDER BY CASE WHEN json_extract(data,'$.template')='inspect_place' THEN 0 ELSE 1 END,rowid DESC LIMIT 6 OFFSET ?''',
            (*keys,offset)).fetchall()
        page=rows[:5]
        next_cursor=None
        if len(rows)>5:
            next_cursor=token('taskcursor')
            self.db.execute('INSERT INTO task_cursors VALUES(?,?,?,?,?,?,?)',
                (next_cursor,*keys,highwater,offset+5,self.clock()+300))
        return {'entity_uuid':entity,'tasks':[self._public_task(json.loads(row['data'])) for row in page],
                'cursor':next_cursor,'tasks_truncated':len(rows)>5}

    def _resolve_ref(self, c, ref):
        row = self.db.execute('SELECT * FROM refs WHERE id=?', (ref,)).fetchone()
        require(row is not None, 'STALE_REFERENCE')
        require(row['subject'] == c.subject and row['scope'] == c.scope, 'NOT_AUTHORIZED')
        require(row['expires'] >= self.clock(), 'STALE_REFERENCE')
        return self._entity(row['entity'], c.scope)['entity_uuid']

    def _task(self, task_id):
        row = self.db.execute('SELECT data FROM tasks WHERE id=?', (task_id,)).fetchone()
        require(row is not None, 'TASK_NOT_FOUND')
        return json.loads(row[0])

    def _owned_task(self, c, task_id):
        task = self._task(task_id)
        require(task['subject'] == c.subject and task['scope'] == c.scope, 'NOT_AUTHORIZED')
        if task.get('entity'):
            self._entity(task['entity'], c.scope)
        return task

    def _move(self, t, event, detail=None):
        """Private transition primitive; callers must establish the event's guards."""
        new = self.transitions.get((t['state'],event))
        require(new is not None, 'INVALID_TRANSITION', t['state']+' / '+event)
        old_revision = t['revision'];t['revision'] += 1;t['state'] = new;t['updated_at_ns']=self._now_ns()
        changed = self.db.execute('UPDATE tasks SET state=?,revision=?,data=? WHERE id=? AND revision=?',
                                  (new,t['revision'],encode(t),t['id'],old_revision)).rowcount
        require(changed == 1, 'REVISION_CONFLICT')
        self.db.execute('INSERT INTO task_events(task_id,revision,event,state,detail,recorded_at_ns) VALUES(?,?,?,?,?,?)',
                        (t['id'],t['revision'],event,new,encode(detail or {}),t['updated_at_ns']))

    def _save(self, t, event='checkpoint'):
        old = t['revision'];t['revision'] += 1;t['updated_at_ns']=self._now_ns()
        require(self.db.execute('UPDATE tasks SET revision=?,data=? WHERE id=? AND revision=?',
                               (t['revision'],encode(t),t['id'],old)).rowcount == 1, 'REVISION_CONFLICT')
        self.db.execute('INSERT INTO task_events(task_id,revision,event,state,detail,recorded_at_ns) VALUES(?,?,?,?,?,?)',
                        (t['id'],t['revision'],event,t['state'],'{}',t['updated_at_ns']))

    def _enqueue(self, c, template, target, **extra):
        require(self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] < self.max_tasks, 'RESOURCE_EXHAUSTED')
        t = {'id':token('task'),'subject':c.subject,'scope':c.scope,'template':template,'target_query':target,
             'mode':self.mode,'state':'QUEUED','revision':1,'entity':None,'choices':{},'result':None,
             'error':None,'action_id':None,'partial_results':[],'cancel_requested':False,
             'created_at_ns':self._now_ns(),'updated_at_ns':self._now_ns(),**extra}
        self.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?)', (t['id'],c.subject,c.scope,t['state'],1,encode(t)))
        self.db.execute('INSERT INTO task_events(task_id,revision,event,state,detail,recorded_at_ns) VALUES(?,?,?,?,?,?)',
                        (t['id'],1,'accepted','QUEUED','{}',t['created_at_ns']))
        return t

    def _public_task(self, t):
        return {'task_id':t['id'],'state':t['state'],'revision':str(t['revision']),'template_id':t['template'],
                'entity_uuid':t['entity'],'mode':t['mode'],'result':t['result'],'error':t['error'],
                'choices':[{'option_id':k,**v} for k,v in t['choices'].items()],
                'partial_effects':len(t['partial_results']),'cancel_requested':t['cancel_requested'],
                'created_at_ns':t['created_at_ns'],'updated_at_ns':t['updated_at_ns'],
                'allowed_actions':(['select','cancel'] if t['state']=='WAITING_SELECTION' else
                                   ['resume','cancel'] if t['state'] in ('WAITING_CAPABILITY','NEEDS_REVALIDATION','RECOVERING') else
                                   ['cancel'] if t['state'] not in TERMINAL else [])}

    def _map_context(self):
        try:
            c = self.provider.read_context()
            identity = {k:c.get(k) for k in ('map_uuid','db_lineage','published_revision','alignment_epoch','graph_revision')}
            if c.get('execution_session') is not None:
                identity['execution_session']=c['execution_session']
            return c, digest(identity)
        except MemoryErrorV2:
            return None, None

    def _memory_call(self, op, args, rid=None):
        request = {'schema_version':2,'memory_space_uuid':self.memory.space,'operation':op,'arguments':args}
        if rid:
            request['request_id'] = rid
        response = self.memory.call(request, {'id':'a1-executor','role':'agent'})
        if not response['ok']:
            raise RuntimeErrorA1(response['error']['code'], response['error'].get('message',''))
        return response

    def _read_place(self, entity, scope, view='latest', cursor=None, context=None):
        n = self._entity(entity,scope)
        history = self._memory_call('query_observations', {'entity_uuid':entity,'limit':5})['data']['items']
        reports = self.db.execute('SELECT * FROM provenance WHERE entity=? ORDER BY rowid DESC', (entity,)).fetchall()
        offset = 0
        if cursor:
            require(view=='history','INVALID_ARGUMENT','history continuation requires view=history')
            row = self.db.execute('SELECT * FROM cursors WHERE id=?', (cursor,)).fetchone()
            require(row and context and row['subject']==context.subject and row['scope']==scope and row['entity']==entity, 'STALE_REFERENCE')
            require(row['expires']>=self.clock() and row['memory_revision']==self.memory.journal.revision and row['provenance_count']==len(reports), 'STALE_REFERENCE')
            offset = row['offset']
        page = reports[offset:offset+(1 if view=='latest' else 5)]
        for row in page:self._verify_report_body(row)
        next_cursor = None
        if context and offset+len(page)<len(reports):
            next_cursor=token('cursor')
            self.db.execute('INSERT INTO cursors VALUES(?,?,?,?,?,?,?,?)',
                (next_cursor,context.subject,scope,entity,self.memory.journal.revision,len(reports),offset+len(page),self.clock()+300))
        try:
            geometry = self._memory_call('resolve_place', {'entity_uuid':entity})['data']
            location = bool(geometry.get('location'))
            geometry = {'status':'BOUND' if location else 'UNBOUND',
                        'navigation_ready':bool(location and geometry.get('navigation_ready') and self.inspector and self.inspector.available),
                        'map_context':{k:geometry['context'].get(k) for k in ('map_uuid','db_lineage','published_revision')}}
        except RuntimeErrorA1 as e:
            geometry={'status':'UNAVAILABLE','reason':e.code,'navigation_ready':False}
        procedures = self._memory_call('read_context', {'entity_uuid':entity})['data']['entries']
        return {'entity_uuid':entity,'name':n['display_name'],'geometry':geometry,
                'reports':[{'report_id':x['id'],'evidence_class':x['evidence_class'],'text':snippet(x['text']),
                            'truncated':len(x['text'].encode())>384,'source_message_ref':x['message_ref'],
                            'source_subject':x['source_subject'],'source_recorded_at_ns':x['source_recorded_at_ns'],
                            'committed_at_ns':x['committed_at_ns']} for x in page],
                'report_count':len(reports),'history_truncated':offset+len(page)<len(reports),'cursor':next_cursor,
                'legacy_observations':[{'event_id':x['event_id'],'evidence_class':'LEGACY_UNVERIFIED',
                                        'note':snippet(x.get('note',''),256),'result':x.get('result'),'asserts_current_fact':False} for x in history],
                'reference_context':[{'kind':x['kind'],'text':snippet(x.get('text','')),
                                      'executable':False,'evidence_class':'LEGACY_UNVERIFIED','untrusted_content':True,'source':x.get('source')} for x in procedures[:3]],
                'asserts_current_fact':False}

    def _preview(self,c,mc,epoch):
        require(self.db.execute('SELECT COUNT(*) FROM map_snapshots').fetchone()[0]<10000,'RESOURCE_EXHAUSTED')
        places=[]
        for row in self._find('',c.scope)[:5]:
            try:
                g=self._memory_call('resolve_place',{'entity_uuid':row['entity_uuid']})['data']
                location=g.get('location')
            except RuntimeErrorA1:location=None
            places.append({'entity_uuid':row['entity_uuid'],'name':row['name'],'location':location})
        if mc:self.provider.assert_context(mc)
        content={'snapshot_id':token('snapshot'),'map_epoch':epoch,'memory_revision':str(self.memory.journal.revision),
                 'map_context':{k:mc.get(k) for k in ('map_uuid','db_lineage','published_revision','alignment_epoch')} if mc else None,
                 'places':places,'scope':'bounded structured preview, not full point cloud','navigation_ready':False}
        self.db.execute('INSERT INTO map_snapshots VALUES(?,?,?,?)',(content['snapshot_id'],c.subject,c.scope,encode(content)))
        return content

    def snapshot(self,c,snapshot_id):
        with self.lock:
            self._auth(c)
            row=self.db.execute('SELECT * FROM map_snapshots WHERE id=?',(snapshot_id,)).fetchone()
            require(row and row['subject']==c.subject and row['scope']==c.scope,'NOT_AUTHORIZED')
            return json.loads(row['content'])

    def report(self,c,report_id):
        """Trusted application detail view; full original text is not forced into model context."""
        with self.lock:
            self._auth(c)
            row=self.db.execute('SELECT * FROM provenance WHERE id=?',(report_id,)).fetchone()
            require(row is not None,'NOT_FOUND');self._entity(row['entity'],c.scope)
            self._verify_report_body(row)
            return {'report_id':row['id'],'entity_uuid':row['entity'],'text':row['text'],
                    'evidence_class':row['evidence_class'],'source_subject':row['source_subject'],
                    'source_recorded_at_ns':row['source_recorded_at_ns'],'committed_at_ns':row['committed_at_ns'],
                    'receipt':json.loads(row['receipt'])}

    def _verify_report_body(self,row):
        n=self.memory.entity(row['storage_entity_uuid'])
        p=self.memory.journal.path(n['_path']+'/notes.md')
        receipt=json.loads(row['receipt'])
        require(p.is_file() and file_sha(p)==receipt['data']['sha256'],'RECOVERY_REQUIRED','report body missing or changed')
        try:body=json.loads(p.read_text(encoding='utf-8'))
        except (ValueError,UnicodeDecodeError):raise RuntimeErrorA1('RECOVERY_REQUIRED','invalid committed report body')
        expected={'report_id':row['id'],'task_id':row['task_id'],'entity':row['entity'],
                  'evidence_class':row['evidence_class'],'message_ref':row['message_ref'],'text':row['text'],
                  'source_subject':row['source_subject'],'source_recorded_at_ns':row['source_recorded_at_ns'],
                  'storage_entity_uuid':row['storage_entity_uuid']}
        require(all(body.get(k)==v for k,v in expected.items()),'RECOVERY_REQUIRED','provenance projection differs from M0 report body')

    def _response(self, status, data=None, error=None):
        return {'api_version':'0.1.1','status':status,'data':data,'error':error,
                'allowed_actions':data.get('allowed_actions',[]) if isinstance(data,dict) else [],'trace_id':token('trace')}

    def invoke(self, action, c, request_id=None, expected_revision=None, selection_receipt=None):
        with self.lock:
            try:
                self._auth(c)
                turn=self.contexts[c.session_id];require(turn['calls']<8,'RESOURCE_EXHAUSTED','begin a new authenticated turn')
                turn['calls']+=1
                if isinstance(action,str):
                    require(len(action.encode())<=8192,'INVALID_ARGUMENT')
                    def unique(pairs):
                        out={}
                        for k,v in pairs:
                            require(k not in out,'INVALID_ARGUMENT','duplicate JSON key');out[k]=v
                        return out
                    action=json.loads(action,object_pairs_hook=unique,parse_constant=lambda x:(_ for _ in ()).throw(ValueError(x)))
                require(len(encode(action).encode())<=8192,'INVALID_ARGUMENT')
                require(self.validator.is_valid(action),'INVALID_ARGUMENT','action does not match the seven-tool schema')
                name,args=action['name'],copy.deepcopy(action['arguments'])
                if 'query' in args:require(normalized(args['query']),'INVALID_ARGUMENT')
                if 'target_query' in args:require(normalized(args['target_query']),'INVALID_ARGUMENT')
                write=name in WRITES;self._auth(c,write)
                if write:
                    require(request_id is not None,'INVALID_ARGUMENT','application request ID required')
                    request_id=str(uuid.UUID(request_id))
                    fingerprint=digest(action)
                    row=self.db.execute('SELECT * FROM request_results WHERE subject=? AND scope=? AND request_id=?',(c.subject,c.scope,request_id)).fetchone()
                    if row:
                        require(row['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
                        return json.loads(row['response'])
                with self.db:
                    if name=='get_system_context':
                        mc,epoch=self._map_context()
                        result=self._response('COMPLETED',{'mode':self.mode,'memory_space':self.memory.space,
                            'memory_revision':str(self.memory.journal.revision),'map_status':'AVAILABLE' if mc else 'UNAVAILABLE',
                            'map_epoch':epoch,'localization_valid':bool(mc and mc.get('localization_valid')),
                            'navigation_ready':False,'map_preview':self._preview(c,mc,epoch) if args.get('include_map_preview') else None,
                            'preview_status':'STRUCTURED_PREVIEW' if args.get('include_map_preview') else 'NOT_REQUESTED',
                            'capabilities':{'memory_read':True,'memory_write':c.write,'real_inspection':False,
                                            'simulated_inspection':self.mode=='SIMULATION' and self.inspector is not None},
                            'active_tasks':[{'task_id':x['id'],'state':x['state']} for x in self.db.execute("SELECT id,state FROM tasks WHERE subject=? AND scope=? AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED') ORDER BY rowid DESC LIMIT 3",(c.subject,c.scope))]})
                    elif name=='find_places':
                        by_report = args.get('search_by') == 'report'
                        found = self._find_report_places(args['query'], c.scope) if by_report else self._find(args['query'], c.scope)
                        items=found[:args.get('limit',5)]
                        result=self._response('COMPLETED',{'items':[{'place_ref':self._ref(c,x['entity_uuid']),'name':x['name'],'entity_uuid':x['entity_uuid'],
                            **({'report_id':x['report_id']} if by_report else {})} for x in items],
                            'ambiguous':len(found)>1,'total':len(found),'truncated':len(found)>len(items)})
                    elif name=='read_place':
                        entity = self._resolve_ref(c, args['place_ref'])
                        view = args.get('view', 'latest')
                        require(('report_id' in args) == (view == 'report') and ('cursor' not in args or view in ('history','tasks')), 'INVALID_ARGUMENT')
                        if view == 'report':
                            row = self.db.execute('SELECT 1 FROM provenance WHERE id=? AND entity=?', (args['report_id'], entity)).fetchone()
                            require(row is not None, 'NOT_FOUND')
                            data = self.report(c, args['report_id'])
                        elif view == 'tasks':
                            data = self._place_tasks(c, entity, args.get('cursor'))
                        else:
                            data = self._read_place(entity, c.scope, view, args.get('cursor'), c)
                        result = self._response('COMPLETED', data)
                    elif name=='start_task':
                        template, target = args['template_id'], args['target_query']
                        bound = {}
                        if template != 'register_place' and PLACE_REFERENCE.fullmatch(target):
                            entity = self._resolve_ref(c, target)
                            target = self._entity(entity, c.scope)['display_name']
                            bound = {'entity':entity, 'target_from_reference':True}
                        task=self._enqueue(c,template,target,compare_with=args.get('compare_with','none'),**bound)
                        result=self._response('ACCEPTED',self._public_task(task))
                    elif name=='get_task':
                        result=self._response('COMPLETED',self._public_task(self._owned_task(c,args['task_id'])))
                    elif name=='respond_to_task':
                        task=self._owned_task(c,args['task_id'])
                        require(expected_revision is not None and int(expected_revision)==task['revision'],'REVISION_CONFLICT')
                        act=args['action']
                        if act=='select':
                            row=self.db.execute('SELECT * FROM selections WHERE id=?',(selection_receipt,)).fetchone()
                            require(row and not row['used'] and row['subject']==c.subject and row['scope']==c.scope and row['task_id']==task['id'] and row['revision']==task['revision'] and row['option_id']==args['option_id'],'NOT_AUTHORIZED')
                            require(task['state']=='WAITING_SELECTION' and args['option_id'] in task['choices'],'STALE_REFERENCE')
                            task['entity']=task['choices'][args['option_id']]['entity_uuid'];self._entity(task['entity'],c.scope);task['choices']={}
                            self.db.execute('UPDATE selections SET used=1 WHERE id=?',(selection_receipt,));self._move(task,'validated_selection')
                        elif act=='cancel':
                            if task['state'] not in TERMINAL:
                                task['cancel_requested']=True
                                if task['state'] in ('COMMITTING','RECOVERING','CANCELLING'):self._save(task,'cancel_intent')
                                else:self._move(task,'authorized_cancel')
                        else:
                            require(task['state'] in ('WAITING_CAPABILITY','NEEDS_REVALIDATION','RECOVERING'),'INVALID_TRANSITION')
                            if task['state']=='WAITING_CAPABILITY':self._move(task,'capability_restored')
                            elif task['state']=='NEEDS_REVALIDATION':self._move(task,'revalidation_requested')
                            else:task['error']=None;self._save(task,'resume_requested')
                            # RECOVERING is reconciled by the worker, never forced by the model.
                        result=self._response('ACCEPTED' if task['state'] not in TERMINAL else 'COMPLETED',self._public_task(task))
                    else:  # record_user_report
                        entity=self._resolve_ref(c,args['place_ref'])
                        msg=self.db.execute('SELECT * FROM messages WHERE id=?',(args['message_ref'],)).fetchone()
                        require(msg and msg['session']==c.session_id and msg['subject']==c.subject and msg['scope']==c.scope and msg['recordable'] and msg['expires']>=self.clock(),'EVIDENCE_REQUIRED')
                        prior=self.db.execute('SELECT task_id FROM report_intents WHERE entity=? AND message_ref=?',(entity,msg['id'])).fetchone()
                        if prior:task=self._owned_task(c,prior['task_id'])
                        else:
                            task=self._enqueue(c,'record_user_report',self.memory.entity(entity)['display_name'],entity=entity,
                                message_ref=msg['id'],report_text=msg['text'],source_recorded_at_ns=msg['recorded_at_ns'],evidence_class='USER_REPORT')
                            self.db.execute('INSERT INTO report_intents VALUES(?,?,?)',(entity,msg['id'],task['id']))
                        result=self._response('COMMITTED' if task['state']=='SUCCEEDED' else 'COMPLETED' if task['state'] in TERMINAL else 'ACCEPTED',self._public_task(task))
                    require(len(encode(result).encode())<=8192,'RESOURCE_EXHAUSTED','bounded tool response exceeded')
                    if write:self.db.execute('INSERT INTO request_results VALUES(?,?,?,?,?)',(c.subject,c.scope,request_id,fingerprint,encode(result)))
                self.fault('after_gateway_commit')
                return result
            except (RuntimeErrorA1,MemoryErrorV2) as e:
                return self._response('REJECTED',error={'code':e.code,'message':str(e)})
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                return self._response('REJECTED',error={'code':'INVALID_ARGUMENT','message':'invalid action or application envelope'})

    def task(self, task_id):
        """Trusted application/worker inspection. Model access must use invoke/get_task."""
        with self.lock:return self._task(task_id)

    def events(self, task_id):
        return [dict(x) for x in self.db.execute('SELECT * FROM task_events WHERE task_id=? ORDER BY revision',(task_id,))]

    def _prepare_memory(self,t,op,args,evidence=None):
        rid=str(uuid.uuid4());t['memory_request_id']=rid
        self.db.execute('INSERT INTO outbox VALUES(?,?,?,?,?,NULL)',(rid,t['id'],'MEMORY','PREPARED',encode({'operation':op,'arguments':args,'evidence':evidence})))
        if t['state']=='RUNNING':self._move(t,'all_steps_evidenced')
        else:
            require(t['state']=='COMMITTING','INVALID_TRANSITION');self._save(t,'memory_effect_prepared')

    def _finish_report(self,t,text,klass,message_ref=None):
        report_id=token('report')
        # A separate M0 child per report avoids the per-note ceiling for lifetime history.
        evidence={'report_id':report_id,'entity':t['entity'],'evidence_class':klass,'message_ref':message_ref,'text':text,
                  'source_subject':t['subject'] if klass=='USER_REPORT' else self.inspection_source,
                  'source_recorded_at_ns':t.get('source_recorded_at_ns',self._now_ns()),'task_id':t['id'],'requested_by':t['subject']}
        self._prepare_memory(t,'create_entity',{'slug':'r-'+report_id[7:],'kind':'report','display_name':'Report '+report_id[7:15],'parent_uuid':t['entity']},
            evidence)

    def _receipt(self,t):
        return self.inspector.query(t['action_id']) if self.inspector else None

    def _invalidate_action(self,t,event):
        t['error']='MAP_VERSION_MISMATCH' if event=='map_changed' else 'CAPABILITY_UNAVAILABLE'
        if t['action_id']:
            action=self.db.execute('SELECT state FROM actions WHERE id=?',(t['action_id'],)).fetchone()
            receipt={'action_id':t['action_id'],'state':'NOT_FOUND','basis':'never dispatched'} if action and action[0]=='PREPARED' else self.inspector.cancel(t['action_id']) if self.inspector else None
            if receipt is None:
                t['recovery_from']='RUNNING';t['invalidate_event']=event;t['error']='EFFECT_UNKNOWN';self._move(t,'restart_or_unknown_effect');return
            t['partial_results'].append(receipt)
            self.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?',(receipt['state'],encode(receipt),t['action_id']))
            self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('RECONCILED',encode(receipt),t['action_id']))
            t['action_id']=None
        self._move(t,event)

    def tick(self, task_id):
        """One deterministic worker step. External effects occur only from persisted outbox entries."""
        with self.lock:
            require(not self.failed,'RECOVERY_REQUIRED')
            t=self._task(task_id)
            if t['state'] in TERMINAL:return self._public_task(t)
            outbox_before=self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]
            try:
                with self.db:
                    state=t['state']
                    if state=='QUEUED':self._move(t,'dispatch')
                    elif state=='RESOLVING':
                        if t['template']=='record_user_report' or t.get('target_from_reference'):
                            self._entity(t['entity'],t['scope']);self._move(t,'unique_target')
                        elif t['template']=='register_place':
                            conflict=self._find(t['target_query'],t['scope'],exact=True)
                            reservation=self.db.execute('SELECT task_id FROM names WHERE scope=? AND name=?',(t['scope'],normalized(t['target_query']))).fetchone()
                            if conflict or reservation and reservation[0]!=t['id']:
                                t['error']='NAME_CONFLICT';self._move(t,'target_name_conflict')
                            else:
                                self.db.execute('INSERT OR IGNORE INTO names VALUES(?,?,?)',(t['scope'],normalized(t['target_query']),t['id']));self._move(t,'new_entity_allowed')
                        else:
                            found=self._find(t['target_query'],t['scope'])
                            if not found:t['error']='PLACE_NOT_FOUND';self._move(t,'target_missing')
                            elif len(found)==1 and not found[0]['requires_selection']:t['entity']=found[0]['entity_uuid'];self._move(t,'unique_target')
                            else:
                                t['choices']={token('option'):{'entity_uuid':x['entity_uuid'],'name':x['name'],'path':x['path']} for x in found[:5]}
                                self._move(t,'ambiguous_target')
                    elif state=='VALIDATING':
                        t['error']=None
                        if t['entity']:self._entity(t['entity'],t['scope'])
                        if t['template']!='inspect_place':self._move(t,'requirements_met')
                        elif self.mode!='SIMULATION' or self.inspector is None:
                            t['error']='CAPABILITY_UNAVAILABLE';self._move(t,'unsupported_capability')
                        else:
                            mc,epoch=self._map_context()
                            if not self.inspector.available or not mc or not mc.get('localization_valid'):
                                t['error']='LOCALIZATION_UNAVAILABLE' if not mc or not mc.get('localization_valid') else 'CAPABILITY_UNAVAILABLE';self._move(t,'temporarily_unavailable')
                            else:
                                try:location=self._memory_call('resolve_place',{'entity_uuid':t['entity']})['data']
                                except RuntimeErrorA1 as e:
                                    t['error']=e.code;self._move(t,'stale_map_context');location=None
                                if location is not None:
                                    if not location.get('navigation_ready') or not location.get('location'):
                                        t['error']='LOCALIZATION_UNAVAILABLE';self._move(t,'temporarily_unavailable')
                                    else:t['map_epoch']=epoch;t['geometry_context']=mc;t['target_pose']=location['location'];self._move(t,'requirements_met')
                    elif state=='RUNNING':
                        pending=self.db.execute("SELECT task_id FROM outbox WHERE kind='MEMORY' AND state='PREPARED' ORDER BY rowid LIMIT 1").fetchone()
                        if pending and pending[0]!=t['id']:
                            pass  # Serialize M0 sagas, including across a crash, to preserve optimistic note hashes.
                        elif t['template']=='register_place':
                            self._prepare_memory(t,'create_entity',{'slug':'p-'+t['id'][5:],'kind':'place','display_name':t['target_query'],'parent_uuid':t['scope'] or None})
                        elif t['template']=='record_user_report':self._finish_report(t,t['report_text'],'USER_REPORT',t['message_ref'])
                        elif t['template']=='review_place_history':
                            t['pending_result']=self._read_place(t['entity'],t['scope'],'history')
                            if t.get('compare_with')=='last_observation':
                                reports=self.db.execute("SELECT id,text FROM provenance WHERE entity=? AND evidence_class='USER_REPORT' ORDER BY rowid DESC LIMIT 2",(t['entity'],)).fetchall()
                                t['pending_result']['comparison']={'status':'INSUFFICIENT_VERIFIED_OBSERVATIONS','asserts_physical_change':False,
                                    'user_report_literal_comparison':{'report_ids':[r['id'] for r in reports],'text_equal':reports[0]['text']==reports[1]['text'],'kind':'LITERAL_TEXT_ONLY'} if len(reports)==2 else None}
                            self._move(t,'all_steps_evidenced')
                        else:
                            mc,epoch=self._map_context()
                            if not mc or not mc.get('localization_valid') or not self.inspector.available:self._invalidate_action(t,'capability_lost')
                            elif epoch!=t['map_epoch']:self._invalidate_action(t,'map_changed')
                            elif not t['action_id']:
                                aid=token('action');t['action_id']=aid
                                payload={'entity_uuid':t['entity'],'target_pose':t['target_pose'],'map_epoch':epoch,'execution_mode':'SIMULATION'}
                                self.provider.assert_context(t['geometry_context'])
                                self.db.execute('INSERT INTO actions VALUES(?,?,?,?,NULL)',(aid,t['id'],'PREPARED',encode(payload)))
                                self.db.execute('INSERT INTO outbox VALUES(?,?,?,?,?,NULL)',(aid,t['id'],'SIMULATED_ACTION','PREPARED',encode(payload)))
                                self._save(t,'action_prepared')
                            else:
                                action=self.db.execute('SELECT * FROM actions WHERE id=?',(t['action_id'],)).fetchone()
                                if action['state']=='PREPARED':
                                    self.db.execute('UPDATE actions SET state=? WHERE id=?',('SENDING',action['id']))
                                    self.db.execute('UPDATE outbox SET state=? WHERE id=?',('SENDING',action['id']))
                                    self._save(t,'dispatch_intent')
                                else:
                                    receipt=self._receipt(t)
                                    if receipt is None:
                                        t['error']='EFFECT_UNKNOWN';t['recovery_from']='RUNNING';self._move(t,'restart_or_unknown_effect')
                                    elif receipt['state']=='NOT_FOUND':
                                        require(self.inspector.idempotent,'EFFECT_UNKNOWN');self._save(t,'dispatch_reconciled_absent')
                                    elif receipt['state']=='SUCCEEDED':
                                        require(receipt['evidence_class']==self.inspection_evidence,'EVIDENCE_REQUIRED')
                                        t['partial_results'].append(receipt)
                                        self.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?',('SUCCEEDED',encode(receipt),t['action_id']))
                                        self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('ACKNOWLEDGED',encode(receipt),t['action_id']))
                                        self._finish_report(t,receipt['result']['text'],self.inspection_evidence)
                                    elif receipt['state']=='CANCELLED':
                                        t['error']='ACTION_CANCELLED';self._move(t,'confirmed_failure')
                    elif state=='COMMITTING':
                        if not t.get('memory_request_id'):
                            t['result']=t['pending_result'];self._move(t,'commit_receipts_saved')
                    elif state=='CANCELLING':self._cancel_step(t)
                    elif state=='RECOVERING':self._recover_step(t)
                    # Waiting states remain stable until a validated resume/selection.
                # External calls are intentionally outside the SQLite state transaction.
                t=self._task(task_id)
                if self.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]>outbox_before:self.fault('after_outbox_persisted')
                if t['state']=='COMMITTING' and t.get('memory_request_id'):self._commit_memory(t)
                elif t['state']=='RUNNING' and t['action_id']:
                    action=self.db.execute('SELECT * FROM actions WHERE id=?',(t['action_id'],)).fetchone()
                    if action['state']=='SENDING':
                        mc,epoch=self._map_context()
                        if mc and mc.get('localization_valid') and epoch==t['map_epoch'] and self.inspector.available:
                            receipt=self.inspector.query(action['id'])
                            if receipt is not None and receipt['state']=='NOT_FOUND':
                                self.inspector.submit(action['id'],json.loads(action['payload']))
                                self.fault('after_action_dispatch')
                return self._public_task(self._task(task_id))
            except (RuntimeErrorA1,MemoryErrorV2) as e:
                with self.db:
                    current=self._task(task_id)
                    current['error']=e.code
                    if current['state']!='RECOVERING' and current['state'] not in TERMINAL:
                        current['recovery_from']=current['state'];self._move(current,'restart_or_unknown_effect')
                    else:self._save(current,'worker_error')
                return self._public_task(self._task(task_id))
            except BaseException:
                # A failed worker must be reopened and reconciled, never blindly retried in-place.
                self.failed=True
                raise

    def _commit_memory(self,t):
        row=self.db.execute('SELECT * FROM outbox WHERE id=?',(t['memory_request_id'],)).fetchone()
        job=json.loads(row['request'])
        try:receipt=self._memory_call(job['operation'],job['arguments'],row['id'])
        except RuntimeErrorA1 as e:
            with self.db:
                t['error']=e.code;t['recovery_from']='COMMITTING';self._move(t,'restart_or_unknown_effect')
            return
        self.fault('after_memory_commit')
        if job['operation']=='write_notes':self.fault('after_report_body_commit')
        with self.db:
            t=self._task(t['id'])
            if job['operation']=='create_entity' and job.get('evidence'):
                evidence=job['evidence'];evidence['storage_entity_uuid']=receipt['data']['entity_uuid']
                self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('COMMITTED',encode(receipt),row['id']))
                rid=str(uuid.uuid4());t['memory_request_id']=rid
                request={'operation':'write_notes','arguments':{'entity_uuid':evidence['storage_entity_uuid'],
                    'expected_note_hash':__import__('hashlib').sha256(b'').hexdigest(),'mode':'replace','text':encode(evidence)+'\n'},'evidence':evidence}
                self.db.execute('INSERT INTO outbox VALUES(?,?,?,?,?,NULL)',(rid,t['id'],'MEMORY','PREPARED',encode(request)))
                self._save(t,'report_entity_created');return
            if job['operation']=='create_entity':
                t['entity']=receipt['data']['entity_uuid'];t['result']={'entity_uuid':t['entity'],'geometry_status':'UNBOUND','memory_receipt':receipt['operation_id']}
            else:
                e=job['evidence']
                self.db.execute('INSERT OR IGNORE INTO provenance VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (e['report_id'],t['id'],e['entity'],e['evidence_class'],e['message_ref'],e['text'],encode(receipt),e['source_subject'],e['source_recorded_at_ns'],self._now_ns(),e['storage_entity_uuid']))
                t['result']={'report_id':e['report_id'],'evidence_class':e['evidence_class'],
                             'memory_receipt':receipt['operation_id'],'asserts_current_fact':False,'navigation_ready':False}
            self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('COMMITTED',encode(receipt),row['id']))
            t['error']=None;self._move(t,'commit_receipts_saved')

    def _cancel_step(self,t):
        if t['action_id']:
            action=self.db.execute('SELECT state FROM actions WHERE id=?',(t['action_id'],)).fetchone()
            receipt={'action_id':t['action_id'],'state':'NOT_FOUND','basis':'never dispatched'} if action and action[0]=='PREPARED' else self.inspector.cancel(t['action_id']) if self.inspector else None
            if receipt is None:
                t['error']='EFFECT_UNKNOWN';t['recovery_from']='CANCELLING';self._move(t,'restart_or_unknown_effect');return
            t['partial_results'].append(receipt)
            self.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?',(receipt['state'],encode(receipt),t['action_id']))
            self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('RECONCILED',encode(receipt),t['action_id']))
            if receipt['state']=='SUCCEEDED':
                # The complete simulated template succeeded before cancellation.
                self._move(t,'completion_preceded_cancel')
                self._finish_report(t,receipt['result']['text'],self.inspection_evidence);return
            self.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?',(receipt['state'],encode(receipt),t['action_id']))
            self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('RECONCILED',encode(receipt),t['action_id']))
        self.db.execute('DELETE FROM names WHERE task_id=?',(t['id'],));self._move(t,'cancel_verified')

    def _recover_step(self,t):
        if t.get('error') in ('QUOTA_EXCEEDED','ATTACHMENT_TOO_LARGE','REVISION_CONFLICT','NOT_AUTHORIZED','NOT_FOUND','LIMIT_EXCEEDED','RESOURCE_EXHAUSTED'):
            return  # A trusted resume can request a fresh check; no automatic busy retry.
        if t.get('memory_request_id') or t.get('pending_result'):
            self._move(t,'reconciled_commit');return
        if t['action_id']:
            receipt=self._receipt(t)
            if receipt is None:return
            t['error']=None
            if t.get('invalidate_event'):
                event=t.pop('invalidate_event');self._move(t,'reconciled_inflight');self._invalidate_action(t,event);return
            if t['cancel_requested'] or t.get('recovery_from')=='CANCELLING':self._move(t,'reconciled_cancel');return
            if receipt['state']=='NOT_FOUND':
                require(self.inspector.idempotent,'EFFECT_UNKNOWN')
                self.db.execute('UPDATE actions SET state=? WHERE id=?',('PREPARED',t['action_id']))
            self._move(t,'reconciled_inflight');return
        if t.get('choices'):self._move(t,'reconciled_selection')
        elif t['cancel_requested']:self._move(t,'reconciled_cancel')
        elif t.get('recovery_from') in ('QUEUED','RESOLVING'):self._move(t,'reconciled_resolution')
        elif t['template']=='register_place' or t.get('entity'):self._move(t,'reconciled_before_execution')
        else:
            self._move(t,'reconciled_resolution')

    def run_until_wait(self,task_id,max_steps=20):
        for _ in range(max_steps):
            before=self._task(task_id)
            if before['state'] in TERMINAL or before['state'] in ('WAITING_SELECTION','WAITING_CAPABILITY','NEEDS_REVALIDATION'):break
            self.tick(task_id)
            after=self._task(task_id)
            if after['revision']==before['revision']:break
        return self._public_task(self._task(task_id))
