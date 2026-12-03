"""Local COW publication with durable barrier, atomic pointer and fenced operations.

Linux/WSL only. Existing business engines remain unchanged. Physical effects are
represented solely by the explicit persistent TEST_FIXTURE inspector.
"""
import contextlib,copy,fcntl,json,os,shutil,sqlite3,uuid
from pathlib import Path
from agent_runtime import Runtime,SimulatedInspector
from agent_runtime.runtime import TERMINAL
from agent_runtime.common import require,encode,digest,RuntimeErrorA1
from agent_runtime.storage_paths import StoragePaths
from memory_v2.persistence import atomic
from memory_v2.errors import MemoryErrorV2
from memory_v2.geometry import fixture_provider,pose
from multisession.database import correspondences,file_hash
from multisession.maintenance import MaintenanceMemoryService
from agent_lifecycle.bridge import load_provider


def load(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def save(p,v):atomic(Path(p),encode(v).encode())


def provider_for(spec,storage_root=None):
    if spec['kind']=='recorded':return load_provider(spec['manifest'],StoragePaths(storage_root or spec['manifest']))
    require(spec['kind']=='TEST_FIXTURE','INVALID_ARGUMENT')
    p=fixture_provider();v=str(spec['version'])
    p.context.update(graph_revision=v,published_revision=v,alignment_epoch=v)
    p.nodes['101']['pose']=pose((10*(int(v)-1),0,0))
    return p


def clone_closed(source,dest):
    """Copy an idle, checkpointed Runtime; no live/WAL database file copying."""
    source=Path(source);dest=Path(dest);require(not dest.exists(),'NAME_CONFLICT')
    require(not any(p.stat().st_size for p in source.glob('*-wal')),'RECOVERY_REQUIRED','source WAL must be checkpointed')
    for p in source.rglob('*'):require(not p.is_symlink(),'INVALID_ARGUMENT','symlink source')
    def skip(folder,names):return [n for n in names if n.endswith(('-wal','-shm','.sqlite')) or n in ('writer.lock','VALIDATED.json')]
    shutil.copytree(source,dest,ignore=skip)
    for db in source.rglob('*.sqlite'):
        target=dest/db.relative_to(source);target.parent.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(db.resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as src,sqlite3.connect(target) as dst:src.backup(dst)


class Coordinator:
    def __init__(self,root):
        self.root=Path(root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(self.root/'publication.sqlite'),timeout=10)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY CHECK(id=1),phase TEXT,transaction_json TEXT);
          CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,phase TEXT,detail TEXT);
          CREATE TABLE IF NOT EXISTS tool_audit(seq INTEGER PRIMARY KEY,intent TEXT,name TEXT,args TEXT,response TEXT);''')
    def close(self):self.db.close()
    @contextlib.contextmanager
    def lock(self,owner=False,exclusive=False,nonblocking=False):
        with (self.root/('owner.lock' if owner else 'gate.lock')).open('a+b') as f:
            try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB if nonblocking else fcntl.LOCK_EX if exclusive or owner else fcntl.LOCK_SH)
            except BlockingIOError:raise RuntimeErrorA1('PUBLISHER_BUSY')
            try:yield
            finally:fcntl.flock(f,fcntl.LOCK_UN)
    def _phase(self):
        row=self.db.execute('SELECT phase,transaction_json FROM control WHERE id=1').fetchone()
        require(row is not None,'RECOVERY_REQUIRED');return row[0],load_json(row[1])
    def _set(self,phase,txn):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO control VALUES(1,?,?)',(phase,encode(txn)))
            self.db.execute('INSERT INTO events(phase,detail) VALUES(?,?)',(phase,encode(txn)))
    def pointer(self):return load(self.root/'CURRENT.json')
    def directory(self,pointer=None):
        p=pointer or self.pointer();name=p['generation']
        require(name.startswith('g-') and '/' not in name and '\\' not in name,'RECOVERY_REQUIRED')
        return self.root/'generations'/name
    def initialize(self,seed,spec):
        with self.lock(owner=True,nonblocking=True),self.lock(exclusive=True):
            require(not (self.root/'CURRENT.json').exists(),'NAME_CONFLICT')
            descriptor={'generation':'g-'+uuid.uuid4().hex,'revision':1,'map':spec}
            folder=self.directory(descriptor);folder.parent.mkdir(exist_ok=True);clone_closed(seed,folder)
            save(folder/'bundle.json',descriptor);save(self.root/'CURRENT.json',descriptor);self._set('ACTIVE',None)
            return descriptor
    def status(self):
        with self.lock():
            phase,txn=self._phase();p=self.pointer()
            visible=p if phase=='ACTIVE' else txn['previous']
            return {'phase':phase,'business_ready':phase=='ACTIVE','published':visible,
                    'pending_revision':txn['candidate']['revision'] if txn else None,
                    'last_reason':txn.get('reason') if txn else None}
    @contextlib.contextmanager
    def lease(self,expected=None):
        with self.lock():
            phase,_=self._phase();require(phase=='ACTIVE','PUBLICATION_IN_PROGRESS')
            p=self.pointer();require(expected is None or expected==p['generation'],'STALE_GENERATION')
            require(load(self.directory(p)/'bundle.json')==p,'RECOVERY_REQUIRED')
            yield p,self.directory(p)
    def runtime(self,p,folder,receipts=True):
        provider=provider_for(p['map'],self.root);sim=SimulatedInspector(self.root/'external.sqlite') if p['map']['kind']=='TEST_FIXTURE' else None
        if sim:sim.receipts_visible=receipts
        try:r=Runtime(folder,provider=provider,mode='SIMULATION' if sim else 'OFFLINE',inspector=sim)
        except BaseException:
            if sim:sim.close()
            raise
        return r,sim
    def _quiesce(self,txn,receipts):
        r,sim=self.runtime(txn['previous'],self.directory(txn['previous']),receipts)
        target=provider_for(txn['candidate']['map'],self.root);old_provider=r.provider;checks=[]
        try:
            tasks=[json.loads(x[0]) for x in r.db.execute('SELECT data FROM tasks')]
            for task in tasks:
                if task['state'] in TERMINAL:continue
                r.provider=old_provider;r.memory.provider=old_provider
                tid=task['id']
                # A completion racing with cancellation is preserved for explicit
                # review, never converted into a fictional cancellation/repeat.
                if any(x.get('state')=='SUCCEEDED' for x in task['partial_results']) and not task.get('memory_request_id'):
                    return False,'WAITING_REVIEW',checks
                if task['template']!='inspect_place' or task.get('memory_request_id'):
                    t=r.run_until_wait(tid)
                    if t['state'] not in TERMINAL and t['state']!='WAITING_SELECTION':return False,'WAITING_TASK',checks
                    checks.append({'task_id':tid,'state':t['state'],'drained':True});continue
                aid=task.get('action_id')
                if not aid:
                    checks.append({'task_id':tid,'state':task['state'],'dispatched':False});continue
                receipt=sim.query(aid) if sim else None
                if receipt is None:return False,'WAITING_RECEIPTS',checks
                if receipt['state']=='SUCCEEDED':
                    t=r.run_until_wait(tid)
                    if t['state']!='SUCCEEDED':return False,'WAITING_REVIEW',checks
                else:
                    r.provider=target;r.memory.provider=target
                    t=r.run_until_wait(tid);receipt=sim.query(aid)
                    if receipt is None:return False,'WAITING_RECEIPTS',checks
                    if receipt['state'] not in ('CANCELLED','NOT_FOUND'):return False,'WAITING_REVIEW',checks
                    require(t['state'] in ('NEEDS_REVALIDATION','WAITING_CAPABILITY'),'RECOVERY_REQUIRED')
                checks.append({'task_id':tid,'old_action_id':aid,'receipt':receipt,'state':t['state']})
            return True,None,checks
        finally:r.close();sim.close() if sim else None
    def _maintain(self,txn,fault):
        dest=self.directory(txn['candidate']);spec=txn['candidate']['map'];p=provider_for(spec,self.root)
        m=MaintenanceMemoryService(dest/'memory',p);evidence=[]
        try:
            if spec['kind']=='recorded':
                storage=StoragePaths(self.root);filename=storage.resolve(spec['manifest']);manifest=load(filename)
                index_path=storage.resolve(manifest['index'],relative_to=filename.parent);new=load(index_path)
                old_indexes={load(path)['sha256']:load(path) for path in index_path.parent.glob('*.json')}
                for i,b in enumerate(list(m.anchors.values())):
                    old=old_indexes[b['db_lineage']];mapping=correspondences(old,new)
                    e={**mapping['rows'][str(b['reference_node_id'])],
                       'old_database_sha256':old['sha256'],'new_database_sha256':new['sha256']}
                    rid=str(uuid.uuid5(uuid.UUID(txn['id']),b['entity_uuid']));rev=b['binding_revision']
                    if e['status']=='MATCHED':
                        e.update(evidence_id=digest(e),source_kind='recorded_maintenance',verified=True,
                          old_db_lineage=old['sha256'],new_db_lineage=new['sha256'],new_graph_revision=p.context['graph_revision'],
                          T_new_reference_old_reference=pose())
                        p.register_migration(e);m.migrate_binding(b['entity_uuid'],e,rid,rev)
                    else:m.mark_unresolved(b['entity_uuid'],e,rid,rev)
                    evidence.append(e)
                    if i==0:fault('after_first_anchor')
            else:fault('after_first_anchor')
            save(dest/'maintenance.json',{'evidence':evidence,'map':spec})
        finally:m.close()
    def _validate(self,txn):
        source=self.directory(txn['previous']);dest=self.directory(txn['candidate'])
        before={p.relative_to(source/'memory').as_posix():file_hash(p) for p in (source/'memory/places').rglob('*') if p.is_file()}
        require(all(file_hash(dest/'memory'/p)==h for p,h in before.items()),'CONTENT_CHANGED')
        for name in ('tasks.sqlite','runtime.identity.json'):require(file_hash(source/name)==file_hash(dest/name) if name.endswith('.json') else self._db_equal(source/name,dest/name),'TASK_IDENTITY_CHANGED')
        provider=provider_for(txn['candidate']['map'],self.root)
        memory=MaintenanceMemoryService(dest/'memory',provider)
        try:
            context=provider.read_context()
            for binding in memory.anchors.values():
                if binding['state']=='RETIRED':continue
                if binding['state'] in ('BOUND','REBOUND'):
                    resolved=memory.call({'schema_version':2,'memory_space_uuid':memory.space,'operation':'resolve_place',
                        'arguments':{'entity_uuid':binding['entity_uuid']}},{'id':'publication-validator','role':'human'})
                    require(resolved['ok'],'CANDIDATE_NOT_RECONCILED','bound anchor cannot resolve in target graph')
                else:
                    e=binding.get('maintenance_evidence',{})
                    require(binding['state'] in ('ORPHAN','NEEDS_REVIEW') and e.get('new_database_sha256')==context.get('source_db_sha256')
                            and e.get('status') in ('MISSING','AMBIGUOUS'),'CANDIDATE_NOT_RECONCILED','missing target-specific unresolved evidence')
        finally:memory.close()
        files={p.relative_to(dest).as_posix():file_hash(p) for p in dest.rglob('*') if p.is_file() and p.name not in ('writer.lock','VALIDATED.json')}
        save(dest/'VALIDATED.json',{'descriptor':txn['candidate'],'files':files,'business_files':len(before)})
    def _db_equal(self,a,b):
        def rows(path):
            with sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as db:
                return {t:[list(x) for x in db.execute('SELECT * FROM '+t+' ORDER BY rowid')] for t in ['tasks','task_events','outbox','provenance','actions','request_results']}
        return rows(a)==rows(b)
    def _check_candidate(self,txn):
        folder=self.directory(txn['candidate']);v=load(folder/'VALIDATED.json')
        require(v['descriptor']==txn['candidate'],'CANDIDATE_INTEGRITY_FAILED')
        require(all((folder/p).is_file() and file_hash(folder/p)==h for p,h in v['files'].items()),'CANDIDATE_INTEGRITY_FAILED')
        provider_for(txn['candidate']['map'],self.root)
    def publish(self,spec,receipts=True,fault=lambda p:None):
        with self.lock(owner=True,nonblocking=True):
            with self.lock(exclusive=True):
                phase,txn=self._phase()
                if phase=='ACTIVE':
                    previous=self.pointer();txn={'id':str(uuid.uuid4()),'previous':previous,
                      'candidate':{'generation':'g-'+uuid.uuid4().hex,'revision':previous['revision']+1,'map':spec}}
                    self._set('PREPARING',txn)
                else:require(phase in ('QUIESCING','WAITING_OWNER','WAITING_RECEIPTS','WAITING_TASK') and txn['candidate']['map']==spec,'RECOVERY_REQUIRED')
            fault('after_barrier')
            with self.lock(exclusive=True):self._set('QUIESCING',txn)
            try:ok,reason,checks=self._quiesce(txn,receipts)
            except MemoryErrorV2 as e:
                if e.code!='WRITER_BUSY':raise
                ok,reason,checks=False,'WAITING_OWNER',[]
            txn['quiescence']=checks
            if not ok:
                txn['reason']=reason
                with self.lock(exclusive=True):self._set(reason,txn)
                return {'published':False,'reason':reason}
            with self.lock(exclusive=True):self._set('QUIESCED',txn)
            source=self.directory(txn['previous']);dest=self.directory(txn['candidate']);clone_closed(source,dest)
            save(dest/'bundle.json',txn['candidate']);fault('after_copy')
            self._maintain(txn,fault);self._validate(txn)
            with self.lock(exclusive=True):self._set('VALIDATED',txn)
            fault('after_validated')
            with self.lock(exclusive=True):
                require(self.pointer()==txn['previous'],'RECOVERY_REQUIRED')
                self._check_candidate(txn);save(self.root/'CURRENT.json',txn['candidate']);fault('after_pointer')
                self._set('ACTIVE',None);fault('after_active')
            return {'published':True,'descriptor':txn['candidate'],'quiescence':checks}
    def recover(self):
        with self.lock(owner=True,nonblocking=True),self.lock(exclusive=True):
            phase,txn=self._phase();p=self.pointer()
            if phase=='ACTIVE':return {'recovered':False,'published':p}
            # Unknown external effects cannot be released merely by restarting.
            require(phase not in ('QUIESCING','WAITING_OWNER','WAITING_RECEIPTS','WAITING_REVIEW','WAITING_TASK'),'RECEIPTS_OR_REVIEW_REQUIRED')
            if p==txn['previous']:
                self._set('ACTIVE',None);return {'recovered':True,'decision':'retain_previous','published':p}
            require(p==txn['candidate'],'RECOVERY_REQUIRED');self._check_candidate(txn)
            self._set('ACTIVE',None);return {'recovered':True,'decision':'complete_candidate','published':p}


def load_json(text):return json.loads(text)
