"""RTABProvider for immutable, timestamp-paired native graph/info replay.

Native messages do not contain product map identity or publication state. A separate
explicit activation record supplies them. A shrinking working-memory graph is NOT
evidence that missing nodes were deleted from the database.
"""
import copy
import hashlib
import json
import math
from memory_v2.errors import require, MemoryErrorV2
from memory_v2.geometry import compose, inverse, pose, validate


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def stamp(header):
    t=header['stamp']; sec=t.get('sec',t.get('secs')); ns=t.get('nanosec',t.get('nsecs'))
    require(isinstance(sec,int) and isinstance(ns,int) and 0<=ns<10**9,'SCHEMA_CONFLICT','native stamp')
    return sec*10**9+ns


def native_pose(value):
    p=value.get('position',value.get('translation')); q=value.get('orientation',value.get('rotation'))
    return validate(pose([p[k] for k in ('x','y','z')],[q[k] for k in ('x','y','z','w')]))


class RTABProvider:
    def __init__(self, policy=None):
        self.policy=policy or {'max_pose_age_ns':'1000000000','max_offset_m':3.0}
        self.context=None; self.nodes={}; self.snapshots={}; self.available=False
        self.activation=None; self.retired_identities=set(); self.generation=0; self.last_stamp=None
        self.last_sequence=0; self.current_time_ns=0; self._grid=None; self._proof=None
        self._migration_evidence={}; self.events=[]

    def activate(self, state):
        required=('recording_id','map_uuid','db_lineage','published_revision','alignment_epoch',
                  'frame_id','capture_scope','evidence_kind')
        require(all(isinstance(state.get(k),str) and state[k] for k in required),'SCHEMA_CONFLICT','explicit activation metadata required')
        require(state['capture_scope'] in ('working_memory','complete_graph'),'SCHEMA_CONFLICT')
        require(state['evidence_kind'] in ('recorded_backend','controlled_fixture'),'SCHEMA_CONFLICT')
        identity=tuple(state[k] for k in ('recording_id','map_uuid','db_lineage','alignment_epoch'))
        require(identity not in self.retired_identities,'MAP_VERSION_MISMATCH','stale activation replay')
        same=False
        if self.activation:
            previous=tuple(self.activation[k] for k in ('recording_id','map_uuid','db_lineage','alignment_epoch'))
            same=identity==previous
            if identity!=previous: self.retired_identities.add(previous)
        self.activation=copy.deepcopy(state); self.context=None; self.nodes={}; self.available=False
        if not same: self.last_stamp=None; self.last_sequence=0
        self.generation+=1; self._grid=None; self._proof=None

    def ingest(self, graph, info, envelope, grid=None, approach_proof=None):
        """Atomic pair only. Graph and Info must refer to the same sensor stamp."""
        require(self.activation is not None,'POLICY_NOT_READY','activation missing')
        for k in ('recording_id','map_uuid','db_lineage','alignment_epoch'):
            require(envelope.get(k)==self.activation[k],'MAP_VERSION_MISMATCH',k)
        require(envelope.get('optimized') is True,'SCHEMA_CONFLICT','raw odometry graph is not an optimized map')
        sequence=int(envelope['sequence']); require(sequence>self.last_sequence,'STALE_SEQUENCE')
        graph=graph.get('graph',graph)
        t=stamp(graph['header']); it=stamp(info['header'])
        require(t==it,'UNPAIRED_MESSAGES','Graph/Info stamp differs')
        require(self.last_stamp is None or t>self.last_stamp,'TIME_REGRESSION')
        require(graph['header']['frame_id']==self.activation['frame_id'],'MAP_VERSION_MISMATCH','map frame')
        require(info['header'].get('frame_id','') in ('',self.activation['frame_id']),'MAP_VERSION_MISMATCH','info frame')
        ids=graph['poses_id']; poses=graph['poses']
        require(len(ids)==len(poses) and len(set(ids))==len(ids),'SCHEMA_CONFLICT','pose ids must be unique and aligned')
        require(all(isinstance(i,int) and not isinstance(i,bool) for i in ids),'SCHEMA_CONFLICT')
        ref=int(info['ref_id']); require(ref>0 and ref in ids,'NO_REFERENCE_NODE')
        nodes={str(i):{'pose':native_pose(p),'trusted':False} for i,p in zip(ids,poses)}
        adjacency={i:set() for i in ids}
        links=[]; external_links=[]
        for link in graph['links']:
            a,b=int(link['from_id']),int(link['to_id'])
            native_pose(link['transform'])
            inf=link.get('information',[])
            require(len(inf)==36 and all(math.isfinite(float(v)) for v in inf),'SCHEMA_CONFLICT','information matrix')
            if a not in adjacency or b not in adjacency:
                require(self.activation['capture_scope']=='working_memory','SCHEMA_CONFLICT','complete graph has missing link endpoint')
                external_links.append([a,b,int(link['type'])]);continue
            adjacency[a].add(b); adjacency[b].add(a); links.append([a,b,int(link['type'])])
        # Root is an explicit trusted component seed, never the numerically largest ID.
        seed=int(self.activation.get('trusted_seed_id',ref))
        require(seed in adjacency,'NEEDS_REVIEW','trusted seed not in graph')
        seen={seed}; queue=[seed]
        while queue:
            for other in adjacency[queue.pop()]-seen: seen.add(other); queue.append(other)
        require(ref in seen,'NEEDS_REVIEW','current reference disconnected from trusted seed')
        for i in seen: nodes[str(i)]['trusted']=True
        transform=native_pose(graph['map_to_odom'])
        graph_hash=digest({'poses_id':ids,'poses':poses,'links':graph['links'],'map_to_odom':graph['map_to_odom']})
        publication=self.activation['published_revision']
        publication_mode=self.activation.get('publication_mode','static')
        require(publication_mode in ('static','offline_each_graph'),'SCHEMA_CONFLICT')
        if publication_mode=='offline_each_graph':
            publication=publication+':'+graph_hash
        elif self.context and self.context['graph_revision']!=graph_hash and not envelope.get('candidate'):
            raise MemoryErrorV2('MAP_VERSION_MISMATCH','changed graph requires a new publication activation')
        c={'map_uuid':self.activation['map_uuid'],'db_lineage':self.activation['db_lineage'],
           'recording_id':self.activation['recording_id'],'published_revision':publication,
           'graph_revision':graph_hash,'alignment_epoch':self.activation['alignment_epoch'],
           'reference_node_id':ref,'pose_stamp_ns':str(t),'robot_pose':nodes[str(ref)]['pose'],
           'map_to_odom':transform,'localization_valid':True,'candidate':bool(envelope.get('candidate',False)),
           'policy':copy.deepcopy(self.policy),'capture_scope':self.activation['capture_scope'],
           'evidence_kind':self.activation['evidence_kind'],'offline_replay':True,
           'publication_source':'offline immutable graph snapshot' if publication_mode=='offline_each_graph' else 'explicit activation',
           'quality_basis':'native optimized keyframe in explicitly selected connected component',
           'loop_closure_id':int(info.get('loop_closure_id',0)),
           'proximity_detection_id':int(info.get('proximity_detection_id',0)),
           'sequence':str(sequence),'provider_generation':self.generation,
           'external_links_not_used_for_connectivity':external_links,
           'info_stamp_ns':str(it),'approach_verified':False}
        if grid is not None:
            require(stamp(grid['header'])==t and grid['header']['frame_id']==self.activation['frame_id'],
                    'UNPAIRED_MESSAGES','occupancy grid must share graph frame and time')
            require(len(grid['data'])==grid['info']['width']*grid['info']['height'],'SCHEMA_CONFLICT','grid dimensions')
        if approach_proof is not None:
            require(approach_proof.get('source')=='controlled_fixture' and self.activation['evidence_kind']=='controlled_fixture',
                    'NEEDS_REVIEW','recorded backend cannot borrow synthetic approach approval')
            require(approach_proof.get('pose_hash')==digest(c['robot_pose']),'NEEDS_REVIEW','approach proof is pose-specific')
        c['read_token']=digest(c)
        self.context=c; self.nodes=nodes; self._grid=copy.deepcopy(grid); self._proof=copy.deepcopy(approach_proof)
        self.available=True; self.last_stamp=t; self.last_sequence=sequence; self.current_time_ns=t
        c['approach_verified']=self.verify_approach({**c,'view':'current'},c['robot_pose'])
        self.events.append({'stamp_ns':str(t),'graph_revision':graph_hash,'ref_id':ref,
                            'loop_closure_id':c['loop_closure_id'],'proximity_detection_id':c['proximity_detection_id'],
                            'nodes':len(nodes),'links':len(links),'approach_verified':c['approach_verified']})
        return copy.deepcopy(c)

    def advance_clock(self,now_ns):
        require(int(now_ns)>=self.current_time_ns,'TIME_REGRESSION')
        self.current_time_ns=int(now_ns)

    def invalidate(self,reason):
        self.available=False; self.generation+=1
        self.events.append({'state':'INVALID','reason':reason})

    def read_context(self,view='current',expected=None,snapshot_id=None):
        if view=='snapshot':
            require(snapshot_id in self.snapshots,'NOT_FOUND')
            c=copy.deepcopy(self.snapshots[snapshot_id][0])
        else:
            require(view=='current','SCHEMA_CONFLICT')
            require(self.available and self.context,'GEOMETRY_UNAVAILABLE')
            c=copy.deepcopy(self.context)
            require(self.current_time_ns-int(c['pose_stamp_ns'])<=int(self.policy['max_pose_age_ns']),'POSE_STALE')
        for k,v in (expected or {}).items():
            if k in ('map_uuid','db_lineage','published_revision','graph_revision','alignment_epoch'):
                require(str(c.get(k))==str(v),'MAP_VERSION_MISMATCH',k)
        c['view']=view; c['snapshot_id']=snapshot_id; return c

    def assert_context(self,c):
        if c.get('view')=='snapshot':
            require(c.get('snapshot_id') in self.snapshots,'CONTEXT_CHANGED');return
        require(self.available and self.context,'GEOMETRY_UNAVAILABLE')
        require(c.get('read_token')==self.context['read_token'] and c.get('provider_generation')==self.generation,'CONTEXT_CHANGED')
        require(self.current_time_ns-int(c['pose_stamp_ns'])<=int(self.policy['max_pose_age_ns']),'POSE_STALE')

    def lookup_nodes(self,c,ids):
        self.assert_context(c)
        nodes=self.snapshots[c['snapshot_id']][1] if c.get('view')=='snapshot' else self.nodes
        if c['capture_scope']=='working_memory' and any(str(i) not in nodes for i in ids):
            raise MemoryErrorV2('NEEDS_REVIEW','node missing from working-memory view; deletion is unproven')
        return {str(i):copy.deepcopy(nodes.get(str(i))) for i in ids}

    def select_reference(self,c,sample_ns):
        self.assert_context(c)
        # Keyframe-only saving: no unrecorded interpolation or odometry extrapolation.
        require(int(sample_ns)==int(c['pose_stamp_ns']),'POSE_STALE','only recorded keyframe time is supported')
        key=str(c['reference_node_id']); node=self.lookup_nodes(c,[key])[key]
        require(node and node['trusted'],'NEEDS_REVIEW');return key,node

    def verify_approach(self,c,candidate):
        self.assert_context(c); candidate=validate(candidate)
        if c.get('view')=='snapshot' or c.get('candidate'): return False
        if self._proof is not None: return digest(candidate)==self._proof['pose_hash']
        if self._grid is None: return False
        info=self._grid['info']; origin=native_pose(info['origin']); local=compose(inverse(origin),candidate)
        resolution=float(info['resolution'])
        require(resolution>0 and math.isfinite(resolution),'SCHEMA_CONFLICT')
        x,y=(math.floor(v/resolution) for v in local['translation_xyz_m'][:2])
        w,h=int(info['width']),int(info['height'])
        # Check a 0.2m disk, not just the robot-centre pixel. Unknown is never free.
        radius=math.ceil(.2/resolution)
        for dx in range(-radius,radius+1):
            for dy in range(-radius,radius+1):
                if dx*dx+dy*dy>radius*radius: continue
                xx,yy=x+dx,y+dy
                if not (0<=xx<w and 0<=yy<h) or self._grid['data'][yy*w+xx]!=0: return False
        return True

    def register_migration(self,report):
        require(report.get('evidence_id') and report.get('verified') is True,'NEEDS_REVIEW')
        require(report.get('source_kind') in ('recorded_maintenance','controlled_injection'),'SCHEMA_CONFLICT')
        self._migration_evidence[report['evidence_id']]=copy.deepcopy(report)

    def prepare_migration(self,binding,c,correspondence):
        self.assert_context(c)
        evidence=self._migration_evidence.get(correspondence.get('evidence_id'))
        require(evidence is not None and digest(evidence)==digest(correspondence),'NEEDS_REVIEW','migration report must be registered and unchanged')
        require(evidence['old_db_lineage']==binding['db_lineage'] and int(evidence['old_node_id'])==binding['reference_node_id']
                and evidence['new_db_lineage']==c['db_lineage'],'MAP_VERSION_MISMATCH')
        require(evidence['new_graph_revision']==c['graph_revision'],'CONTEXT_CHANGED')
        key=str(evidence['new_node_id']); node=self.lookup_nodes(c,[key])[key]
        require(node and node['trusted'],'ANCHOR_ORPHAN')
        relative=compose(validate(evidence['T_new_reference_old_reference']),binding['T_reference_place'])
        return key,relative

    def freeze(self,snapshot_id):
        if self.available: self.snapshots[snapshot_id]=(copy.deepcopy(self.context),copy.deepcopy(self.nodes))
