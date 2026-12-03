"""v1.1 memory business service, file-authoritative, serialized writes."""
import copy
import json
import math
import time
import threading
import uuid
from pathlib import Path
from egs import yamlmini
from egs.memory import Memory, match
from egs.store import LocalStore, SLUG, node_path
from .errors import MemoryErrorV2, require
from .geometry import FakeGeometryProvider, compose, inverse, pose, validate
from .persistence import Journal, atomic, encoded, file_sha, sha
from .content import ContentOperations

READS = {'list_entities','find_entities','resolve_place','query_observations','read_context'}
OPERATIONS = READS | {'create_entity','update_entity','rename_entity','reparent_entity','retire_entity',
    'save_place','append_observation','retract_observation','write_notes','put_procedure',
    'review_procedure','create_memory_snapshot','refresh_index','import_memory'}
LONG_KEYS = {'memory_revision','entity_revision','binding_revision','event_seq','recorded_at','observed_at',
             'recorded_wall_time_ns','event_highwater','revision'}


def wire(value, key=''):
    if isinstance(value, dict): return {k:wire(v,k) for k,v in value.items()}
    if isinstance(value, list): return [wire(v,key) for v in value]
    if isinstance(value, int) and not isinstance(value,bool) and (key in LONG_KEYS or key.endswith('_ns') or abs(value)>2**53-1):
        return str(value)
    return value


def uid(value=None):
    if value is None: return str(uuid.uuid4())
    try: return str(uuid.UUID(value))
    except (ValueError,TypeError,AttributeError) as e: raise MemoryErrorV2('SCHEMA_CONFLICT','UUID required') from e


def slug(value):
    require(isinstance(value,str) and SLUG.fullmatch(value) and value not in
            {'skills','attachments','snapshots','con','prn','aux','nul',*(f'com{i}' for i in range(10)),*(f'lpt{i}' for i in range(10))},
            'SCHEMA_CONFLICT','invalid/reserved slug')
    return value


