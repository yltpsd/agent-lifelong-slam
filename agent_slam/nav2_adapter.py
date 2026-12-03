"""Nav2 execution boundary validated against the existing quadruped gate schema."""
import json
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time
import uuid

from agent_runtime.common import RuntimeErrorA1, digest, encode, require
from gazebo_trial.adapter import GazeboInspector, GazeboRuntime
from memory_v2.geometry import validate
from memory_v2.persistence import atomic

from .go2_contract.gate_contract import GateTracker, GateError


EVIDENCE = 'NAV2_SIM'
MAP_KEYS = ('map_uuid','db_lineage','published_revision','alignment_epoch','graph_revision')
IDENTIFIER = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')


def configuration(path):
    value=json.loads(Path(path).read_text(encoding='utf-8'))
    require(isinstance(value,dict),'INVALID_ARGUMENT')
    require(value.get('execution_mode')=='SIMULATION','NOT_AUTHORIZED')
    for field in ('executor_session','robot_session','robot_map_id'):
        require(isinstance(value.get(field),str) and IDENTIFIER.fullmatch(value[field]) is not None,'INVALID_ARGUMENT')
    sha=value.get('robot_manifest_sha256')
    require(isinstance(sha,str) and re.fullmatch(r'[0-9a-f]{64}',sha) is not None,'INVALID_ARGUMENT')
    epoch=value.get('robot_alignment_epoch')
    require(isinstance(epoch,int) and not isinstance(epoch,bool) and epoch>=0,'INVALID_ARGUMENT')
    require(isinstance(value.get('map_context'),dict) and set(value['map_context'])==set(MAP_KEYS),'INVALID_ARGUMENT')
    require(all(isinstance(v,str) and v for v in value['map_context'].values()),'INVALID_ARGUMENT')
    value['map_epoch']=digest(dict(value['map_context'],execution_session=value['executor_session']))
    return value


class Nav2Inspector(GazeboInspector):
    """Use the durable receipt store with an independent execution identity."""
    kind=EVIDENCE

    def __init__(self,root,monotonic=time.monotonic):
        self.monotonic=monotonic
        super().__init__(root)
        try:
            self.db.execute('CREATE TABLE IF NOT EXISTS executor_meta(key TEXT PRIMARY KEY,value TEXT)')
            old=self.db.execute("SELECT value FROM executor_meta WHERE key='kind'").fetchone()
            if old is None:
                require(self.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0]==0,'EXECUTOR_IDENTITY_MISMATCH')
                with self.db:
                    self.db.execute('INSERT INTO executor_meta VALUES(?,?)',('kind',self.kind))
            else:
                require(old[0]==self.kind,'EXECUTOR_IDENTITY_MISMATCH')
        except BaseException:
            self.close()
            raise

    def config(self):
        return configuration(self.root/'executor.json')

    def health(self):
        try:
            health=json.loads((self.root/'health.json').read_text(encoding='utf-8'))
            require(isinstance(health,dict),'INVALID_ARGUMENT')
            config=self.config()
            health['fresh']=0 <= self.monotonic()-health['monotonic_stamp'] < 3
        except (OSError,ValueError,TypeError,KeyError,RuntimeErrorA1):
            return {'fresh':False,'ready':False}
        if health.get('config_sha256')!=digest(config) or health.get('evidence_class')!=self.kind:
            return {'fresh':False,'ready':False}
        return health

    def submit(self,action_id,payload):
        old=self.db.execute('SELECT fingerprint FROM effects WHERE id=?',(action_id,)).fetchone()
        if old:
            require(old[0]==digest(payload),'IDEMPOTENCY_KEY_REUSED')
            return self.query(action_id)
        config=self.config()
        require(self.available,'CAPABILITY_UNAVAILABLE')
        require(payload.get('execution_mode')=='SIMULATION','NOT_AUTHORIZED')
        require(payload.get('map_epoch')==config['map_epoch'],'MAP_VERSION_MISMATCH')
        validate(payload['target_pose'])
        bound=dict(payload,executor_session=config['executor_session'])
        with self.db:
            self.db.execute('INSERT INTO effects(id,fingerprint,payload,state,created,updated) VALUES(?,?,?,?,?,?)',
                (action_id,digest(payload),encode(bound),'PREPARED',time.time(),time.time()))
            self.event(action_id,'accepted',{'executor_session':config['executor_session']})
        return self.query(action_id)


