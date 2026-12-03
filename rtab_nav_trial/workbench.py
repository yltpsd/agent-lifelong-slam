"""Gazebo receipts through the original review saga and recorded-map publisher."""
import json
import time
from pathlib import Path

from agent_publication.coordinator import provider_for
from agent_review.reconcile import ReviewCoordinator, ReviewRuntime
from agent_runtime.common import require, digest, encode
from agent_runtime.runtime import TERMINAL
from gazebo_trial.adapter import GazeboInspector, GazeboRuntime
from memory_v2.geometry import compose, inverse
from multisession.snapshot_provider import DatabaseSnapshotProvider
from rtab_live.workbench import RTABWorkbench
from rtab_replay.provider import native_pose
from workbench.core import uid, now


class OnlineGeometry(DatabaseSnapshotProvider):
    def __init__(self, snapshot, simulator):
        super().__init__()
        self.__dict__.update(snapshot.__dict__)
        self.simulator = simulator

    def observation(self):
        try:
            observation = json.loads((self.simulator.root.parent / 'localization.json').read_text())
            if (observation['ready'] and 0 <= time.monotonic() - observation['observed_monotonic'] < 2
                    and observation['db_lineage'] == self.context['db_lineage']
                    and observation['run_id'] == self.simulator.health().get('run_id')):
                return observation
        except (OSError, ValueError, KeyError):
            pass
        return None

    def read_context(self, *args, **kwargs):
        context = super().read_context(*args, **kwargs)
        observation = self.observation() if context['view'] == 'current' else None
        if observation:
            context.update(localization_valid=True, live_robot_pose_available=True,
                           robot_pose=native_pose(observation['map_to_base']['transform']),
                           map_to_odom=native_pose(observation['map_to_odom']['transform']),
                           pose_stamp_ns=str(observation['native_match']['stamp_ns']))
        return context

    def verify_approach(self, context, candidate):
        self.assert_context(context)
        if not context['localization_valid'] or not self.observation() or context['view'] != 'current':
            return False
        grid = json.loads((self.simulator.root.parent / 'nav_grid.json').read_text())
        return self.verify_grid_approach(grid, candidate)

    @staticmethod
    def verify_grid_approach(grid, candidate):
        if grid['header']['frame_id'] != 'map':
            return False
        import math
        info = grid['info']
        offset = compose(inverse(native_pose(info['origin'])), candidate)['translation_xyz_m']
        x, y = (math.floor(value / info['resolution']) for value in offset[:2])
        if not (0 <= x < info['width'] and 0 <= y < info['height']):
            return False
        return grid['data'][y * info['width'] + x] == 0  # Nav2 applies the robot footprint and plans the route.


class GazeboReviewRuntime(ReviewRuntime):
    inspection_evidence = GazeboRuntime.inspection_evidence
    inspection_source = GazeboRuntime.inspection_source


class NavigationCoordinator(ReviewCoordinator):
    review_map_kind = 'recorded'
    review_runtime = GazeboReviewRuntime

    def __init__(self, root, simulator_root):
        self.simulator_root = Path(simulator_root)
        super().__init__(root)

    def open_review_inspector(self):
        if (self.simulator_root / 'effects.sqlite').is_file():
            return GazeboInspector(self.simulator_root)
        return None

    def runtime(self, pointer, folder, receipts=True):
        inspector = GazeboInspector(self.simulator_root)
        inspector.receipts_visible = receipts
        try:
            provider = OnlineGeometry(provider_for(pointer['map'],self.root), inspector)
            return GazeboRuntime(folder, provider=provider, mode='SIMULATION', inspector=inspector), inspector
        except BaseException:
            inspector.close()
            raise

    def _quiesce(self, transaction, receipts):
        runtime, inspector = self.runtime(transaction['previous'], self.directory(transaction['previous']), receipts)
        try:
            checks = []
            for row in runtime.db.execute('SELECT data FROM tasks').fetchall():
                task = json.loads(row['data'])
                if task['state'] in TERMINAL:
                    continue
                if task['partial_results'] and not task.get('memory_request_id'):
                    return False, 'WAITING_REVIEW', checks
                action = task.get('action_id')
                if not action or task.get('memory_request_id'):
                    return False, 'WAITING_TASK', checks
                receipt = inspector.query(action)
                if receipt is None or receipt['state'] == 'RUNNING':
                    return False, 'WAITING_RECEIPTS', checks
                # The requested switch fences dispatch while the original goal drains under the old map.
                # Only a verified success is eligible for this acceptance path.
                if receipt['state'] != 'SUCCEEDED':
                    return False, 'WAITING_TASK', checks
                require(receipt['evidence_class'] == runtime.inspection_evidence and receipt['dispatches'] == 1
                        and receipt['goal_uuid'] and receipt['result']['nav2_status'] == 4, 'RECEIPT_CONFLICT')
                with runtime.db:
                    runtime.db.execute('UPDATE actions SET state=?, receipt=? WHERE id=?', ('SUCCEEDED', encode(receipt), action))
                    runtime.db.execute('UPDATE outbox SET state=?, receipt=? WHERE id=?', ('RECONCILED', encode(receipt), action))
                    task['partial_results'].append(receipt)
                    task['action_id'] = None
                    runtime._save(task, 'completion_waits_for_map_review')
                return False, 'WAITING_REVIEW', checks
            return True, None, checks
        finally:
            runtime.close()
            inspector.close()


