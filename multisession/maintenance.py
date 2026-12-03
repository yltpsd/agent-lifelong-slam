"""Local, supervised maintenance of unresolved references. Business history is retained."""
import copy
import memory_v2  # Initialize the pinned Evergreen import path.
from egs import yamlmini
from memory_v2.service import MemoryService,uid,wire
from memory_v2.errors import require
from memory_v2.persistence import encoded,sha
from memory_v2.geometry import pose


class MaintenanceMemoryService(MemoryService):
    def annotate_keyframe(self,entity_uuid,node_id,source_db_sha256,request_id,expected_entity_revision):
        """Test-supervisor map annotation; explicitly not a sampled current robot pose."""
        with self.journal.mutex:
            require(not self.failed,'RECOVERY_REQUIRED');request_id=uid(request_id)
            request_hash=sha(encoded(['annotate_keyframe',entity_uuid,node_id,source_db_sha256,expected_entity_revision]))
            if request_id in self.journal.results:
                old=self.journal.results[request_id];require(old['hash']==request_hash,'IDEMPOTENCY_KEY_REUSED')
                return copy.deepcopy(old['result'])
            c=self.provider.read_context()
            require(c.get('database_snapshot') and c.get('source_db_sha256')==source_db_sha256,'MAP_VERSION_MISMATCH')
            node=self.provider.lookup_nodes(c,[node_id])[str(node_id)]
            require(node and node['trusted'],'NEEDS_REVIEW')
            n=self.entity(entity_uuid);self.active(n)
            require(n['entity_revision']==expected_entity_revision and not self.memory.place_anchor(n['_path']),'REVISION_CONFLICT')
            aid=self.meta['next_anchor_id'];require(aid<2**53,'LIMIT_EXCEEDED')
            b={'anchor_id':aid,'entity_uuid':entity_uuid,'memory_space_uuid':self.space,'map_uuid':c['map_uuid'],
                'db_lineage':c['db_lineage'],'reference_node_id':int(node_id),'T_reference_place':pose(),
                'binding_revision':1,'state':'BOUND','confirmed_at_ns':self.clock(),'geometry_context':c,
                'binding_source':'explicit offline keyframe annotation; not live robot sampling'}
            n['entity_revision']+=1;n['location_review_state']='CLEAR'
            bindings=copy.deepcopy(self.anchors);bindings[str(aid)]=b
            meta={**self.meta,'next_anchor_id':aid+1,'memory_revision':self.journal.revision+1}
            result=wire({'ok':True,'operation_id':uid(),'operation_state':'COMMITTED','memory_revision':meta['memory_revision'],'data':b})
            writes={'.state/anchors.json':encoded(bindings),'meta.yaml':yamlmini.dumps(meta).encode(),
                n['_path']+'/place.yaml':yamlmini.dumps({'anchor':aid}).encode(),
                n['_path']+'/node.yaml':yamlmini.dumps({k:v for k,v in n.items() if not k.startswith('_')}).encode()}
            size=sum(p.stat().st_size for p in self.root.rglob('*') if p.is_file())
            require(size+3*sum(map(len,writes.values()))+4096<=self.policy['memory_disk_quota'],'QUOTA_EXCEEDED')
            self.provider.assert_context(c)
            try:self.journal.commit(request_id,request_hash,result,writes)
            except BaseException:self.failed=True;raise
            self.meta=meta;self.anchors=bindings;self.entities[entity_uuid]=n;self._write_derived()
            return result

    def mark_unresolved(self,entity_uuid,evidence,request_id,expected_binding_revision):
        with self.journal.mutex:
            require(not self.failed,'RECOVERY_REQUIRED')
            request_id=uid(request_id)
            request_hash=sha(encoded(['mark_unresolved',entity_uuid,evidence,expected_binding_revision]))
            if request_id in self.journal.results:
                old=self.journal.results[request_id];require(old['hash']==request_hash,'IDEMPOTENCY_KEY_REUSED')
                return copy.deepcopy(old['result'])
            require(evidence.get('status') in ('MISSING','AMBIGUOUS') and evidence.get('new_database_sha256'),
                    'SCHEMA_CONFLICT')
            c=self.provider.read_context()
            require(c.get('source_db_sha256')==evidence['new_database_sha256'],'MAP_VERSION_MISMATCH')
            n=self.entity(entity_uuid);aid=self.memory.place_anchor(n['_path']);b=copy.deepcopy(self.anchors[str(aid)])
            require(b['binding_revision']==expected_binding_revision,'REVISION_CONFLICT')
            require(b['reference_node_id']==evidence['old_node_id'],'SCHEMA_CONFLICT')
            b.update(state='ORPHAN' if evidence['status']=='MISSING' else 'NEEDS_REVIEW',
                     orphan_reason='no unique immutable-frame correspondence after native reprocessing',
                     binding_revision=b['binding_revision']+1,maintenance_evidence=evidence)
            bindings=copy.deepcopy(self.anchors);bindings[str(aid)]=b
            meta={**self.meta,'memory_revision':self.journal.revision+1}
            result=wire({'ok':True,'operation_id':uid(),'operation_state':'COMMITTED',
                         'memory_revision':meta['memory_revision'],'data':b})
            writes={'.state/anchors.json':encoded(bindings),'meta.yaml':yamlmini.dumps(meta).encode()}
            size=sum(p.stat().st_size for p in self.root.rglob('*') if p.is_file())
            require(size+3*sum(map(len,writes.values()))+4096<=self.policy['memory_disk_quota'],'QUOTA_EXCEEDED')
            self.provider.assert_context(c)
            try:self.journal.commit(request_id,request_hash,result,writes)
            except BaseException:self.failed=True;raise
            self.meta=meta;self.anchors=bindings
            return result