class Nav2Runtime(GazeboRuntime):
    inspection_evidence=EVIDENCE
    inspection_source='nav2:quadruped-adapter-simulation'

    def tick(self,task_id):
        task=self.task(task_id)
        if task['state']=='RUNNING' and task.get('action_id'):
            receipt=self._receipt(task)
            if receipt and receipt['state']=='CANCELLED':
                # The action server can cancel independently of the user's task.
                # Keep the native receipt when the requested navigation did not complete.
                with self.db:
                    task['error']='ACTION_CANCELLED'
                    task['partial_results'].append(receipt)
                    self.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?',('CANCELLED',encode(receipt),task['action_id']))
                    self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('ACKNOWLEDGED',encode(receipt),task['action_id']))
                    self._move(task,'confirmed_failure')
                return self._public_task(task)
        return super().tick(task_id)

    def _public_task(self,task):
        result=super()._public_task(task)
        receipts=[item for item in task['partial_results'] if item.get('evidence_class')==self.inspection_evidence]
        if receipts:
            receipt=receipts[-1];native=receipt.get('result') or {}
            result['execution_result']={key:receipt.get(key) for key in ('action_id','state','goal_uuid','dispatches','evidence_class')}
            result['execution_result'].update({key:native.get(key) for key in ('nav2_status','executor_session','equipment_observed')})
        return result

    def __init__(self,*args,**kwargs):
        root=Path(args[0] if args else kwargs['root'])
        database=root/'tasks.sqlite'
        if database.is_file() and database.stat().st_size:
            with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                previous=db.execute("SELECT value FROM meta WHERE key='executor_kind'").fetchone()
                if previous:
                    require(previous[0]==self.inspection_evidence,'EXECUTOR_IDENTITY_MISMATCH')
                else:
                    require(db.execute('SELECT COUNT(*) FROM actions').fetchone()[0]==0,'EXECUTOR_IDENTITY_MISMATCH')
        super().__init__(*args,**kwargs)
        try:
            previous=self.db.execute("SELECT value FROM meta WHERE key='executor_kind'").fetchone()
            if previous:
                require(previous[0]==self.inspection_evidence,'EXECUTOR_IDENTITY_MISMATCH')
            else:
                require(self.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0]==0,'EXECUTOR_IDENTITY_MISMATCH')
                with self.db:
                    self.db.execute('INSERT INTO meta VALUES(?,?)',('executor_kind',self.inspection_evidence))
        except BaseException:
            self.close()
            raise