class NavigationWorkbench(RTABWorkbench):
    supports_simulation = True

    def coordinator(self, sid):
        if sid not in self.coords:
            self.coords[sid] = NavigationCoordinator(self._space(sid)['root'], self.root.parent / 'sim')
        return self.coords[sid]

    def create_space(self, label, review_fixture=False):
        sid, cid = uid(), uid()
        path = self.root / 'spaces' / sid / 'publication'
        coordinator = NavigationCoordinator(path, self.root.parent / 'sim')
        try:
            coordinator.initialize(self.root.parent / 'memory_seed', self.spec('A_rebuilt'))
        finally:
            coordinator.close()
        with self.db:
            self.db.execute('INSERT INTO spaces VALUES(?,?,?,?)', (sid, 'RTAB 与 Nav2 仿真', 0, str(path)))
            self.db.execute('INSERT INTO conversations VALUES(?,?,?,?)', (cid, sid, '仿真验收', now()))
        return {'space_id': sid, 'conversation_id': cid}

    def spec(self, map_name):
        return {'kind': 'recorded', 'manifest': str(self.root.parent / 'catalog' / (map_name + '_manifest.json'))}

    def review_enabled(self, sid):
        return True

    def publish_map(self, sid, name, request_id, expected_revision):
        require(name == 'A' and type(expected_revision) is int and expected_revision > 0
                and isinstance(request_id, str) and 0 < len(request_id) <= 128, 'INVALID_ARGUMENT')
        coordinator = self.coordinator(sid)
        fingerprint = digest([sid, name, expected_revision])
        row = self.db.execute('SELECT * FROM map_operations WHERE id=?', (request_id,)).fetchone()
        if row:
            require(row['fingerprint'] == fingerprint, 'IDEMPOTENCY_KEY_REUSED')
            if row['response']:
                return json.loads(row['response'])
        phase, transaction = coordinator._phase()
        pointer = coordinator.pointer()
        spec = self.spec(name)
        if row is None:
            require(phase == 'ACTIVE' and pointer['revision'] == expected_revision, 'REVISION_CONFLICT')
            with self.db:
                self.db.execute('INSERT INTO map_operations VALUES(?,?,?,NULL)', (request_id, fingerprint, encode(spec)))
        elif phase == 'ACTIVE' and pointer['map'] == spec and pointer['revision'] == expected_revision + 1:
            result = {'published': True, 'descriptor': pointer}
            with self.db:
                self.db.execute('UPDATE map_operations SET response=? WHERE id=?', (encode(result), request_id))
            return result
        elif phase == 'WAITING_REVIEW':
            require(transaction['candidate']['map'] == spec, 'REVISION_CONFLICT')
            return {'published': False, 'reason': 'WAITING_REVIEW'}
        self._drop_runtime(sid)
        return coordinator.publish(spec)

    def state(self, cid=None):
        value = super().state(cid)
        if value['publication']['business_ready']:
            runtime = self.runtime(value['conversation']['space'])
            observation = runtime.provider.observation()
            value['simulation'] = {'ready': bool(observation), 'fresh': bool(observation),
                                   'native_localization': observation}
        return value
