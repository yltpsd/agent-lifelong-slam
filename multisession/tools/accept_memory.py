"""Measured memory acceptance against unchanged native server outputs."""
import copy
import json
import math
from pathlib import Path
import sys
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT.parent))
from multisession.database import inspect_database,correspondences,file_hash
from multisession.snapshot_provider import DatabaseSnapshotProvider
from multisession.maintenance import MaintenanceMemoryService
from memory_v2.geometry import pose
from memory_v2.persistence import sha
from memory_v2.errors import MemoryErrorV2


def uid():return str(uuid.uuid4())
def write(path,value):path.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
def load(path):return json.loads(path.read_text(encoding='utf-8'))


def activate(provider,record,index,sequence,map_uuid='public-demo-site'):
    state={'recording_id':'measured-switch-'+str(sequence),'map_uuid':map_uuid,
        'db_lineage':index['sha256'],'published_revision':'native-db-'+index['sha256'],
        'alignment_epoch':str(sequence),'frame_id':'map','capture_scope':'complete_graph',
        'evidence_kind':'recorded_backend','trusted_seed_id':min(record['graph']['poses_id'])}
    provider.activate(state)
    try:provider.read_context()
    except MemoryErrorV2 as e:assert e.code=='GEOMETRY_UNAVAILABLE'
    else:raise AssertionError('activation did not invalidate geometry')
    return provider.ingest_snapshot(record,{**state,'sequence':1,'source_db_sha256':index['sha256']},index)


