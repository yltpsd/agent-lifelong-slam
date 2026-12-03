"""Create a small synthetic map catalogue for local MCP and operator tests."""
import argparse
import getpass
import json
from pathlib import Path
import sqlite3
import uuid

from agent_runtime import Runtime
from multisession.database import file_hash, inspect_database
from multisession.maintenance import MaintenanceMemoryService
from agent_lifecycle.bridge import load_provider


REPORT = '合成验收原文：配电柜旁有漏水，尚未核实来源。'


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def map_files(root, name, ids, epoch):
    database = root / 'maps' / (name + '.db')
    with sqlite3.connect(database) as db:
        db.executescript('''CREATE TABLE Admin(version TEXT);
            INSERT INTO Admin VALUES('synthetic-agent-test');
            CREATE TABLE Node(id INTEGER,map_id INTEGER,weight INTEGER,stamp REAL);
            CREATE TABLE Data(id INTEGER,scan BLOB,scan_info BLOB,calibration BLOB);
            CREATE TABLE Link(from_id INTEGER,to_id INTEGER,type INTEGER);''')
        for node in ids:
            db.execute('INSERT INTO Node VALUES(?,?,?,?)', (node,0,0,1.0))
            db.execute('INSERT INTO Data VALUES(?,?,?,?)', (node,b'synthetic-scan',b'synthetic-info',b'synthetic-calibration'))
        db.executemany('INSERT INTO Link VALUES(?,?,0)', zip(ids,ids[1:]))
    index = inspect_database(database)
    index_file = root / 'indexes' / (name + '.json')
    graph_file = root / 'graphs' / (name + '.json')
    save(index_file,index)
    header = {'frame_id':'map','stamp':{'sec':1,'nanosec':0}}
    identity = {'translation':dict(x=0.,y=0.,z=0.),'rotation':dict(x=0.,y=0.,z=0.,w=1.)}
    poses = [{'position':dict(x=float(i)*4.,y=0.,z=0.),'orientation':identity['rotation']} for i in range(len(ids))]
    links = [{'from_id':a,'to_id':b,'type':0,'transform':identity,
              'information':[1. if i%7==0 else 0. for i in range(36)]} for a,b in zip(ids,ids[1:])]
    save(graph_file, {'backend_api':'Rtabmap::close/init/getGraph','optimized':True,'global_map':True,
        'live_robot_pose_available':False,'switch_index':epoch,'fixture':True,
        'graph':dict(header=header,poses_id=ids,poses=poses,links=links,map_to_odom=identity)})
    manifest = root / 'catalog' / (name + '_manifest.json')
    save(manifest, {'database':str(database),'database_sha256':index['sha256'],
        'index':str(index_file),'index_sha256':file_hash(index_file),
        'graph':str(graph_file),'graph_sha256':file_hash(graph_file),'epoch':epoch,'map_uuid':'synthetic-agent-site'})
    return manifest


def prepare(root):
    root=Path(root).resolve()
    root.mkdir(parents=True,exist_ok=False)
    for name in ('maps','graphs','indexes','catalog'):
        (root/name).mkdir()
    first=map_files(root,'A',[1],1)
    map_files(root,'B',[10,11],2)
    subject='test-ui:'+getpass.getuser()
    runtime=Runtime(root/'memory_seed')
    try:
        context=runtime.begin_turn(subject)
        reply=runtime.invoke({'name':'start_task','arguments':{'template_id':'register_place','target_query':'配电柜'}},
                             context,request_id=str(uuid.uuid4()))
        entity=runtime.run_until_wait(reply['data']['task_id'])['entity_uuid']
        ref=runtime.invoke({'name':'find_places','arguments':{'query':'配电柜'}},context)['data']['items'][0]['place_ref']
        message=runtime.add_user_message(context,REPORT,True)
        accepted=runtime.invoke({'name':'record_user_report','arguments':{'place_ref':ref,'message_ref':message}},
                                context,request_id=str(uuid.uuid4()))
        task=runtime.run_until_wait(accepted['data']['task_id'])
        assert task['state']=='SUCCEEDED'
    finally:
        runtime.close()
    provider=load_provider(first)
    memory=MaintenanceMemoryService(root/'memory_seed/memory',provider)
    try:
        memory.annotate_keyframe(entity,1,provider.context['db_lineage'],str(uuid.uuid4()),
                                 memory.entity(entity)['entity_revision'])
    finally:
        memory.close()
    save(root/'fixture.json',{'source':'SYNTHETIC_ACCEPTANCE','entity_uuid':entity,'report':REPORT,
                               'report_id':task['result']['report_id']})
    return root


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    print(prepare(parser.parse_args().root))
