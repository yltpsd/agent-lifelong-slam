"""Read-only database evidence and unique sensor-frame correspondence.

Node IDs and spatial proximity are deliberately not matching keys.
"""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import sqlite3
import struct
import zlib


def file_hash(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
    return h.hexdigest()


def payload_hash(blob):
    blob=blob or b''
    try:data=zlib.decompress(blob)
    except zlib.error:data=blob
    return hashlib.sha256(data).hexdigest()


def inspect_database(path):
    path=Path(path).resolve(); result={'path':str(path),'sha256':file_hash(path)}
    with sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True) as db:
        result['integrity']=db.execute('pragma integrity_check').fetchone()[0]
        assert result['integrity']=='ok'
        result['version']=db.execute('select version from Admin').fetchone()[0]
        nodes={}
        for node_id,map_id,weight,stamp,scan,scan_info,calib in db.execute(
                'select n.id,n.map_id,n.weight,n.stamp,d.scan,d.scan_info,d.calibration from Node n left join Data d on n.id=d.id order by n.id'):
            evidence={'stamp_ieee754':struct.pack('>d',stamp).hex(),'scan_payload_sha256':payload_hash(scan),
                      'scan_info_sha256':payload_hash(scan_info),'calibration_sha256':payload_hash(calib)}
            fingerprint=hashlib.sha256(json.dumps(evidence,sort_keys=True).encode()).hexdigest()
            nodes[str(node_id)]={'node_id':node_id,'map_id':map_id,'weight':weight,'stamp':stamp,
                'has_scan':bool(scan),'fingerprint':fingerprint,'frame_evidence':evidence}
        links=list(db.execute('select from_id,to_id,type from Link'))
    result['nodes']=nodes;result['node_count']=len(nodes)
    sessions=defaultdict(list)
    for row in nodes.values():sessions[str(row['map_id'])].append(row['node_id'])
    result['sessions']={k:len(v) for k,v in sessions.items()}
    cross={(min(a,b),max(a,b),typ) for a,b,typ in links if str(a) in nodes and str(b) in nodes
           and nodes[str(a)]['map_id']!=nodes[str(b)]['map_id']}
    result['cross_session_links']=[list(v) for v in sorted(cross)]
    adjacency={int(i):set() for i in nodes}
    for a,b,_ in links:
        if a in adjacency and b in adjacency:adjacency[a].add(b);adjacency[b].add(a)
    remaining=set(adjacency);components=[]
    while remaining:
        component={next(iter(remaining))}; queue=list(component)
        while queue:
            for other in adjacency[queue.pop()]-component:component.add(other);queue.append(other)
        remaining-=component;components.append(sorted(component))
    result['components']=components
    return result


def correspondences(old,new):
    index=defaultdict(list)
    for row in new['nodes'].values():
        if row['has_scan']:index[row['fingerprint']].append(row['node_id'])
    rows={}
    for node_id,node in old['nodes'].items():
        matches=index.get(node['fingerprint'],[]) if node['has_scan'] else []
        status='MATCHED' if len(matches)==1 else 'MISSING' if not matches else 'AMBIGUOUS'
        rows[node_id]={'old_node_id':int(node_id),'new_node_id':matches[0] if status=='MATCHED' else None,
            'status':status,'candidates':matches,'frame_evidence':node['frame_evidence'],
            'basis':'identical observation timestamp, scan payload, scan local transform and calibration'}
    return {'old_database_sha256':old['sha256'],'new_database_sha256':new['sha256'],'rows':rows,
            'matched':sum(r['status']=='MATCHED' for r in rows.values()),
            'renumbered':sum(r['status']=='MATCHED' and r['old_node_id']!=r['new_node_id'] for r in rows.values()),
            'missing':sum(r['status']=='MISSING' for r in rows.values()),
            'ambiguous':sum(r['status']=='AMBIGUOUS' for r in rows.values())}
