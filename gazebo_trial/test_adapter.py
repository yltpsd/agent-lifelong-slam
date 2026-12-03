import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from agent_runtime import Runtime, RuntimeErrorA1
from agent_runtime.common import encode
from memory_v2.geometry import pose
from .adapter import GazeboInspector, GazeboRuntime, SimulatorGeometry


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.adapter = GazeboInspector(self.root / 'sim')
        self.health()
        self.runtime = GazeboRuntime(self.root / 'runtime', mode='SIMULATION', inspector=self.adapter,
                                     provider=SimulatorGeometry(self.adapter))
        result = self.call('start_task', {'template_id': 'register_place', 'target_query': '仿真点'})
        entity = self.runtime.run_until_wait(result['data']['task_id'])['entity_uuid']
        self.runtime.provider.context['robot_pose'] = pose((3., 0., 0.))
        self.runtime._memory_call('save_place', {'entity_uuid': entity, 'expected_entity_revision': 1,
            'sample_time_ns': self.runtime.provider.context['pose_stamp_ns']}, str(uuid.uuid4()))

    def health(self, age=0):
        (self.adapter.root / 'health.json').write_text(encode({'stamp': time.time()-age, 'monotonic_stamp': time.monotonic()-age, 'run_id': 'unit-test-only', 'ready': True}))

    def tearDown(self):
        self.runtime.close()
        self.adapter.close()
        self.tmp.cleanup()

    def call(self, name, args, **kwargs):
        return self.runtime.invoke({'name': name, 'arguments': args}, self.runtime.begin_turn('test'), request_id=str(uuid.uuid4()), **kwargs)

    def start(self):
        task = self.call('start_task', {'template_id': 'inspect_place', 'target_query': '仿真点'})['data']['task_id']
        self.runtime.run_until_wait(task)
        return task

    def terminal(self, task, state):
        aid = self.runtime.task(task)['action_id']
        with self.adapter.db:
            self.adapter.db.execute('UPDATE effects SET state=?,result=? WHERE id=?',
                (state, encode({'text': 'Unit-test receipt, no simulator run.', 'evidence_class': 'GAZEBO_SIM'}), aid))
        return aid

    def test_default_runtime_rejects_simulator_adapter(self):
        with self.assertRaises(RuntimeErrorA1):
            Runtime(self.root / 'default', mode='SIMULATION', inspector=self.adapter)

    def test_stale_health_refuses_dispatch(self):
        self.health(30)
        task = self.start()
        self.assertEqual('WAITING_CAPABILITY', self.runtime.task(task)['state'])
        self.assertEqual(0, self.adapter.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0])

    def test_restart_does_not_authorize_waiting_task(self):
        self.health(30)
        task = self.start()
        self.assertEqual('WAITING_CAPABILITY', self.runtime.task(task)['state'])
        self.runtime.close()
        self.health()
        self.runtime = GazeboRuntime(self.root / 'runtime', mode='SIMULATION', inspector=self.adapter,
                                     provider=SimulatorGeometry(self.adapter))
        for _ in range(4):
            self.runtime.run_until_wait(task)
        self.assertEqual('WAITING_CAPABILITY', self.runtime.task(task)['state'])
        self.assertEqual(0, self.adapter.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0])

    def test_wall_clock_adjustments_do_not_invalidate_heartbeat(self):
        h = json.loads((self.adapter.root / 'health.json').read_text())
        h['stamp'] = time.time() + 3600
        (self.adapter.root / 'health.json').write_text(encode(h))
        self.assertTrue(self.adapter.available)

    def test_same_effect_is_idempotent_and_conflicts_rejected(self):
        task = self.start()
        aid = self.runtime.task(task)['action_id']
        payload = json.loads(self.runtime.db.execute('SELECT payload FROM actions WHERE id=?', (aid,)).fetchone()[0])
        self.adapter.submit(aid, payload)
        self.assertEqual(1, self.adapter.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0])
        with self.assertRaises(RuntimeErrorA1):
            self.adapter.submit(aid, dict(payload, entity_uuid='different'))

    def test_success_preserves_simulator_provenance_across_restart(self):
        task = self.start()
        self.terminal(task, 'SUCCEEDED')
        self.runtime.run_until_wait(task)
        self.runtime.close()
        self.runtime = GazeboRuntime(self.root / 'runtime', mode='SIMULATION', inspector=self.adapter,
                                     provider=SimulatorGeometry(self.adapter))
        self.runtime.run_until_wait(task)
        rows = self.runtime.db.execute('SELECT evidence_class,source_subject FROM provenance').fetchall()
        self.assertEqual([('GAZEBO_SIM', 'simulator:gazebo-nav2')], [tuple(x) for x in rows])

    def test_failure_creates_no_success_report(self):
        task = self.start()
        self.terminal(task, 'FAILED')
        self.runtime.run_until_wait(task)
        self.assertEqual('FAILED', self.runtime.task(task)['state'])
        self.assertEqual(0, self.runtime.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0])

    def test_cancel_waits_for_nav2_terminal_receipt(self):
        task = self.start()
        aid = self.runtime.task(task)['action_id']
        with self.adapter.db:
            self.adapter.db.execute("UPDATE effects SET state='RUNNING' WHERE id=?", (aid,))
        self.call('respond_to_task', {'task_id': task, 'action': 'cancel'}, expected_revision=self.runtime.task(task)['revision'])
        self.runtime.run_until_wait(task)
        self.assertEqual('CANCELLING', self.runtime.task(task)['state'])
        self.terminal(task, 'CANCELLED')
        self.runtime.run_until_wait(task)
        self.assertEqual('CANCELLED', self.runtime.task(task)['state'])

    def test_unknown_receipt_never_resubmits(self):
        task = self.start()
        aid = self.runtime.task(task)['action_id']
        with self.adapter.db:
            self.adapter.db.execute("UPDATE effects SET state='UNKNOWN',dispatches=1 WHERE id=?", (aid,))
        for _ in range(5):
            self.runtime.run_until_wait(task)
        self.assertEqual('RECOVERING', self.runtime.task(task)['state'])
        self.assertEqual(1, self.adapter.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0])

    def test_map_invalidated_during_navigation_waits_for_cancel(self):
        task = self.start()
        aid = self.runtime.task(task)['action_id']
        with self.adapter.db:
            self.adapter.db.execute("UPDATE effects SET state='RUNNING' WHERE id=?", (aid,))
        self.runtime.provider.context['alignment_epoch'] = 'changed'
        self.runtime.run_until_wait(task)
        self.assertEqual('RECOVERING', self.runtime.task(task)['state'])
        self.assertEqual(aid, self.runtime.task(task)['action_id'])


if __name__ == '__main__':
    unittest.main()
