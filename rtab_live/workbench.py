"""Reuse the offline workbench and C4 publication against real RTAB snapshots."""
import json
from pathlib import Path
from agent_runtime.common import require,digest,encode
from workbench.core import Workbench,uid,now
from agent_review.reconcile import ReviewCoordinator


class RTABWorkbench(Workbench):
    def catalogue(self):
        folder=self.root.parent/'catalog'
        return {path.name.removesuffix('_manifest.json'):path for path in sorted(folder.glob('*_manifest.json'))
                if path.is_file() and not path.is_symlink()}

    def create_space(self,label,review_fixture=False):
        require(not review_fixture,'NOT_AUTHORIZED')
        sid=uid();path=self.root/'spaces'/sid/'publication'
        maps=self.catalogue()
        require(bool(maps),'MAP_CATALOGUE_EMPTY')
        manifest=maps.get('A',next(iter(maps.values())))
        coordinator=ReviewCoordinator(path)
        coordinator.initialize(self.root.parent/'memory_seed',{'kind':'recorded','manifest':str(manifest)})
        coordinator.close();cid=uid()
        with self.db:
            self.db.execute('INSERT INTO spaces VALUES(?,?,?,?)',(sid,'RTAB 仿真地图快照',0,str(path)))
            self.db.execute('INSERT INTO conversations VALUES(?,?,?,?)',(cid,sid,'RTAB 记忆会话',now()))
        return {'space_id':sid,'conversation_id':cid}

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.db.execute('CREATE TABLE IF NOT EXISTS map_operations(id TEXT PRIMARY KEY,fingerprint TEXT,payload TEXT,response TEXT)')
        self.db.commit()

    def publish_map(self,sid,name,request_id,expected_revision):
        require(isinstance(name,str) and name in self.catalogue() and isinstance(request_id,str) and 0<len(request_id)<=128
                and type(expected_revision)is int and expected_revision>0,'INVALID_ARGUMENT')
        payload={'space':sid,'map':name,'revision':expected_revision};fingerprint=digest(payload)
        row=self.db.execute('SELECT * FROM map_operations WHERE id=?',(request_id,)).fetchone()
        if row:
            require(row['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
            if row['response']:return json.loads(row['response'])
        coordinator=self.coordinator(sid);status=coordinator.status()
        if not row:
            require(status['business_ready'] and status['published']['revision']==expected_revision,'REVISION_CONFLICT')
            with self.db:self.db.execute('INSERT INTO map_operations VALUES(?,?,?,NULL)',(request_id,fingerprint,encode(payload)))
        self._drop_runtime(sid)
        manifest=self.catalogue()[name]
        result=coordinator.publish({'kind':'recorded','manifest':str(manifest)})
        if result['published']:
            with self.db:self.db.execute('UPDATE map_operations SET response=? WHERE id=?',(encode(result),request_id))
        return result

    def state(self,cid=None):
        value=super().state(cid);sid=value['conversation']['space'];coordinator=self.coordinator(sid)
        manifest=Path(coordinator.status()['published']['map']['manifest'])
        value['rtab_catalogue']={'active':manifest.name.removesuffix('_manifest.json'),'maps':list(self.catalogue()),
            'scope':'IMMUTABLE_NATIVE_RTAB_SNAPSHOT','live_navigation':False}
        return value