def run_case(name,records,indexes,nodes,output):
    out=output/name;out.mkdir(exist_ok=False)
    provider=DatabaseSnapshotProvider();activate(provider,records[0],indexes[0],0)
    service=MaintenanceMemoryService(out/'memory',provider)
    def call(op,args,checked=True,human=False):
        result=service.call({'schema_version':2,'memory_space_uuid':service.space,'operation':op,
            'arguments':args,'request_id':uid()}, {'id':'offline-test-supervisor','role':'human' if human else 'agent'})
        if checked:assert result['ok'],result
        return result['data'] if checked else result
    entities=[];stages=[];idempotent=0;all_evidence=[]
    try:
        parent=call('create_entity',{'slug':'test-area','kind':'area','display_name':'公开数据测试区'})['entity_uuid']
        for node_id in nodes:
            entity=call('create_entity',{'slug':'point-'+str(node_id),'kind':'place','display_name':'测试点 '+str(node_id),
                'aliases':['anchor-'+str(node_id)],'parent_uuid':parent})['entity_uuid']
            annotation=service.annotate_keyframe(entity,node_id,indexes[0]['sha256'],uid(),1)
            attachment=('Offline acceptance attachment for source frame '+str(node_id)).encode()
            token=service.upload(attachment,sha(attachment),'text/plain')['attachment_token']
            call('append_observation',{'entity_uuid':entity,'result':'seen','note':'Test annotation, not a detected real-world object',
                'attachment_token':token,'observed_at':str(int(indexes[0]['nodes'][str(node_id)]['stamp']*10**9))})
            call('write_notes',{'entity_uuid':entity,'expected_note_hash':sha(b''),'text':'Keep history across graph maintenance.\n'})
            procedure=call('put_procedure',{'entity_uuid':entity,'slug':'inspect','text':'Offline fixture: review the historical observation.'})
            call('review_procedure',{'procedure_uuid':procedure['procedure_uuid'],'expected_revision':1,
                'expected_hash':procedure['hash'],'decision':'APPROVED','note':'Test supervisor review'},human=True)
            entities.append({'entity_uuid':entity,'anchor_id':annotation['data']['anchor_id'],'original_node_id':node_id})
        retained={p.relative_to(service.root).as_posix():file_hash(p) for p in service.root.rglob('*') if p.is_file()
            and p.parts[len(service.root.parts)]=='places'}
        retained['.state/procedure_reviews.json']=file_hash(service.root/'.state/procedure_reviews.json')
        write(out/'content_baseline.json',retained)
        baseline_entities=copy.deepcopy(service.entities)
        snapshot=call('create_memory_snapshot',{'expected_memory_revision':service.journal.revision})['snapshot_id']
        # A native offline graph is usable for map annotation, but has no live robot pose.
        e=entities[0]['entity_uuid']
        denied=call('save_place',{'entity_uuid':e,'expected_entity_revision':service.entity(e)['entity_revision'],
            'sample_time_ns':records[0]['graph']['header']['stamp']['sec']*10**9},checked=False)
        assert denied['error']['code']=='POSE_STALE',denied
        index_by_lineage={d['sha256']:d for d in indexes}
        for stage,(record,index) in enumerate(zip(records,indexes)):
            if stage:activate(provider,record,index,stage)
            pre=[]
            if stage:
                for entry in entities:
                    entity=entry['entity_uuid'];binding=copy.deepcopy(service.anchors[str(entry['anchor_id'])])
                    before=call('resolve_place',{'entity_uuid':entity},checked=False)
                    assert not before['ok'] and before['error']['code'] in ('MAP_VERSION_MISMATCH','ANCHOR_ORPHAN','NEEDS_REVIEW'),before
                    pre.append(before['error']['code'])
                    mapping=correspondences(index_by_lineage[binding['db_lineage']],index)
                    evidence={**mapping['rows'][str(binding['reference_node_id'])],
                        'old_database_sha256':mapping['old_database_sha256'],'new_database_sha256':mapping['new_database_sha256']}
                    rid=uid();revision=binding['binding_revision']
                    if evidence['status']=='MATCHED':
                        assert str(evidence['new_node_id']) in provider.nodes,'matched observation is not optimized; review required'
                        report={**evidence,'evidence_id':sha(json.dumps(evidence,sort_keys=True).encode()),
                            'source_kind':'recorded_maintenance','verified':True,
                            'old_db_lineage':binding['db_lineage'],'new_db_lineage':index['sha256'],
                            'new_graph_revision':provider.context['graph_revision'],
                            'T_new_reference_old_reference':pose()}
                        provider.register_migration(report)
                        result=service.migrate_binding(entity,report,rid,revision)
                        assert result==service.migrate_binding(entity,report,rid,revision)
                        evidence=report
                    else:
                        result=service.mark_unresolved(entity,evidence,rid,revision)
                        assert result==service.mark_unresolved(entity,evidence,rid,revision)
                    idempotent+=1;all_evidence.append({'stage':stage,'entity_uuid':entity,**evidence})
            resolved=[]
            for entry in entities:
                entity=entry['entity_uuid'];r=call('resolve_place',{'entity_uuid':entity},checked=False)
                b=service.anchors[str(entry['anchor_id'])]
                assert b['entity_uuid']==entity and b['anchor_id']==entry['anchor_id']
                if r['ok']:
                    assert r['data']['navigation_ready'] is False
                    assert r['data']['location']==provider.nodes[str(b['reference_node_id'])]['pose']
                else:assert r['error']['code'] in ('ANCHOR_ORPHAN','NEEDS_REVIEW'),r
                assert len(call('query_observations',{'entity_uuid':entity})['items'])==1
                assert call('find_entities',{'query':'anchor-'+str(entry['original_node_id'])})['items'][0]['entity_uuid']==entity
                historical=call('resolve_place',{'entity_uuid':entity,'view':'snapshot','snapshot_id':snapshot})
                assert historical['navigation_ready'] is False and historical['stale'] is True
                resolved.append({**entry,'reference_node_id':b['reference_node_id'],'binding_state':b['state'],
                    'binding_revision':b['binding_revision'],'resolved':r['ok'],
                    'error':None if r['ok'] else r['error']['code'],'location':r['data']['location'] if r['ok'] else None})
            assert service.entities==baseline_entities
            assert all(file_hash(service.root/p)==h for p,h in retained.items())
            stages.append({'stage':stage,'source_db_sha256':index['sha256'],'native_switch_index':record['switch_index'],
                'database_nodes':index['node_count'],'optimized_nodes':len(provider.nodes),'sessions':index['sessions'],
                'cross_session_constraints':len(index['cross_session_links']),'pre_migration_errors':pre,
                'resolved_count':sum(r['resolved'] for r in resolved),'orphan_count':sum(r['binding_state']=='ORPHAN' for r in resolved),
                'content_files_unchanged':len(retained),'all_navigation_ready_false':True,'entities':resolved})
        before_restart=copy.deepcopy(service.anchors);space=service.space
        service.close();service=MaintenanceMemoryService(out/'memory',provider)
        assert service.space==space and service.anchors==before_restart and service.entities==baseline_entities
        assert all(file_hash(service.root/p)==h for p,h in retained.items())
        for entry in entities:assert call('resolve_place',{'entity_uuid':entry['entity_uuid']})['navigation_ready'] is False
        result={'success':True,'case':name,'entity_count':len(entities),'history_events':len(entities),
            'retained_content_files':len(retained),'idempotent_retries':idempotent,'restart_verified':True,
            'historical_snapshot_verified':True,'current_pose_save_rejected':'POSE_STALE','stages':stages,
            'real_id_renumberings_applied':sum(r['status']=='MATCHED' and r['old_node_id']!=r['new_node_id'] for r in all_evidence)}
        write(out/'migration_evidence.json',all_evidence);write(out/'acceptance.json',result)
        return result
    finally:service.close()


