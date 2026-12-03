"""Fence navigation and preserve unproven receipts across a full simulator restart."""
import argparse
import json
import time
from pathlib import Path

from agent_runtime.common import RuntimeErrorA1, digest, require
from agent_runtime.runtime import TERMINAL, WRITES
from rtab_live.server import serve
from workbench.core import navigation_operation

from .automatic import AutomaticWorkbench, ActivationCoordinator, FencedGeometry, PENDING, SETTLED
from .backend import process_start
from .localizer_switch import load, save
from .workbench import OnlineGeometry


def active_boot(root):
    boot = load(root / 'stack_boot.json')
    if boot and process_start(boot['owner_pid']) == boot['owner_start']:
        return boot
    return None


class StackGeometry(FencedGeometry):
    def observation(self):
        root = self.simulator.root.parent
        boot = active_boot(root)
        recovery = load(root / 'stack_recovery.json', {})
        if not boot or recovery.get('phase') != 'READY' or recovery.get('run_id') != boot['run_id']:
            return None
        observation = super().observation() if boot['epoch'] == 1 else OnlineGeometry.observation(self)
        if not observation or observation['run_id'] != boot['run_id']:
            return None
        if observation['native_match']['received'] < boot['launch_monotonic']:
            return None
        return observation


class StackCoordinator(ActivationCoordinator):
    def runtime(self, pointer, folder, receipts=True):
        runtime, inspector = super().runtime(pointer, folder, receipts)
        geometry = StackGeometry(runtime.provider, inspector)
        runtime.provider = runtime.memory.provider = geometry
        return runtime, inspector


