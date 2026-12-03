"""Append-only observations and reviewed content; uses Evergreen tree/YAML semantics."""
import copy
import json
import math
import os
import shutil
import uuid
from pathlib import Path
from egs import yamlmini
from egs.memory import Memory
from egs.store import LocalStore, SLUG
from .errors import MemoryErrorV2, require
from .geometry import compose, inverse, pose, validate
from .persistence import atomic, encoded, file_sha, sha


class ContentOperations:
    def events(self,n):
        p=self.journal.path(n['_path']+'/observations.jsonl')
        if not p.exists(): return
        expected=self.journal.integrity.get(n['_path']+'/observations.jsonl')
        if expected is None or file_sha(p)!=expected:
            self.failed=True
            raise MemoryErrorV2('RECOVERY_REQUIRED','observation file changed outside service')
        try:
            with p.open('r',encoding='utf-8') as f:
                previous=0
                for line in f:
                    require(line.endswith('\n'),'RECOVERY_REQUIRED','partial committed event')
                    e=json.loads(line)
                    require(e['entity_uuid']==n['entity_uuid'] and int(e['recorded_at'])>previous,
                            'RECOVERY_REQUIRED','event identity/order')
                    previous=int(e['recorded_at']); yield e
        except (ValueError,KeyError,UnicodeDecodeError) as e:
            raise MemoryErrorV2('RECOVERY_REQUIRED','invalid observation log') from e

    def upload(self,data,expected_sha,media_type='application/octet-stream',expected_bytes=None):
        with self.journal.mutex:
            require(not self.failed,'RECOVERY_REQUIRED')
            require(isinstance(data,bytes) and len(data)<=self.policy['attachment_max'],'ATTACHMENT_TOO_LARGE')
            require(sha(data)==expected_sha and (expected_bytes is None or int(expected_bytes)==len(data)), 'ATTACHMENT_INVALID')
            require(isinstance(media_type,str) and 0<len(media_type)<128,'ATTACHMENT_INVALID')
            staged=sum(x.stat().st_size for x in self.journal.path('.state/uploads').glob('*') if x.is_file()) if self.journal.path('.state/uploads').exists() else 0
            require(staged+len(data)<=self.policy['attachment_quota'],'QUOTA_EXCEEDED')
            token=str(uuid.uuid4()); path='.state/uploads/'+token
            atomic(self.journal.path(path),data)
            entry={'attachment_token':token,'sha256':sha(data),'bytes':len(data),'media_type':media_type,
                   'expires_at_ns':self.clock()+self.policy['attachment_ttl_ns'],'path':path}
            self.tokens[token]=entry
            return {k:v for k,v in entry.items() if k!='path'}

    def _observation(self,n,a,retract=False):
        self.active(n); now=self.clock(); last=0; target=None
        for e in self.events(n):
            last=int(e['recorded_at'])
            if e['event_id']==a.get('target_event_id'): target=e
        self.next_meta['event_highwater']+=1
        e={'event_id':str(uuid.uuid4()),'event_seq':self.next_meta['event_highwater'],
           'request_id':self.current_request_id,
           'entity_uuid':n['entity_uuid'],'recorded_at':max(now,last+1),'recorded_wall_time_ns':now,
           'clock_state':'ADJUSTED' if now<=last else 'VALID',
           'source':'human' if self.actor['role']=='human' else 'agent','actor_id':self.actor['id'],
           'note':a.get('note',a.get('reason','')),'geometry_context':None}
        require(isinstance(e['note'],str) and len(e['note'].encode())<=self.policy['note_max'],'LIMIT_EXCEEDED')
        if retract:
            require(target is not None and 'result' in target,'NOT_FOUND','target observation missing')
            e['invalidates_event_id']=target['event_id']; e['invalidates']=target['recorded_at']
        else:
            require(a.get('result') in ('seen','not_observed','absent'),'SCHEMA_CONFLICT','observation result')
            e['result']=a['result']
            if a.get('observed_at') is not None:
                require(isinstance(a['observed_at'],(str,int)) and not isinstance(a['observed_at'],bool),'SCHEMA_CONFLICT')
                e['observed_at']=int(a['observed_at']); require(e['observed_at']>=0,'SCHEMA_CONFLICT')
            if 'source_time_ns' in a:
                e['source_time_ns']=int(a['source_time_ns']); e['source_clock']=str(a.get('source_clock','unknown'))
                if 'observed_at' not in e: e['clock_state']='UNVERIFIED'
            if a.get('attachment_token'):
                token=self.tokens.get(a['attachment_token'])
                require(token is not None and token['expires_at_ns']>=now,'ATTACHMENT_INVALID','missing/expired token')
                data=self.journal.path(token['path']).read_bytes()
                require(sha(data)==token['sha256'] and len(data)==token['bytes'],'ATTACHMENT_INVALID')
                rel='attachments/'+e['event_id']+'.bin'
                e['attachment']={k:token[k] for k in ('sha256','bytes','media_type')}; e['attachment']['path']=rel
                self.writes[n['_path']+'/'+rel]=data
            if a.get('offset') is not None:
                require(not self.memory.place_anchor(n['_path']),'SCHEMA_CONFLICT','own observation pose cannot also have object offset')
                self.expect(n,a)
                c=self.provider.read_context(expected=a.get('geometry_context'))
                self.provider.select_reference(c,a['sample_time_ns'])
                off=validate(a['offset']); require(math.dist(off['translation_xyz_m'],[0,0,0])<=c['policy']['max_offset_m'],'NEEDS_REVIEW')
                nearest=self.memory.nearest_place(n['_path'])
                require(nearest is not None,'NEEDS_REVIEW','no ancestor observation pose')
                current=self._resolve(self.entity(nearest[0]),{})
                require(current['approach'] is not None,'NEEDS_REVIEW')
                object_pose=compose(c['robot_pose'],off); relative=compose(inverse(current['approach']),object_pose)
                n.update(offset_from=current['anchor_id'],offset_binding_revision=current['binding_revision'],
                         offset_xyz_m=relative['translation_xyz_m'],location_review_state='CLEAR')
                if a.get('orientation_observed',False): n['offset_quaternion_xyzw']=relative['quaternion_xyzw']
                else: n.pop('offset_quaternion_xyzw',None)
                e['geometry_context']=c; self.provider.assert_context(c)
        self.appends[n['_path']+'/observations.jsonl']=encoded(e)+b'\n'; self.put(n)
        return e

    def op_append_observation(self,a): return self._observation(self.entity(a),a)
    def op_retract_observation(self,a): return self._observation(self.entity(a),a,True)

    def op_query_observations(self,a):
        n=self.entity(a); mode=a.get('mode','timeline')
        require(mode in ('timeline','latest_event','latest_attempt','last_confirmed','last_seen'),'SCHEMA_CONFLICT')
        dead={e['invalidates_event_id'] for e in self.events(n) if 'invalidates_event_id' in e}
        uncertain=False; best=None; count=0; selected=[]
        limit=a.get('limit',20); require(isinstance(limit,int) and 1<=limit<=100,'LIMIT_EXCEEDED')
        fingerprint=sha(encoded(['observations',{k:v for k,v in a.items() if k not in ('cursor','limit')}]))
        offset=0
        if a.get('cursor'):
            c=self.cursors.get(a['cursor'])
            require(c and c['revision']==self.journal.revision and c['filter']==fingerprint and c['expires']>=self.clock(),'SNAPSHOT_EXPIRED')
            offset=c['offset']
        for e in self.events(n):
            t=int(e.get('observed_at',e['recorded_wall_time_ns']))
            uncertain |= e['clock_state']!='VALID' and 'observed_at' not in e
            if a.get('from_ns') is not None and t<int(a['from_ns']): continue
            if a.get('to_ns') is not None and t>int(a['to_ns']): continue
            e['retracted']=e['event_id'] in dead
            e['ordering_basis']='observed_at' if 'observed_at' in e else 'recorded_wall_time_ns'
            if mode=='timeline':
                if offset<=count<offset+limit: selected.append(e)
                count+=1; continue
            eligible=(mode=='latest_event' or ('result' in e and (mode=='latest_attempt' or
                      (not e['retracted'] and e['result'] in (('seen',) if mode=='last_seen' else ('seen','absent'))))))
            key=int(e['event_seq']) if mode=='latest_event' else (t,int(e['event_seq']))
            if eligible and (best is None or key>best[0]): best=(key,e)
        cursor=None
        if mode=='timeline' and count>offset+limit:
            cursor=str(uuid.uuid4()); self.cursors[cursor]={'revision':self.journal.revision,'filter':fingerprint,
                'expires':self.clock()+self.policy['cursor_ttl_ns'],'offset':offset+limit}
        return {'items':selected if mode=='timeline' else ([best[1]] if best else []),
                'cursor':cursor,'ordering_uncertain':uncertain,'event_highwater':self.meta['event_highwater'],
                'asserts_current_fact':False}

    def op_write_notes(self,a):
        n=self.entity(a); self.active(n); p=self.journal.path(n['_path']+'/notes.md')
        old=p.read_bytes() if p.exists() else b''
        require(a.get('expected_note_hash')==sha(old),'REVISION_CONFLICT')
        mode=a.get('mode','replace'); require(mode in ('replace','append'),'SCHEMA_CONFLICT')
        require(isinstance(a['text'],str) and len(a['text'].encode())<=self.policy['note_max'],'LIMIT_EXCEEDED')
        data=(old if mode=='append' else b'')+a['text'].encode()
        require(len(data)<=self.policy['note_max'],'LIMIT_EXCEEDED')
        self.writes[n['_path']+'/notes.md']=data; self.put(n)
        return {'sha256':sha(data),'entity_revision':n['entity_revision']}

    def op_put_procedure(self,a):
        root_level=a.get('entity_uuid')==self.space
        n=({'entity_uuid':self.space,'_path':'places','state':'ACTIVE'} if root_level else self.entity(a)); self.active(n)
        name=a['slug']; require(isinstance(name,str) and SLUG.fullmatch(name),'SCHEMA_CONFLICT')
        require(name not in ('con','nul','prn','aux','attachments'),'SCHEMA_CONFLICT')
        key=n['entity_uuid']+':'+name; old=self.procedures.get(key)
        require(str(a.get('expected_revision',0))==str(old['revision'] if old else 0),'REVISION_CONFLICT')
        require(isinstance(a['text'],str) and len(a['text'].encode())<=self.policy['note_max'],'LIMIT_EXCEEDED')
        rel='SKILL.md' if name=='overview' else 'skills/'+name+'/SKILL.md'
        row={'procedure_uuid':old['procedure_uuid'] if old else str(uuid.uuid4()),'entity_uuid':n['entity_uuid'],
             'path':rel,'revision':old['revision']+1 if old else 1,'state':'DRAFT','hash':sha(a['text'].encode()),
             'reviews':copy.deepcopy(old['reviews']) if old else []}
        self.writes[n['_path']+'/'+rel]=a['text'].encode()
        if not root_level: self.put(n)
        self.next_procedures=copy.deepcopy(self.procedures); self.next_procedures[key]=row
        return row

    def op_review_procedure(self,a):
        require(self.actor['role']=='human','FORBIDDEN')
        keys=[k for k,v in self.procedures.items() if v['procedure_uuid']==a['procedure_uuid']]
        require(len(keys)==1,'NOT_FOUND'); key=keys[0]; row=copy.deepcopy(self.procedures[key])
        require(str(a.get('expected_revision'))==str(row['revision']) and a.get('expected_hash')==row['hash'],'REVISION_CONFLICT')
        require(a['decision'] in ('APPROVED','REJECTED','RETIRED'),'SCHEMA_CONFLICT')
        row['reviews'].append({'decision':a['decision'],'hash':row['hash'],'revision':row['revision'],
                              'actor_id':self.actor['id'],'recorded_at':self.clock(),'note':a.get('note','')})
        row['state']='DRAFT' if a['decision']=='REJECTED' else a['decision']
        self.next_procedures=copy.deepcopy(self.procedures); self.next_procedures[key]=row
        return row

    def op_read_context(self,a):
        n=self.entity(a); policy=a.get('procedure_policy','approved_only')
        require(policy in ('approved_only','all_drafts'),'SCHEMA_CONFLICT')
        entries=[]
        for path in reversed(Memory.chain(n['_path'])):
            eid=self.space if path=='places' else self.by_path.get(path)
            if a.get('include_notes',True):
                p=self.journal.path(path+'/notes.md')
                if p.exists(): entries.append({'kind':'notes','source':path+'/notes.md','hash':file_sha(p),
                                               'text':p.read_text(encoding='utf-8'),'executable':False})
            for row in self.procedures.values():
                if row['entity_uuid']!=eid: continue
                if policy=='approved_only' and row['state']!='APPROVED': continue
                p=self.journal.path(path+'/'+row['path'])
                require(p.is_file() and file_sha(p)==row['hash'],'RECOVERY_REQUIRED','procedure changed outside service')
                entries.append({**row,'kind':'procedure','source':path+'/'+row['path'],
                                'text':p.read_text(encoding='utf-8'),'executable':row['state']=='APPROVED'})
        return {'entries':entries,'executes_scripts':False}

    def collect_expired_uploads(self):
        """Local maintenance only. Never removes committed attachments or snapshot files."""
        with self.journal.mutex:
            removed=[]
            for token,row in list(self.tokens.items()):
                if row['expires_at_ns']<self.clock():
                    p=self.journal.path(row['path'])
                    if p.is_file(): p.unlink()
                    del self.tokens[token]; removed.append(token)
            return removed

    def op_create_memory_snapshot(self,a):
        require(str(a.get('expected_memory_revision'))==str(self.journal.revision),'REVISION_CONFLICT')
        sid=str(uuid.uuid4()); prefix='snapshots/'+sid+'/'; files={}
        for p in self.root.rglob('*'):
            if not p.is_file(): continue
            rel=p.relative_to(self.root).as_posix()
            if rel.startswith(('snapshots/','.state/uploads/','.state/staging/')) or rel.endswith(('.pending','writer.lock')): continue
            self.journal.path(rel)
            data=p.read_bytes(); self.writes[prefix+rel]=data
            files[rel]={'sha256':sha(data),'bytes':len(data)}
        manifest={'schema_version':2,'software_version':'0.1.0','memory_space_uuid':self.space,
                  'memory_revision':self.journal.revision,'event_highwater':self.meta['event_highwater'],
                  'snapshot_id':sid,'files':files,'geometry':copy.deepcopy(self.provider.context) if self.provider.available else None,
                  'geometry_nodes':copy.deepcopy(self.provider.nodes) if self.provider.available else {}}
        self.writes[prefix+'manifest.json']=encoded(manifest)
        return {'snapshot_id':sid,'covered_memory_revision':self.journal.revision,
                'event_highwater':self.meta['event_highwater'],'manifest_sha256':sha(encoded(manifest))}

    @staticmethod
    def restore_snapshot(snapshot_dir,destination):
        source=Path(snapshot_dir).resolve(); dst=Path(destination).absolute()
        require(not dst.exists(),'REVISION_CONFLICT','restore destination must be new')
        manifest=json.loads((source/'manifest.json').read_text(encoding='utf-8'))
        require(manifest['schema_version']==2,'SCHEMA_UNSUPPORTED')
        for rel,row in manifest['files'].items():
            path=source/rel
            require(path.resolve().is_relative_to(source) and not path.is_symlink(),'SCHEMA_CONFLICT')
            require(path.is_file() and file_sha(path)==row['sha256'],'RECOVERY_REQUIRED','snapshot file')
        dst.mkdir(parents=True)
        for rel in manifest['files']:
            p=dst/rel; p.parent.mkdir(parents=True,exist_ok=True); shutil.copyfile(source/rel,p)
        (dst/'places').mkdir(exist_ok=True)
        return manifest

    def register_import(self,path):
        """Local human management method, deliberately absent from HTTP/MCP."""
        path=Path(path).absolute()
        require(path.is_dir() and not path.is_symlink(),'SCHEMA_CONFLICT')
        for p in [path,*path.rglob('*')]:
            require(not p.is_symlink() and not (hasattr(p,'is_junction') and p.is_junction()),'SCHEMA_CONFLICT','linked import')
        key=str(uuid.uuid4()); self.staged_imports[key]=path
        return key

    def op_import_memory(self,a):
        require(self.actor['role']=='human','FORBIDDEN')
        require(a.get('source_schema')=='evergreen-v1','SCHEMA_UNSUPPORTED')
        require(str(a.get('expected_memory_revision'))==str(self.journal.revision),'REVISION_CONFLICT')
        source=self.staged_imports.get(a['staging_import_id']); require(source is not None,'NOT_FOUND')
        source_manifest={}
        for p in source.rglob('*'):
            require(not p.is_symlink() and not (hasattr(p,'is_junction') and p.is_junction()) and
                    p.resolve().is_relative_to(source.resolve()),'SCHEMA_CONFLICT')
            if p.is_file(): source_manifest[p.relative_to(source).as_posix()]=file_sha(p)
        source_digest=sha(encoded(source_manifest))
        import_record='.state/imports/'+sha(str(source).encode())+'.json'
        if self.journal.path(import_record).exists():
            prior=json.loads(self.journal.path(import_record).read_text())
            require(prior['source_digest']==source_digest,'REVISION_CONFLICT','source changed since import')
        store=LocalStore(str(source)); memory=Memory(store); paths=memory.nodes()
        mapping={p:str(uuid.uuid5(uuid.UUID(self.space),'evergreen-import:'+str(source)+':'+p)) for p in paths}
        rows=[]; writes={}; high=self.next_meta['event_highwater']
        for p in paths:
            n,error=memory.node_yaml(p); require(not error,'SCHEMA_CONFLICT',error or '')
            n=n or {}; require(n.get('schema_version',1)==1,'SCHEMA_UNSUPPORTED')
            require(not ('offset' in n and 'offset_xyz_m' in n),'SCHEMA_CONFLICT')
            for part in p.split('/')[1:]:
                require(SLUG.fullmatch(part) and part not in ('skills','attachments','con','nul','prn','aux'),'SCHEMA_CONFLICT')
            eid=mapping[p]
            if eid in self.entities: continue
            require(p not in self.by_path,'REVISION_CONFLICT','import path occupied')
            item={'schema_version':2,'entity_uuid':eid,'entity_revision':1,'kind':n.get('kind','place'),
                  'display_name':n.get('display_name',n.get('name',p.rsplit('/',1)[1])),
                  'aliases':n.get('aliases',[]),'labels':n.get('labels',[]),'state':'ACTIVE',
                  'location_review_state':'NEEDS_REVIEW','location_review_reason':'legacy geometry not verified','_path':p}
            self.validate_meta(item); rows.append(item)
            old_events=[]; observed_path=source/p/'observations.jsonl'
            if observed_path.exists():
                for line in observed_path.read_text(encoding='utf-8').splitlines():
                    try: event=json.loads(line)
                    except ValueError as e: raise MemoryErrorV2('SCHEMA_CONFLICT','legacy log malformed') from e
                    old_events.append(event)
            ids={e['recorded_at']:str(uuid.uuid5(uuid.UUID(eid),'event:'+str(e['recorded_at']))) for e in old_events}
            require(len(ids)==len(old_events),'SCHEMA_CONFLICT','ambiguous legacy event times')
            out=[]; previous=0
            for old in old_events:
                stamp=old.get('recorded_at'); require(isinstance(stamp,int) and stamp>previous,'SCHEMA_CONFLICT','legacy ordering')
                previous=stamp; high+=1
                event={**old,'event_id':ids[stamp],'event_seq':high,'entity_uuid':eid,'recorded_wall_time_ns':stamp,
                       'clock_state':'UNVERIFIED','source':'legacy','actor_id':self.actor['id'],'geometry_context':None}
                if 'invalidates' in old:
                    require(old['invalidates'] in ids,'SCHEMA_CONFLICT','broken legacy retraction')
                    event['invalidates_event_id']=ids[old['invalidates']]
                if old.get('attachment'):
                    rel=old['attachment']; require(isinstance(rel,str) and rel.startswith('attachments/'),'ATTACHMENT_INVALID')
                    target=(source/p/rel).resolve(); require(target.is_relative_to((source/p/'attachments').resolve()) and target.is_file(),'ATTACHMENT_INVALID')
                    blob=target.read_bytes(); require(len(blob)<=self.policy['attachment_max'],'ATTACHMENT_TOO_LARGE')
                    writes[p+'/'+rel]=blob; event['attachment']={'path':rel,'sha256':sha(blob),'bytes':len(blob),'media_type':'application/octet-stream'}
                out.append(encoded(event)+b'\n')
            if out: writes[p+'/observations.jsonl']=b''.join(out)
            for name in ('notes.md',):
                src=source/p/name
                if src.is_file(): writes[p+'/'+name]=src.read_bytes()
            procedures=[source/p/'SKILL.md',*(source/p/'skills').glob('*/SKILL.md')]
            for src in procedures:
                if not src.is_file(): continue
                rel=src.relative_to(source/p).as_posix(); blob=src.read_bytes()
                require(len(blob)<=self.policy['note_max'],'LIMIT_EXCEEDED')
                writes[p+'/'+rel]=blob
                if self.next_procedures is None: self.next_procedures=copy.deepcopy(self.procedures)
                name='overview' if rel=='SKILL.md' else rel.split('/')[1]
                key=eid+':'+name
                self.next_procedures[key]={'procedure_uuid':str(uuid.uuid5(uuid.UUID(eid),'procedure:'+name)),
                    'entity_uuid':eid,'path':rel,'revision':1,'state':'DRAFT','hash':sha(blob),'reviews':[]}
        root_skill=source/'places/SKILL.md'
        if root_skill.is_file():
            key=self.space+':overview'
            if key not in self.procedures:
                blob=root_skill.read_bytes(); require(len(blob)<=self.policy['note_max'],'LIMIT_EXCEEDED')
                writes['places/SKILL.md']=blob
                if self.next_procedures is None: self.next_procedures=copy.deepcopy(self.procedures)
                self.next_procedures[key]={'procedure_uuid':str(uuid.uuid5(uuid.UUID(self.space),'root-procedure')),
                    'entity_uuid':self.space,'path':'SKILL.md','revision':1,'state':'DRAFT','hash':sha(blob),'reviews':[]}
        if a.get('dry_run'): return {'entities_to_import':len(rows),'uuid_mapping':mapping,'geometry_state':'NEEDS_REVIEW'}
        for item in rows: self.put(item,False)
        self.writes.update(writes); self.next_meta['event_highwater']=high
        manifest={'source_schema':'evergreen-v1','source':str(source),'source_digest':source_digest,
                  'uuid_mapping':mapping,'imported':len(rows)}
        self.writes[import_record]=encoded(manifest)
        return manifest