def main():
    output=Path(sys.argv[1]).resolve();output.mkdir(parents=True,exist_ok=False)
    source=ROOT/'runs/local_01/inputs/session_A.db';bsource=ROOT/'runs/local_01/inputs/session_B_time_shifted.db'
    remote=ROOT/'runs/server_results';split=remote/'split_01';manifest=load(split/'experiment_manifest.json')
    paths=[source,split/'session_A.db',split/'merged_AB.db',split/'reprocessed_AB.db',split/'reprocessed_AB_skip1.db',split/'merged_AB.db']
    indexes=[inspect_database(p) for p in paths]
    records=[load(split/'snapshots'/f'graph_{i}.json') for i in range(6)]
    assert [d['sha256'] for d in indexes]==[r['sha256'] for r in manifest['switches']]
    for i,d in enumerate(indexes):write(output/f'split_database_{i}.json',d)
    tables=[correspondences(indexes[i-1],indexes[i]) for i in range(1,6)]
    write(output/'split_correspondences.json',tables)
    primary=run_case('split',records,indexes,[16,37,300,357,402],output)
    guided=remote/'guided_01';bi=inspect_database(bsource);merged=inspect_database(guided/'merged_AB.db')
    mapping=correspondences(bi,merged);write(output/'guided_B_to_AB_correspondences.json',mapping)
    secondary=run_case('repeat',
        [load(guided/'snapshots/graph_1.json'),load(guided/'snapshots/graph_2.json')],
        [bi,merged],[16,37,300,357,402],output)
    summary={'success':True,'primary':primary,'supplementary':secondary,
        'guided_all_frame_correspondences':{k:mapping[k] for k in ('matched','renumbered','missing','ambiguous')},
        'limits':['single public 2D bag, no independent multi-day collection','known-area initial prior and continuous odometry',
                  'supplementary repeat uses +86400 second timestamps','native maintenance preserves measured links with -pub_loops',
                  'native core DB switches, no production ROS/Nav2 transaction','offline annotations, not detected physical objects']}
    write(output/'acceptance_summary.json',summary)
    print(json.dumps({'success':True,'primary_counts':[s['resolved_count'] for s in primary['stages']],
        'supplementary_renumberings':secondary['real_id_renumberings_applied'],'all_frame_mapping':summary['guided_all_frame_correspondences']}))

if __name__=='__main__':main()
