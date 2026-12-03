import json
import math
import sqlite3
import time
from pathlib import Path
from agent_runtime import Runtime
from agent_runtime.common import require, digest, encode
from memory_v2.geometry import FakeGeometryProvider, pose


class GazeboInspector:
    kind = 'GAZEBO_SIM'
    idempotent = True

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.receipts_visible = True
        self.db = sqlite3.connect(self.root / 'effects.sqlite', timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS effects(
            id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
            state TEXT NOT NULL, result TEXT, goal_uuid TEXT, dispatches INTEGER DEFAULT 0,
            cancel_requested INTEGER DEFAULT 0, created REAL, updated REAL);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, action_id TEXT, event TEXT, detail TEXT, stamp REAL);
        ''')

    def health(self):
        try:
            value = json.loads((self.root / 'health.json').read_text())
            value['fresh'] = 0 <= time.monotonic() - value['monotonic_stamp'] < 3
            return value
        except (OSError, ValueError, KeyError):
            return {'fresh': False, 'ready': False}

    @property
    def available(self):
        h = self.health()
        return bool(h['fresh'] and h.get('ready'))

    def event(self, aid, event, detail=None):
        self.db.execute('INSERT INTO events(action_id,event,detail,stamp) VALUES(?,?,?,?)',
                        (aid, event, encode(detail), time.time()))

    def submit(self, action_id, payload):
        old = self.db.execute('SELECT fingerprint FROM effects WHERE id=?', (action_id,)).fetchone()
        if old:
            require(old[0] == digest(payload), 'IDEMPOTENCY_KEY_REUSED')
            return self.query(action_id)
        require(self.available, 'CAPABILITY_UNAVAILABLE')
        require(payload.get('execution_mode') == 'SIMULATION', 'NOT_AUTHORIZED')
        target = payload['target_pose']['translation_xyz_m']
        require(len(target) == 3 and all(math.isfinite(x) for x in target) and abs(target[0]) < 8 and abs(target[1]) < 8, 'INVALID_ARGUMENT')
        h = self.health()
        bound = dict(payload, simulator_run=h['run_id'])
        with self.db:
            self.db.execute('INSERT INTO effects(id,fingerprint,payload,state,created,updated) VALUES(?,?,?,?,?,?)',
                            (action_id, digest(payload), encode(bound), 'PREPARED', time.time(), time.time()))
            self.event(action_id, 'accepted', {'simulator_run': h['run_id']})
        return self.query(action_id)

    def query(self, action_id):
        if not self.receipts_visible:
            return None
        row = self.db.execute('SELECT * FROM effects WHERE id=?', (action_id,)).fetchone()
        if not row:
            return {'action_id': action_id, 'state': 'NOT_FOUND'}
        if row['state'] == 'UNKNOWN':
            return None
        state = row['state'] if row['state'] in ('SUCCEEDED', 'FAILED', 'CANCELLED') else 'RUNNING'
        return {'action_id': action_id, 'state': state, 'evidence_class': self.kind,
                'result': json.loads(row['result']) if row['result'] else None,
                'goal_uuid': row['goal_uuid'], 'dispatches': row['dispatches']}

    def cancel(self, action_id):
        row = self.db.execute('SELECT state,cancel_requested FROM effects WHERE id=?', (action_id,)).fetchone()
        if row and row[0] not in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
            with self.db:
                self.db.execute('UPDATE effects SET cancel_requested=1 WHERE id=?', (action_id,))
                if row[0] == 'PREPARED':
                    self.db.execute("UPDATE effects SET state='CANCELLED' WHERE id=?", (action_id,))
                if not row[1]:self.event(action_id, 'cancel_requested')
        return self.query(action_id)

    def close(self):
        self.db.close()


class GazeboRuntime(Runtime):
    inspection_evidence = 'GAZEBO_SIM'
    inspection_source = 'simulator:gazebo-nav2'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for state in ('WAITING_CAPABILITY', 'NEEDS_REVALIDATION'):
            self.transitions[('RECOVERING', 'restore_' + state)] = state

    def _receipt(self, task):
        receipt = super()._receipt(task)
        if receipt and receipt['state'] != 'NOT_FOUND':
            require(receipt['action_id'] == task['action_id'] and receipt['evidence_class'] == self.inspection_evidence, 'EVIDENCE_REQUIRED')
        return receipt

    def tick(self, task_id):
        task = self.task(task_id)
        if task['state'] == 'RUNNING' and task.get('action_id'):
            receipt = self._receipt(task)
            if receipt and receipt['state'] == 'FAILED':
                with self.db:
                    task['error'] = 'SIM_NAVIGATION_FAILED'
                    task['partial_results'].append(receipt)
                    self.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?', ('FAILED', encode(receipt), task['action_id']))
                    self.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?', ('ACKNOWLEDGED', encode(receipt), task['action_id']))
                    self._move(task, 'confirmed_failure')
                return self._public_task(task)
        return super().tick(task_id)

    def _cancel_step(self, task):
        if task.get('action_id'):
            receipt = self.inspector.cancel(task['action_id'])
            if receipt is None or receipt['state'] == 'RUNNING':
                return  # Wait for a terminal Nav2 result; a cancel request is not success.
            if receipt['state'] == 'SUCCEEDED':
                require(receipt['evidence_class'] == self.inspection_evidence, 'EVIDENCE_REQUIRED')
        return super()._cancel_step(task)

    def _invalidate_action(self, task, event):
        if task.get('action_id'):
            receipt = self.inspector.cancel(task['action_id'])
            if receipt is None or receipt['state'] == 'RUNNING':
                task.update(recovery_from='RUNNING', invalidate_event=event, error='EFFECT_UNKNOWN')
                self._move(task, 'restart_or_unknown_effect')
                return
        return super()._invalidate_action(task, event)

    def _recover_step(self, task):
        if task.get('recovery_from') in ('WAITING_CAPABILITY', 'NEEDS_REVALIDATION') and not task.get('memory_request_id'):
            self._move(task, 'restore_' + task['recovery_from'])
            return
        if task.get('invalidate_event') and task.get('action_id'):
            receipt = self._receipt(task)
            if receipt is None or receipt['state'] == 'RUNNING':
                return
        return super()._recover_step(task)


class SimulatorGeometry(FakeGeometryProvider):
    """Known simulator world anchor. This stage does not claim RTAB localization."""
    def __init__(self, inspector):
        self.inspector = inspector
        super().__init__({
            'map_uuid': 'gazebo-room-v1', 'db_lineage': 'gazebo-known-world',
            'graph_revision': '1', 'published_revision': '1', 'alignment_epoch': '1',
            'pose_stamp_ns': '1800000000000000000', 'reference_node_id': 1,
            'robot_pose': pose(), 'localization_valid': False, 'approach_verified': True,
            'policy': {'max_pose_age_ns': '500000000', 'max_offset_m': 8.0}},
            {'1': {'pose': pose(), 'trusted': True}})

    def read_context(self, *args, **kwargs):
        self.context['localization_valid'] = self.inspector.available
        return super().read_context(*args, **kwargs)