class StackWorkbench(AutomaticWorkbench):
    requires_navigation_consent = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.db.execute('''CREATE TABLE IF NOT EXISTS stack_unknown_effects(
            action_id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, entity TEXT NOT NULL,
            goal_uuid TEXT NOT NULL, old_run TEXT NOT NULL, new_run TEXT NOT NULL,
            status TEXT NOT NULL, hold_id TEXT, hold_note TEXT)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS stack_unknown_resolutions(
            id TEXT PRIMARY KEY,action_id TEXT NOT NULL UNIQUE,fingerprint TEXT NOT NULL,
            receipt TEXT NOT NULL,response TEXT,principal TEXT,payload TEXT)''')
        columns={row[1] for row in self.db.execute('PRAGMA table_info(stack_unknown_resolutions)')}
        for name in ('principal','payload'):
            if name not in columns:self.db.execute('ALTER TABLE stack_unknown_resolutions ADD COLUMN '+name+' TEXT')
        self.db.commit()

    def coordinator(self, space):
        if space not in self.coords:
            self.coords[space] = StackCoordinator(self._space(space)['root'], self.experiment / 'sim')
        return self.coords[space]

    @property
    def recovery_path(self):
        return self.experiment / 'stack_recovery.json'

    def checkpoint(self, recovery, phase, **fields):
        updated = dict(recovery, **fields, phase=phase)
        save(self.recovery_path, updated)
        with (self.experiment / 'stack_recovery_events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(updated, stamp=time.time()), ensure_ascii=False) + '\n')
        return updated

    def quarantine(self, space, boot):
        from .unknown_review import effect_session
        coordinator = self.coordinator(space)
        if not coordinator.status()['business_ready']:
            return
        with coordinator.lease():
            runtime = self.runtime(space)
            effects = runtime.inspector.db.execute("SELECT * FROM effects WHERE state IN ('SENDING','RUNNING','UNKNOWN')").fetchall()
            for row in effects:
                payload = json.loads(row['payload'])
                previous_session=effect_session(payload)
                if previous_session == boot['run_id']:
                    continue
                action = runtime.db.execute('SELECT * FROM actions WHERE id=?', (row['id'],)).fetchone()
                require(action and digest(json.loads(action['payload'])) == row['fingerprint'], 'RECEIPT_CONFLICT')
                task = runtime.task(action['task_id'])
                require(task['state'] not in TERMINAL and row['goal_uuid'] and row['dispatches'] == 1,
                        'RECEIPT_CONFLICT')
                with self.db:
                    self.db.execute('INSERT OR IGNORE INTO stack_unknown_effects VALUES(?,?,?,?,?,?,?,NULL,NULL)',
                        (row['id'], action['task_id'], task['entity'], row['goal_uuid'], previous_session,
                         boot['run_id'], 'WAITING_REVIEW'))
                if task['error'] != 'EFFECT_UNKNOWN':
                    with runtime.db:
                        task['error'] = 'EFFECT_UNKNOWN'
                        if task['state'] == 'RECOVERING':
                            runtime._save(task, 'stack_restart_effect_unknown')
                        else:
                            task['recovery_from'] = task['state']
                            runtime._move(task, 'restart_or_unknown_effect')

    def fresh_evidence(self, boot):
        if boot.get('cold_start'):
            verdict = load(self.experiment / 'cold_verdict.json', {})
            if verdict.get('run_id') != boot['run_id'] or verdict.get('phase') != 'NATIVE_CONFIRMED':
                return None
        value = load(self.experiment / 'localization.json', {})
        health = load(self.experiment / 'sim/health.json', {})
        if (not value.get('ready') or not health.get('ready') or
                value.get('run_id') != boot['run_id'] or health.get('run_id') != boot['run_id'] or
                value.get('db_lineage') != boot['expected_lineage']):
            return None
        if not 0 <= time.monotonic() - value['observed_monotonic'] < 2:
            return None
        if not 0 <= time.monotonic() - health['monotonic_stamp'] < 3:
            return None
        if value['native_match']['received'] < boot['launch_monotonic']:
            return None
        return value

    def tick(self):
        boot = active_boot(self.experiment)
        if boot is None:
            return
        space = self.db.execute('SELECT id FROM spaces').fetchone()[0]
        coordinator = self.coordinator(space)
        recovery = load(self.recovery_path, {})
        if recovery.get('run_id') != boot['run_id']:
            recovery = self.checkpoint({'run_id': boot['run_id'], 'epoch': boot['epoch'],
                'prior_run': recovery.get('run_id')}, 'WAITING_LOCALIZATION')
            activation = load(self.journal)
            if activation and activation['run_id'] != boot['run_id'] and activation['phase'] in PENDING:
                self.record(activation, 'BLOCKED', reason='STACK_RESTART_DURING_ACTIVATION')
        if recovery['phase'] == 'WAITING_LOCALIZATION':
            try:
                if boot['epoch'] > 1:
                    self.quarantine(space, boot)
                if boot.get('cold_start'):
                    verdict = load(self.experiment / 'cold_verdict.json', {})
                    if verdict.get('run_id') == boot['run_id'] and verdict.get('phase') == 'WAITING_HUMAN_INITIAL_POSE':
                        self.checkpoint(recovery, 'WAITING_HUMAN_INITIAL_POSE', reason=verdict['reason'])
                        return
                evidence = self.fresh_evidence(boot)
                if not evidence:
                    return
                activation = load(self.journal)
                pointer = coordinator.pointer()
                if activation and activation.get('reason') == 'STACK_RESTART_DURING_ACTIVATION':
                    restart_revision = activation['target']['revision'] + 1
                    status = coordinator.status()
                    if status['phase'] in {'PREPARING', 'QUIESCED', 'VALIDATED'}:
                        coordinator.recover()
                        pointer = coordinator.pointer()
                    if pointer == activation['target']:
                        self._drop_runtime(space)
                        rollback = coordinator.publish(activation['source']['map'])
                        require(rollback['published'], 'ROLLBACK_PUBLICATION_BLOCKED')
                        pointer = rollback['descriptor']
                    require(pointer['map'] == activation['source']['map'] and pointer['revision'] == restart_revision,
                            'MAP_VERSION_MISMATCH')
                    self.record(activation, 'ROLLED_BACK', reason='STACK_RESTART_DURING_ACTIVATION',
                                active_revision=pointer['revision'], active_job=None, active_run=boot['run_id'])
                manifest = load(Path(pointer['map']['manifest']), {})
                require(manifest.get('database_sha256') == boot['expected_lineage'], 'MAP_VERSION_MISMATCH')
                self.checkpoint(recovery, 'READY', map_revision=pointer['revision'], proof=evidence)
            except (RuntimeErrorA1, OSError) as error:
                self.checkpoint(recovery, 'BLOCKED', reason=getattr(error, 'code', 'STACK_RECOVERY_IO_ERROR'))
            return
        if recovery['phase'] == 'READY' and boot['epoch'] == 1:
            super().tick()
        elif recovery['phase'] == 'READY' and coordinator.status()['business_ready']:
            with coordinator.lease():
                runtime = self.runtime(space)
                held = {row[0] for row in self.db.execute("SELECT task_id FROM stack_unknown_effects WHERE status!='RESOLVED'")}
                tasks = runtime.db.execute("SELECT id FROM tasks WHERE state IN ('RUNNING','COMMITTING','CANCELLING','RECOVERING')").fetchall()
                for row in tasks:
                    if row['id'] not in held:
                        runtime.run_until_wait(row['id'])

    def check_tool(self, turn, name, arguments, runtime):
        if name == 'respond_to_task' and self.db.execute("SELECT 1 FROM stack_unknown_effects WHERE status!='RESOLVED' AND task_id=?",
                                                       (arguments.get('task_id'),)).fetchone():
            raise RuntimeErrorA1('OLD_EFFECT_REQUIRES_HUMAN_REVIEW')
        if name == 'start_task' and arguments.get('template_id') == 'inspect_place' and turn['kind'] == 'UI_CHAT':
            require(self.navigation_authorized(turn), 'NAVIGATION_AUTHORIZATION_REQUIRED')
        if navigation_operation(name, arguments, runtime):
            require(self.navigation_ready(runtime), 'NAVIGATION_AWAITING_MAP_CONFIRMATION')
        super().check_tool(turn, name, arguments, runtime)

    def navigation_ready(self, runtime):
        activation = load(self.journal, {})
        return ((not activation or activation['phase'] in SETTLED)
                and runtime.provider.observation() is not None and runtime.inspector.available)

    def project_agent_result(self, turn, result):
        super().project_agent_result(turn, result)
        data = result.get('data')
        if not isinstance(data, dict):
            return
        if 'capabilities' in data:
            runtime = self.adapter(turn['id']).runtime
            ready = self.navigation_ready(runtime)
            recovery = load(self.recovery_path, {})
            data['navigation_ready'] = ready
            data['navigation'] = {
                'ready': ready,
                'reason': None if ready else 'NAVIGATION_AWAITING_MAP_CONFIRMATION',
                'recovery_phase': recovery.get('phase'),
            }
        for task in [data, *data.get('tasks', []), *data.get('active_tasks', [])]:
            if 'task_id' not in task:
                continue
            item = self.db.execute('SELECT status FROM stack_unknown_effects WHERE task_id=?', (task['task_id'],)).fetchone()
            if item:
                task['reconciliation']={'status':item[0],'result_known':item[0]=='RESOLVED'}
                if item[0]!='RESOLVED':
                    task.update(allowed_actions=[], error='EFFECT_UNKNOWN')
                else:
                    runtime=self.adapter(turn['id']).runtime
                    action=self.db.execute('SELECT action_id FROM stack_unknown_effects WHERE task_id=?',
                                           (task['task_id'],)).fetchone()
                    effect=runtime.inspector.db.execute('SELECT cancel_requested FROM effects WHERE id=?',
                                                        (action[0],)).fetchone()
                    if effect:task['cancel_requested']=bool(effect[0])

    def review_action(self, space, action, fields):
        if action=='resolve_unknown':
            from .unknown_review import resolve
            return resolve(self,space,fields)
        if action != 'hold_unknown':
            return super().review_action(space, action, fields)
        self.coordinator(space)  # Ensure that the operator request names the real workbench space.
        require(isinstance(fields.get('note'), str) and 0 < len(fields['note']) <= 1000
                and isinstance(fields.get('request_id'), str) and 0 < len(fields['request_id']) <= 128,
                'INVALID_ARGUMENT')
        row = self.db.execute('SELECT * FROM stack_unknown_effects WHERE action_id=?', (fields['action_id'],)).fetchone()
        require(row is not None, 'REVIEW_NOT_FOUND')
        if row['hold_id']:
            require(row['hold_id'] == fields['request_id'] and row['hold_note'] == fields['note'], 'IDEMPOTENCY_KEY_REUSED')
        else:
            with self.db:
                self.db.execute("UPDATE stack_unknown_effects SET status='HELD',hold_id=?,hold_note=? WHERE action_id=?",
                                (fields['request_id'], fields['note'], fields['action_id']))
        return {'status': 'HELD', 'action_id': fields['action_id'], 'task_id': row['task_id'], 'terminal_receipt': None}

    def state(self, cid=None):
        value = super().state(cid)
        value['stack_recovery'] = load(self.recovery_path, {})
        items = [dict(row) for row in self.db.execute('SELECT * FROM stack_unknown_effects ORDER BY rowid')]
        value['stack_reviews'] = items
        held = {item['task_id'] for item in items if item['status']!='RESOLVED'}
        for task in value.get('tasks') or []:
            if task['task_id'] in held:
                task.update(allowed_actions=[], error='EFFECT_UNKNOWN')
        return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('root')
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args()
    app = StackWorkbench(args.root, True)
    serve(app, args.port, tick=app.tick)


if __name__ == '__main__':
    main()