class MemoryService(ContentOperations):
    def __init__(self, root, provider=None, fault=None, policy=None, clock=time.time_ns):
        self.provider = provider or FakeGeometryProvider()
        self.clock = clock
        self.policy={'memory_disk_quota':1024**3,'attachment_quota':256*1024**2,
                     'attachment_max':8*1024**2,'note_max':64*1024,'cursor_ttl_ns':300_000_000_000,
                     'attachment_ttl_ns':3600_000_000_000}
        self.policy.update(policy or {})
        self.journal = Journal(root, fault)
        self.root = self.journal.root
        self.store = LocalStore(str(self.root))
        self.memory = Memory(self.store)
        self.tokens, self.cursors, self.staged_imports = {}, {}, {}
        self.jobs={}; self.job_requests={}; self.job_lock=threading.Lock(); self.workers=[]
        self.failed = False
        try:
            if not self.journal.revision:
                meta={'schema_version':2,'memory_space_uuid':uid(),'memory_revision':1,'event_highwater':0,'next_anchor_id':1}
                self.journal.commit(uid(), 'bootstrap', {}, {
                    'meta.yaml':yamlmini.dumps(meta).encode(),
                    'README.md':b'Memory schema v2. Managed writes only. See implementation README.\n',
                    '.state/anchors.json':b'{}', '.state/procedure_reviews.json':b'{}',
                    '.state/entity_index.json':b'{}','index.tsv':b'entity_uuid\tpath\n'})
                self.journal.path('places').mkdir(exist_ok=True)
            self._reload()
        except BaseException:
            self.close(); raise

    def close(self):
        for thread in self.workers:
            if thread is not threading.current_thread(): thread.join()
        self.journal.close()

    def _reload(self):
        self.meta=yamlmini.loads(self.journal.path('meta.yaml').read_text(encoding='utf-8'))
        require(self.meta.get('schema_version')==2,'SCHEMA_UNSUPPORTED')
        self.entities={}
        for path in self.memory.nodes():
            n,err=self.memory.node_yaml(path)
            require(not err,'RECOVERY_REQUIRED',err or '')
            if n:
                require(path+'/node.yaml' in self.journal.integrity,'RECOVERY_REQUIRED','unmanaged node: '+path)
                require(n.get('schema_version')==2 and 'entity_uuid' in n,'RECOVERY_REQUIRED','node schema')
                require(n['entity_uuid'] not in self.entities,'RECOVERY_REQUIRED','duplicate UUID')
                n['_path']=path; self.entities[n['entity_uuid']]=n
        self.anchors=json.loads(self.journal.path('.state/anchors.json').read_text())
        self.procedures=json.loads(self.journal.path('.state/procedure_reviews.json').read_text())
        self.space=self.meta['memory_space_uuid']
        for manifest in self.root.glob('snapshots/*/manifest.json'):
            saved=json.loads(manifest.read_text(encoding='utf-8'))
            if saved.get('geometry'):
                self.provider.snapshots[saved['snapshot_id']]=(saved['geometry'],saved['geometry_nodes'])
        # Indices are explicitly derived and can be rebuilt after accidental deletion.
        self._write_derived()

    def _write_derived(self):
        self.by_path={n['_path']:i for i,n in self.entities.items()}
        atomic(self.journal.path('.state/entity_index.json'),encoded(self.by_path))
        atomic(self.journal.path('index.tsv'),('entity_uuid\tpath\n'+''.join(
            i+'\t'+n['_path']+'\n' for i,n in sorted(self.entities.items()))).encode())

    def status(self):
        return wire({'schema_version':2,'memory_space_uuid':self.space,'memory_revision':self.journal.revision,
                     'storage_available':not self.failed,'geometry_available':self.provider.available,
                     'mode':'OFFLINE_M0','durability':'file_fsync; directory flush and power loss not verified on Windows' if __import__('os').name=='nt' else 'file_and_directory_fsync'})

    def operation(self, operation_id):
        if operation_id in self.jobs: return copy.deepcopy(self.jobs[operation_id])
        for row in self.journal.results.values():
            if row['result'].get('operation_id')==operation_id: return row['result']
        raise MemoryErrorV2('NOT_FOUND')

    def submit(self,request,actor):
        """Snapshot work is queued; ACCEPTED is not a durability acknowledgment."""
        require(request.get('schema_version')==2,'SCHEMA_UNSUPPORTED')
        require(request.get('memory_space_uuid')==self.space,'MAP_VERSION_MISMATCH')
        require(actor.get('role') in ('human','agent'),'FORBIDDEN')
        require(request.get('request_id') is not None,'SCHEMA_CONFLICT','request_id required')
        rid=uid(request.get('request_id')); digest=sha(encoded([request,actor]))
        with self.job_lock:
            if rid in self.job_requests:
                old,oid=self.job_requests[rid]
                require(old==digest,'IDEMPOTENCY_KEY_REUSED')
                return self.operation(oid)
            # A restarted server can answer already committed idempotent work directly.
            if rid in self.journal.results: return self.call(request,actor)
            oid=uid(); response={'ok':True,'schema_version':2,'memory_space_uuid':self.space,
                'operation_id':oid,'operation_state':'ACCEPTED','memory_revision':str(self.journal.revision),'data':None,'error':None}
            self.job_requests[rid]=(digest,oid); self.jobs[oid]=response
            def run():
                self.jobs[oid]={**response,'operation_state':'RUNNING'}
                result=self.call(request,actor,_operation_id=oid)
                self.jobs[oid]={**result,'operation_id':oid}
            thread=threading.Thread(target=run,daemon=True,name='memory-snapshot')
            self.workers.append(thread); thread.start()
            return copy.deepcopy(response)

    def call(self, request, actor=None, _operation_id=None):
        actor=actor or {'id':'local-agent','role':'agent'}
        with self.journal.mutex:
            try:
                require(not self.failed,'RECOVERY_REQUIRED')
                require(isinstance(request,dict) and request.get('schema_version')==2,'SCHEMA_UNSUPPORTED')
                require(request.get('memory_space_uuid')==self.space,'MAP_VERSION_MISMATCH','memory space')
                op=request.get('operation'); require(op in OPERATIONS,'SCHEMA_UNSUPPORTED','unknown operation')
                a=request.get('arguments',{}); require(isinstance(a,dict),'SCHEMA_CONFLICT')
                require(actor.get('role') in ('agent','human','reader'),'FORBIDDEN')
                write=op not in READS and not (op=='import_memory' and a.get('dry_run'))
                if write: require(actor['role']!='reader','FORBIDDEN')
                if op in ('review_procedure','import_memory'): require(actor['role']=='human','FORBIDDEN')
                rid=uid(request.get('request_id')) if write and request.get('request_id') else None
                if write: require(rid is not None,'SCHEMA_CONFLICT','request_id required')
                request_hash=sha(encoded({'request':request,'actor':actor}))
                if rid in self.journal.results:
                    old=self.journal.results[rid]
                    require(old['hash']==request_hash,'IDEMPOTENCY_KEY_REUSED')
                    return copy.deepcopy(old['result'])
                self.writes={}; self.appends={}; self.moves=[]
                self.next_meta=copy.deepcopy(self.meta); self.changed={}; self.next_anchors=None; self.next_procedures=None
                self.actor=actor
                self.current_request_id=rid
                data=getattr(self,'op_'+op)(a)
                result=wire({'ok':True,'schema_version':2,'memory_space_uuid':self.space,
                    'operation_id':_operation_id or uid(),'operation_state':'COMMITTED' if write else 'COMPLETED',
                    'memory_revision':self.journal.revision+int(write),'data':data,'error':None})
                if write:
                    self.next_meta['memory_revision']=self.journal.revision+1
                    self.writes['meta.yaml']=yamlmini.dumps(self.next_meta).encode()
                    if self.next_anchors is not None: self.writes['.state/anchors.json']=encoded(self.next_anchors)
                    if self.next_procedures is not None: self.writes['.state/procedure_reviews.json']=encoded(self.next_procedures)
                    self._quota()
                    try: self.journal.commit(rid,request_hash,result,self.writes,self.appends,self.moves)
                    except BaseException:
                        self.failed=True
                        raise
                    self.meta=self.next_meta
                    if self.next_anchors is not None: self.anchors=self.next_anchors
                    if self.next_procedures is not None: self.procedures=self.next_procedures
                    self.entities.update(self.changed)
                    if self.changed or self.moves or op=='refresh_index': self._write_derived()
                    if op=='create_memory_snapshot': self.provider.freeze(data['snapshot_id'])
                return result
            except MemoryErrorV2 as e:
                return wire({'ok':False,'schema_version':2,'memory_space_uuid':self.space,
                    'operation_id':None,'operation_state':'FAILED' if not self.failed else 'RUNNING',
                    'memory_revision':self.journal.revision,'data':None,
                    'error':{'code':e.code,'message':str(e),'retryable':e.code in ('CONTEXT_CHANGED','REVISION_CONFLICT'),**e.details}})
            except (ValueError,TypeError,KeyError,OverflowError) as e:
                return {'ok':False,'schema_version':2,'memory_space_uuid':self.space,'operation_id':None,
                    'operation_state':'FAILED','memory_revision':str(self.journal.revision),'data':None,
                    'error':{'code':'SCHEMA_CONFLICT','message':str(e),'retryable':False}}

    def _quota(self):
        # Working set + staged redo bytes: conservative. Snapshots counted as disk files.
        current=sum(p.stat().st_size for p in self.root.rglob('*') if p.is_file())
        growth=sum(len(x) for x in self.writes.values())+sum(len(x) for x in self.appends.values())
        require(current+growth*3+4096 <= self.policy['memory_disk_quota'],'QUOTA_EXCEEDED')
        attached=sum(p.stat().st_size for p in self.root.glob('places/**/attachments/*') if p.is_file())
        attached+=sum(len(b) for p,b in self.writes.items() if '/attachments/' in p)
        require(attached<=self.policy['attachment_quota'],'QUOTA_EXCEEDED')

    def entity(self, a):
        selector=a.get('selector',a.get('entity_uuid')) if isinstance(a,dict) else a
        if isinstance(selector,dict):
            require(len(selector)==1,'SCHEMA_CONFLICT','selector must contain UUID or path')
            selector=selector.get('uuid',selector.get('path'))
        if isinstance(selector,str) and selector.startswith('places'):
            try: p=node_path(selector)
            except Exception as e: raise MemoryErrorV2('SCHEMA_CONFLICT',str(e)) from e
            self.journal.path(p); selector=self.by_path.get(p)
        require(selector in self.entities,'NOT_FOUND','entity not found')
        return copy.deepcopy(self.entities[selector])

    def expect(self,n,a,key='expected_entity_revision'):
        require(key in a and str(a[key])==str(n['entity_revision']),'REVISION_CONFLICT',current_revision=n['entity_revision'])

    def put(self,n,bump=True):
        if bump: n['entity_revision']=int(n['entity_revision'])+1
        self.changed[n['entity_uuid']]=n
        self.writes[n['_path']+'/node.yaml']=yamlmini.dumps({k:v for k,v in n.items() if not k.startswith('_')}).encode()
        return self.public(n)

    def public(self,n):
        return {**{k:v for k,v in n.items() if not k.startswith('_')},'path':n['_path']}

    def active(self,n): require(n['state']=='ACTIVE','NEEDS_REVIEW','entity retired')

    def parent_path(self,value):
        if value is None: return 'places'
        n=self.entity(value); self.active(n); return n['_path']

    def op_create_entity(self,a):
        parent=self.parent_path(a.get('parent_uuid')); path=parent+'/'+slug(a['slug'])
        require(path not in self.by_path and not self.journal.path(path).exists(),'REVISION_CONFLICT','slug exists')
        n={'schema_version':2,'entity_uuid':uid(),'entity_revision':1,'kind':a['kind'],
           'display_name':a['display_name'],'aliases':a.get('aliases',[]),'labels':a.get('labels',[]),
           'state':'ACTIVE','location_review_state':'CLEAR','_path':path}
        self.validate_meta(n); return self.put(n,False)

    def validate_meta(self,n):
        for key in ('display_name','kind'):
            require(isinstance(n[key],str) and 0<len(n[key])<=256,'SCHEMA_CONFLICT',key)
        for key in ('aliases','labels'):
            require(isinstance(n.get(key,[]),list) and len(n.get(key,[]))<=100 and
                    all(isinstance(v,str) and len(v)<=256 for v in n.get(key,[])),'SCHEMA_CONFLICT',key)

    def op_update_entity(self,a):
        n=self.entity(a); self.active(n); self.expect(n,a)
        fields=a.get('fields',{})
        require(set(fields)<= {'display_name','kind','aliases','labels'},'SCHEMA_CONFLICT','immutable fields')
        n.update(fields); self.validate_meta(n); return self.put(n)

    def _move(self,n,dst):
        src=n['_path']; require(dst!=src and not dst.startswith(src+'/'),'CONTAINMENT_CYCLE')
        require(dst not in self.by_path and not self.journal.path(dst).exists(),'REVISION_CONFLICT','destination exists')
        self.moves.append([src,dst])
        for key,old in self.entities.items():
            if old['_path']==src or old['_path'].startswith(src+'/'):
                item=copy.deepcopy(n if key==n['entity_uuid'] else old)
                item['_path']=dst+old['_path'][len(src):]; self.put(item)
        return self.public(self.changed[n['entity_uuid']])

    def op_rename_entity(self,a):
        n=self.entity(a); self.active(n); self.expect(n,a)
        if 'display_name' in a: n['display_name']=a['display_name']; self.validate_meta(n)
        dst=n['_path'].rsplit('/',1)[0]+'/'+slug(a.get('slug',n['_path'].rsplit('/',1)[1]))
        return self.put(n) if dst==n['_path'] else self._move(n,dst)

    def op_reparent_entity(self,a):
        n=self.entity(a); self.active(n); self.expect(n,a)
        parent=self.entity(a['parent_uuid']); self.active(parent)
        require(str(a.get('expected_parent_revision'))==str(parent['entity_revision']),'REVISION_CONFLICT','parent revision')
        dst=parent['_path']+'/'+n['_path'].rsplit('/',1)[1]
        own=self.memory.place_anchor(n['_path'])
        policy=a.get('location_policy','review'); require(policy in ('review','preserve_geometry','inherit_destination'),'SCHEMA_CONFLICT')
        if not own:
            if policy=='preserve_geometry':
                old=self._resolve(n,{}); new=self._resolve(parent,{})
                require(old['location'] is not None and new['approach'] is not None,'NEEDS_REVIEW')
                require(old['context']==new['context'],'CONTEXT_CHANGED')
                off=compose(inverse(new['approach']),old['location'])
                n.update(offset_from=new['anchor_id'],offset_binding_revision=new['binding_revision'],
                         offset_xyz_m=off['translation_xyz_m'],location_review_state='CLEAR')
                if old.get('orientation_known'): n['offset_quaternion_xyzw']=off['quaternion_xyzw']
            else:
                n['location_review_state']='NEEDS_REVIEW' if policy=='review' else 'CLEAR'
                if policy=='inherit_destination':
                    for k in list(n):
                        if k.startswith('offset_'): del n[k]
                    n['location_review_reason']='explicit inheritance; not reobserved'
        return self._move(n,dst)

    def op_retire_entity(self,a):
        n=self.entity(a); self.expect(n,a)
        children=[x for x in self.entities.values() if x['_path'].startswith(n['_path']+'/') and x['state']=='ACTIVE']
        require(not children or (a.get('cascade') and set(a.get('confirmed_children',[]))=={x['entity_uuid'] for x in children}), 'ACTIVE_CHILDREN')
        ids=[]; self.next_anchors=copy.deepcopy(self.anchors)
        for old in [n]+children:
            item=copy.deepcopy(old); item['state']='RETIRED'; self.put(item); ids.append(item['entity_uuid'])
            for b in self.next_anchors.values():
                if b['entity_uuid']==item['entity_uuid']: b['state']='RETIRED'; b['binding_revision']+=1
        return {'retired':ids}

    def page(self,items,a,query):
        limit=a.get('limit',20); require(isinstance(limit,int) and not isinstance(limit,bool) and 1<=limit<=100,'LIMIT_EXCEEDED')
        filters={k:v for k,v in a.items() if k not in ('cursor','limit')}; fingerprint=sha(encoded([query,filters]))
        offset=0
        if a.get('cursor'):
            c=self.cursors.get(a['cursor']); require(c is not None,'SNAPSHOT_EXPIRED')
            require(c['expires']>=self.clock() and c['revision']==self.journal.revision and c['filter']==fingerprint,'SNAPSHOT_EXPIRED')
            offset=c['offset']
        values=items[offset:offset+limit]; cursor=None
        if offset+limit<len(items):
            cursor=uid(); self.cursors[cursor]={'expires':self.clock()+self.policy['cursor_ttl_ns'],
                'revision':self.journal.revision,'filter':fingerprint,'offset':offset+limit}
        # Bound cursor cache; expired contexts fail explicitly, never mix pages.
        self.cursors={k:v for k,v in self.cursors.items() if v['expires']>=self.clock() and v['revision']==self.journal.revision}
        while len(self.cursors)>1024: self.cursors.pop(next(iter(self.cursors)))
        return {'items':values,'cursor':cursor,'total':len(items),'event_highwater':self.meta['event_highwater']}

    def op_list_entities(self,a):
        parent=self.parent_path(a.get('parent_uuid')) if 'parent_uuid' in a else None
        items=[self.public(n) for n in self.entities.values() if
               (a.get('include_retired') or n['state']=='ACTIVE') and
               (parent is None or n['_path'].rsplit('/',1)[0]==parent) and
               (not a.get('kind') or n['kind']==a['kind']) and
               (not a.get('label') or a['label'] in n.get('labels',[]))]
        return self.page(sorted(items,key=lambda n:n['path']),a,'list')

    def op_find_entities(self,a):
        scope=self.entity(a['scope'])['_path'] if a.get('scope') else 'places'
        items=[]
        for n in self.entities.values():
            if n['state']!='ACTIVE' or not (n['_path']==scope or n['_path'].startswith(scope+'/')): continue
            m=match(a['query'],n['display_name'],n)
            if m is None: m=match(a['query'],n['_path'].rsplit('/',1)[1],n)
            if m is not None: items.append({**self.public(n),'match_rank':m[0],'matched':m[1]})
        items.sort(key=lambda n:(n['match_rank'],n['path']))
        return {**self.page(items,a,'find'),'ambiguous':len(items)>1}

    def op_save_place(self,a):
        n=self.entity(a); self.active(n); self.expect(n,a)
        c=self.provider.read_context(expected=a.get('geometry_context'))
        node_id,node=self.provider.select_reference(c,a['sample_time_ns'])
        target=copy.deepcopy(c['robot_pose'])
        if a.get('offset'):
            off=validate(a['offset']); require(math.dist([0,0,0],off['translation_xyz_m'])<=c['policy']['max_offset_m'],'NEEDS_REVIEW','offset too far')
            target=compose(target,off)
        require(self.provider.verify_approach(c,target),'NEEDS_REVIEW','approach unverified')
        old_aid=self.memory.place_anchor(n['_path'])
        old=self.anchors.get(str(old_aid)) if old_aid else None
        require(str(a.get('expected_binding_revision',0))==str(old['binding_revision'] if old else 0),'REVISION_CONFLICT')
        aid=old_aid or self.next_meta['next_anchor_id']; require(aid<2**53,'LIMIT_EXCEEDED')
        if not old_aid: self.next_meta['next_anchor_id']=aid+1
        b={'anchor_id':aid,'entity_uuid':n['entity_uuid'],'memory_space_uuid':self.space,
           'map_uuid':c['map_uuid'],'db_lineage':c['db_lineage'],'reference_node_id':int(node_id),
           'T_reference_place':compose(inverse(node['pose']),target),'binding_revision':old['binding_revision']+1 if old else 1,
           'state':'REBOUND' if old else 'BOUND','confirmed_at_ns':self.clock(),'geometry_context':c}
        self.next_anchors=copy.deepcopy(self.anchors); self.next_anchors[str(aid)]=b
        self.writes[n['_path']+'/place.yaml']=yamlmini.dumps({'anchor':aid}).encode()
        n['location_review_state']='CLEAR'; self.put(n)
        self.provider.assert_context(c)
        return b

    def _resolve(self,n,a):
        memory=self.memory; entities=self.entities; by_path=self.by_path; anchors=self.anchors
        if a.get('view')=='snapshot':
            sid=uid(a.get('snapshot_id')); prefix='snapshots/'+sid
            manifest_path=self.journal.path(prefix+'/manifest.json')
            require(manifest_path.is_file(),'NOT_FOUND','memory snapshot missing')
            require(file_sha(manifest_path)==self.journal.integrity.get(prefix+'/manifest.json'),
                    'RECOVERY_REQUIRED','snapshot manifest changed')
            manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
            snapshot_root=self.journal.path(prefix)
            def read_checked(rel):
                path=self.journal.path(prefix+'/'+rel); expected=manifest['files'].get(rel)
                require(expected and path.is_file() and file_sha(path)==expected['sha256'],'RECOVERY_REQUIRED','snapshot damaged')
                return path.read_text(encoding='utf-8')
            by_path=json.loads(read_checked('.state/entity_index.json'))
            paths=[p for p,eid in by_path.items() if eid==n['entity_uuid']]
            require(len(paths)==1,'NOT_FOUND','entity absent from snapshot')
            entities={}
            for path in Memory.chain(paths[0]):
                if path not in by_path: continue
                old=yamlmini.loads(read_checked(path+'/node.yaml')); old['_path']=path
                entities[old['entity_uuid']]=old
                if path+'/place.yaml' in manifest['files']: read_checked(path+'/place.yaml')
            n=entities[n['entity_uuid']]
            anchors=json.loads(read_checked('.state/anchors.json'))
            memory=Memory(LocalStore(str(snapshot_root)))
        self.active(n)
        c=self.provider.read_context(a.get('view','current'),a.get('expected_map'),a.get('snapshot_id'))
        nearest=memory.nearest_place(n['_path'])
        if nearest is None: return {'location':None,'approach':None,'resolution_type':'none','navigation_ready':False,'context':c}
        path,aid,below=nearest
        b=anchors.get(str(aid)); require(b is not None,'ANCHOR_ORPHAN')
        require(b['state'] in ('BOUND','REBOUND'),'ANCHOR_ORPHAN' if b['state']=='ORPHAN' else 'NEEDS_REVIEW')
        require(b['db_lineage']==c['db_lineage'] and b['map_uuid']==c['map_uuid'],'MAP_VERSION_MISMATCH')
        for part in below+[path]:
            ent=entities.get(by_path.get(part),{})
            require(ent.get('state')!='RETIRED' and ent.get('location_review_state')!='NEEDS_REVIEW','NEEDS_REVIEW')
        ref=self.provider.lookup_nodes(c,[b['reference_node_id']])[str(b['reference_node_id'])]
        require(ref is not None,'ANCHOR_ORPHAN')
        require(ref.get('trusted'),'NEEDS_REVIEW')
        approach=compose(ref['pose'],b['T_reference_place']); location=copy.deepcopy(approach)
        resolution='own' if path==n['_path'] else 'inherited'; orientation=resolution=='own'
        for part in below:
            ent=entities.get(by_path.get(part),{})
            if 'offset_xyz_m' in ent:
                require(ent.get('offset_from')==aid and ent.get('offset_binding_revision')==b['binding_revision'],'NEEDS_REVIEW')
                location=compose(approach,pose(ent['offset_xyz_m'],ent.get('offset_quaternion_xyzw',[0,0,0,1])))
                resolution='offset' if part==n['_path'] else 'inherited'
                orientation='offset_quaternion_xyzw' in ent and part==n['_path']; break
        self.provider.assert_context(c)
        return {'entity_uuid':n['entity_uuid'],'place_uuid':b['entity_uuid'],'anchor_id':aid,
                'binding_revision':b['binding_revision'],'binding_state':b['state'],
                'location':location,'orientation_known':orientation,'approach':approach,
                'resolution_type':resolution,'context':c,'stale':c['view']=='snapshot',
                'navigation_ready':self.provider.verify_approach(c,approach)}

    def op_resolve_place(self,a): return self._resolve(self.entity(a),a)

    def op_refresh_index(self,a):
        require(str(a.get('expected_memory_revision'))==str(self.journal.revision),'REVISION_CONFLICT')
        return {'index_revision':self.journal.revision+1}

    def migrate_binding(self, entity_uuid, correspondence, request_id, expected_binding_revision):
        """Human maintenance API for M0; not exposed as an Agent tool."""
        with self.journal.mutex:
            require(not self.failed,'RECOVERY_REQUIRED')
            request_id=uid(request_id)
            request_hash=sha(encoded([entity_uuid,correspondence,expected_binding_revision]))
            if request_id in self.journal.results:
                prior=self.journal.results[request_id]
                require(prior['hash']==request_hash,'IDEMPOTENCY_KEY_REUSED')
                return copy.deepcopy(prior['result'])
            n=self.entity(entity_uuid); aid=self.memory.place_anchor(n['_path']); b=copy.deepcopy(self.anchors[str(aid)])
            require(b['binding_revision']==expected_binding_revision,'REVISION_CONFLICT')
            c=self.provider.read_context(); node,relative=self.provider.prepare_migration(b,c,correspondence)
            b.update(map_uuid=c['map_uuid'],db_lineage=c['db_lineage'],reference_node_id=int(node),
                     T_reference_place=relative,binding_revision=b['binding_revision']+1,state='REBOUND',migration=correspondence,
                     geometry_context=c,confirmed_at_ns=self.clock())
            bindings=copy.deepcopy(self.anchors); bindings[str(aid)]=b
            meta={**self.meta,'memory_revision':self.journal.revision+1}
            result=wire({'ok':True,'operation_id':uid(),'operation_state':'COMMITTED','memory_revision':meta['memory_revision'],'data':b})
            writes={'.state/anchors.json':encoded(bindings),'meta.yaml':yamlmini.dumps(meta).encode()}
            size=sum(p.stat().st_size for p in self.root.rglob('*') if p.is_file())
            require(size+3*sum(len(v) for v in writes.values())+4096<=self.policy['memory_disk_quota'],'QUOTA_EXCEEDED')
            self.provider.assert_context(c)
            try:self.journal.commit(request_id,request_hash,result,writes)
            except BaseException:
                self.failed=True
                raise
            self.meta=meta; self.anchors=bindings
            return result