class Nav2Executor:
    """Pure execution engine. A transport supplies send, query and cancel calls."""
    def __init__(self,store,transport,monotonic=time.monotonic):
        self.store=store
        self.transport=transport
        self.monotonic=monotonic
        self.config=store.config()
        self.gate=GateTracker(expected_session_id=self.config['robot_session'],
            expected_map_id=self.config['robot_map_id'],expected_manifest_sha256=self.config['robot_manifest_sha256'],
            monotonic=monotonic)
        self.pending=set()
        self.cancel_pending=set()
        self.pose_stamp_ns=None
        with store.db:
            store.db.execute("UPDATE effects SET state='UNKNOWN' WHERE state IN ('SENDING','RUNNING')")
            store.db.execute("UPDATE effects SET state='CANCELLED' WHERE state='PREPARED' AND dispatches=0 AND json_extract(payload,'$.executor_session')!=?",(self.config['executor_session'],))

    def update_gate(self,payload):
        if isinstance(payload,dict) and payload.get('alignment_epoch')!=self.config['robot_alignment_epoch']:
            self.gate.invalidate('localization alignment epoch differs from the approved executor configuration')
            raise GateError(self.gate.failure_reason)
        result=self.gate.update(payload)
        value=payload.get('pose_unix_ns')
        self.pose_stamp_ns=value if isinstance(value,int) and not isinstance(value,bool) and value>0 else None
        return result

    def ready(self):
        try:
            return (self.store.config()==self.config and self.gate.snapshot()['reliable']
                    and self.pose_stamp_ns is not None and self.transport.ready())
        except (OSError,ValueError,RuntimeErrorA1):
            return False

    def health(self):
        result={'monotonic_stamp':self.monotonic(),'ready':self.ready(),
                'evidence_class':self.store.kind,'config_sha256':digest(self.config),
                'executor_session':self.config['executor_session'],'map_epoch':self.config['map_epoch'],
                'map_context':self.config['map_context'],'gate':self.gate.snapshot(),
                'pose_stamp_ns':self.pose_stamp_ns,'equipment_observed':False}
        atomic(self.store.root/'health.json',encode(result).encode())
        return result

    def finish(self,action_id,status,rejected=False):
        self.pending.discard(action_id)
        if status not in (4,5,6):
            with self.store.db:
                self.store.db.execute("UPDATE effects SET state='UNKNOWN' WHERE id=? AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED')",(action_id,))
            return
        state={4:'SUCCEEDED',5:'CANCELLED',6:'FAILED'}[status]
        row=self.store.db.execute('SELECT * FROM effects WHERE id=?',(action_id,)).fetchone()
        require(row is not None and row['dispatches']==1,'RECEIPT_CONFLICT')
        if row['state'] in ('SUCCEEDED','CANCELLED','FAILED'):
            require(row['state']==state,'RECEIPT_CONFLICT')
            return
        payload=json.loads(row['payload'])
        result={'nav2_status':None if rejected else status,'evidence_class':self.store.kind,'equipment_observed':False,
                'executor_session':payload['executor_session'],'map_epoch':payload['map_epoch'],
                'goal_uuid':row['goal_uuid'],'goal_rejected':rejected,
                'text':'Nav2 未接受该目标。' if rejected else 'Nav2 仿真导航终态为 '+state+'，设备状态未观测。'}
        with self.store.db:
            changed=self.store.db.execute("UPDATE effects SET state=?,result=?,updated=? WHERE id=? AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                                     (state,encode(result),time.time(),action_id)).rowcount
            if changed:
                self.store.event(action_id,'nav2_goal_rejected' if rejected else 'nav2_terminal_result',result)
            else:
                actual=self.store.db.execute('SELECT state FROM effects WHERE id=?',(action_id,)).fetchone()[0]
                require(actual==state,'RECEIPT_CONFLICT')

    def _accepted(self,action_id,accepted):
        if accepted:
            with self.store.db:
                self.store.db.execute("UPDATE effects SET state='RUNNING' WHERE id=? AND state='SENDING'",(action_id,))
                self.store.event(action_id,'nav2_accepted')
        else:
            self.finish(action_id,6,rejected=True)

    def step(self):
        ready=self.ready()
        rows=self.store.db.execute("SELECT * FROM effects WHERE state NOT IN ('SUCCEEDED','FAILED','CANCELLED') ORDER BY created").fetchall()
        current=[row for row in rows if json.loads(row['payload'])['executor_session']==self.config['executor_session']]
        for row in current:
            action_id=row['id']
            payload=json.loads(row['payload'])
            cancel=row['cancel_requested'] or not ready or payload['map_epoch']!=self.config['map_epoch']
            if row['state']=='PREPARED' and cancel:
                self.store.cancel(action_id)
                continue
            if row['goal_uuid'] and cancel and action_id not in self.cancel_pending:
                self.store.cancel(action_id)
                if self.transport.cancel(row['goal_uuid']):
                    self.cancel_pending.add(action_id)
            if action_id in self.pending:
                continue
            if row['state']=='UNKNOWN' and row['goal_uuid']:
                self.pending.add(action_id)
                try:
                    queued=self.transport.query(row['goal_uuid'],lambda code,aid=action_id:self.finish(aid,code))
                    if queued:
                        with self.store.db:self.store.event(action_id,'nav2_result_query',{'goal_uuid':row['goal_uuid']})
                    if not queued:self.pending.discard(action_id)
                except Exception:
                    self.finish(action_id,0)
                continue
            if row['state']!='PREPARED' or not ready or any(x['state'] in ('SENDING','RUNNING','UNKNOWN') for x in current):
                continue
            goal=str(uuid.uuid5(uuid.NAMESPACE_URL,'agent-slam-nav2:'+action_id))
            with self.store.db:
                changed=self.store.db.execute("UPDATE effects SET state='SENDING',goal_uuid=?,dispatches=1 WHERE id=? AND state='PREPARED' AND dispatches=0",(goal,action_id)).rowcount
                if changed:self.store.event(action_id,'nav2_send_intent',{'goal_uuid':goal})
            if not changed:
                continue
            self.pending.add(action_id)
            try:
                self.transport.send(goal,payload['target_pose'],
                    lambda accepted,aid=action_id:self._accepted(aid,accepted),
                    lambda code,aid=action_id:self.finish(aid,code))
            except Exception:
                self.finish(action_id,0)
            break
