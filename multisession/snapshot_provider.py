"""Immutable RTAB core database snapshots, without inventing a live robot pose."""
import copy
from memory_v2.errors import require,MemoryErrorV2
from rtab_replay.provider import RTABProvider,digest


class DatabaseSnapshotProvider(RTABProvider):
    def ingest_snapshot(self,record,envelope,database_index):
        require(record.get('backend_api')=='Rtabmap::close/init/getGraph' and record.get('optimized') is True
                and record.get('global_map') is True,'SCHEMA_CONFLICT')
        require(record.get('live_robot_pose_available') is False,'SCHEMA_CONFLICT')
        require(database_index['sha256']==envelope.get('source_db_sha256'),'MAP_VERSION_MISMATCH')
        require(database_index['integrity']=='ok','NEEDS_REVIEW','database is corrupt')
        # SQLite also retains marginalized records (weight -9 in these runs).
        # Connectivity is checked below on every native optimized keyframe.
        graph=copy.deepcopy(record['graph']);ids=set(graph['poses_id'])
        db_ids={int(i) for i in database_index['nodes']}
        keyframes={n['node_id'] for n in database_index['nodes'].values() if n['weight']>=0 and n['has_scan']}
        require(ids<=db_ids and keyframes<=ids,'NEEDS_REVIEW','complete optimized keyframes not covered')
        excluded=[];kept=[]
        for edge in graph['links']:
            require(edge['from_id'] in db_ids and edge['to_id'] in db_ids,'SCHEMA_CONFLICT','edge outside database')
            (kept if edge['from_id'] in ids and edge['to_id'] in ids else excluded).append(edge)
        graph['links']=kept
        seed=int(self.activation['trusted_seed_id']);require(seed in ids,'NO_REFERENCE_NODE')
        adjacency={i:set() for i in ids}
        for edge in kept:adjacency[edge['from_id']].add(edge['to_id']);adjacency[edge['to_id']].add(edge['from_id'])
        seen={seed};queue=[seed]
        while queue:
            for other in adjacency[queue.pop()]-seen:seen.add(other);queue.append(other)
        require(seen==ids,'NEEDS_REVIEW','optimized snapshot has disconnected components')
        # Shared graph validation uses a local reference selector, not a claimed native Info message.
        selector={'header':graph['header'],'ref_id':seed,'loop_closure_id':0,'proximity_detection_id':0}
        super().ingest(graph,selector,{**envelope,'optimized':True})
        c=self.context
        c.update(database_snapshot=True,source_db_sha256=database_index['sha256'],
            source_graph_hash=digest(record['graph']),database_node_ids=sorted(db_ids),
            native_info_available=False,live_robot_pose_available=False,
            robot_pose=None,reference_node_id=None,localization_valid=False,map_to_odom=None,
            graph_stamp_ns=c['pose_stamp_ns'],pose_stamp_ns=None,info_stamp_ns=None,
            loop_closure_id=None,proximity_detection_id=None,approach_verified=False,
            graph_seed_id=seed,excluded_unoptimized_edges=len(excluded),
            quality_basis='read-only native getGraph; complete connected keyframes; no live localization claim')
        c['read_token']=digest({k:v for k,v in c.items() if k!='read_token'})
        self.events[-1]={'state':'DATABASE_SNAPSHOT','source_db_sha256':database_index['sha256'],
                         'nodes':len(ids),'edges':len(kept),'switch_index':record['switch_index']}
        return copy.deepcopy(c)

    def read_context(self,view='current',expected=None,snapshot_id=None):
        if view!='current' or not (self.context or {}).get('database_snapshot'):
            return super().read_context(view,expected,snapshot_id)
        require(self.available,'GEOMETRY_UNAVAILABLE')
        c=copy.deepcopy(self.context)
        for k,v in (expected or {}).items():
            if k in ('map_uuid','db_lineage','published_revision','graph_revision','alignment_epoch'):
                require(str(c.get(k))==str(v),'MAP_VERSION_MISMATCH',k)
        c.update(view=view,snapshot_id=None);return c

    def assert_context(self,c):
        if not c.get('database_snapshot') or c.get('view')=='snapshot':return super().assert_context(c)
        require(self.available and self.context,'GEOMETRY_UNAVAILABLE')
        require(c.get('read_token')==self.context['read_token'] and c.get('provider_generation')==self.generation,
                'CONTEXT_CHANGED')

    def lookup_nodes(self,c,ids):
        self.assert_context(c)
        nodes=self.snapshots[c['snapshot_id']][1] if c.get('view')=='snapshot' else self.nodes
        if c.get('database_snapshot'):
            for i in ids:
                if str(i) not in nodes and int(i) in c['database_node_ids']:
                    raise MemoryErrorV2('NEEDS_REVIEW','node exists in DB but is absent from optimized pose graph')
            return {str(i):copy.deepcopy(nodes.get(str(i))) for i in ids}
        return super().lookup_nodes(c,ids)

    def select_reference(self,c,sample_ns):
        require(not c.get('database_snapshot'),'POSE_STALE','no live robot pose in database snapshot')
        return super().select_reference(c,sample_ns)

    def verify_approach(self,c,candidate):
        if c.get('database_snapshot'):
            self.assert_context(c);return False
        return super().verify_approach(c,candidate)
