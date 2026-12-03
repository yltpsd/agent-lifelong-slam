"""Durable activation fence around the existing C4/C5 map release."""
import argparse
import json
import time
import uuid
from pathlib import Path
from workbench.core import navigation_operation

from agent_runtime.common import RuntimeErrorA1, encode, require
from agent_runtime.runtime import WRITES
from memory_v2.geometry import compose, inverse
from multisession.database import correspondences
from rtab_live.server import serve
from rtab_replay.provider import native_pose

from .localizer_switch import load, save
from .workbench import NavigationCoordinator, NavigationWorkbench, OnlineGeometry


PENDING = {'ARMED', 'CANDIDATE', 'ROLLBACK'}
SETTLED = {'ACTIVE_CONFIRMED', 'ROLLED_BACK'}


def map_name(pointer):
    return Path(pointer['map']['manifest']).name.removesuffix('_manifest.json')


class FencedGeometry(OnlineGeometry):
    def observation(self):
        state = load(self.simulator.root.parent / 'activation_state.json')
        if state and state['phase'] not in SETTLED:
            return None
        observation = super().observation()
        if not observation:
            return None
        if state and observation.get('activation_id') != state['active_job']:
            return None
        return observation


class ActivationCoordinator(NavigationCoordinator):
    def runtime(self, pointer, folder, receipts=True):
        runtime, inspector = super().runtime(pointer, folder, receipts)
        provider = FencedGeometry(runtime.provider, inspector)
        runtime.provider = runtime.memory.provider = provider
        return runtime, inspector


class AutomaticWorkbench(NavigationWorkbench):
    def coordinator(self, space):
        if space not in self.coords:
            self.coords[space] = ActivationCoordinator(self._space(space)['root'], self.root.parent / 'sim')
        return self.coords[space]

    @property
    def experiment(self):
        return self.root.parent

    @property
    def journal(self):
        return self.experiment / 'activation_state.json'

    def record(self, state, phase, **fields):
        state = dict(state, **fields, phase=phase)
        save(self.journal, state)
        with (self.experiment / 'activation_events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'phase': phase, 'switch': state['release_id'], 'boot': self.boot,
                                     'time': time.time(), **fields}, ensure_ascii=False) + '\n')
        return state

    def arm(self, space, release_id):
        old = load(self.journal)
        if old:
            require(old['space'] == space and old['release_id'] == release_id, 'ACTIVATION_ALREADY_RECORDED')
            return
        coordinator = self.coordinator(space)
        review = coordinator.review_db.execute('SELECT status,plan FROM requests WHERE id=?', (release_id,)).fetchone()
        require(review and review['status'] == 'APPLIED', 'REVIEW_PENDING')
        plan = json.loads(review['plan'])
        transaction = plan['transaction']
        phase, pending = coordinator._phase()
        require(phase == 'WAITING_REVIEW' and pending and pending['id'] == transaction['id'], 'REVIEW_STATE_CHANGED')
        source, target = transaction['previous'], transaction['candidate']
        require(map_name(source) != map_name(target), 'INVALID_ARGUMENT')
        self._drop_runtime(space)
        runtime, inspector = coordinator.runtime(source, coordinator.directory(source))
        try:
            observation = OnlineGeometry.observation(runtime.provider)
            require(observation is not None and inspector.available, 'LOCALIZATION_UNAVAILABLE')
            old_anchor = next((x for x in runtime.memory.anchors.values()
                               if x['entity_uuid'] == runtime.task(plan['task_id'])['entity']), None)
            require(old_anchor is not None, 'ANCHOR_ORPHAN')
            old_native = runtime.provider.nodes[str(old_anchor['reference_node_id'])]['pose']
        finally:
            runtime.close()
            inspector.close()
        from agent_publication.coordinator import provider_for
        new_provider = provider_for(target['map'])
        source_manifest = load(Path(source['map']['manifest']))
        target_manifest = load(Path(target['map']['manifest']))
        old_index = load(Path(source_manifest['index']))
        new_index = load(Path(target_manifest['index']))
        require(old_index['sha256'] == source_manifest['database_sha256']
                and new_index['sha256'] == target_manifest['database_sha256'], 'MAP_VERSION_MISMATCH')
        match = correspondences(old_index, new_index)['rows'][str(old_anchor['reference_node_id'])]
        require(match['status'] == 'MATCHED', 'ANCHOR_ORPHAN')
        new_node = new_provider.nodes.get(str(match['new_node_id']))
        require(new_node and new_node['trusted'], 'ANCHOR_ORPHAN')
        fallback = native_pose(observation['map_to_base']['transform'])
        candidate = compose(compose(new_node['pose'], inverse(old_native)), fallback)
        self.record({'space': space, 'release_id': release_id, 'source': source, 'target': target,
                     'source_lineage': source_manifest['database_sha256'], 'target_lineage': target_manifest['database_sha256'],
                     'run_id': observation['run_id'], 'candidate_prior': candidate, 'fallback_prior': fallback,
                     'anchor_pair': [old_anchor['reference_node_id'], match['new_node_id']],
                     'owner_boot': self.boot}, 'ARMED')

    def review_action(self, space, action, fields):
        if action == 'finish':
            self.arm(space, fields['request_id'])
        return super().review_action(space, action, fields)

    def publish_map(self, space, name, request_id, expected_revision):
        activation = load(self.journal)
        if activation:
            row = self.db.execute('SELECT response FROM map_operations WHERE id=?', (request_id,)).fetchone()
            require(row is not None and (row['response'] is not None or activation['phase'] == 'ARMED'),
                    'ACTIVATION_IN_PROGRESS')
        return super().publish_map(space, name, request_id, expected_revision)

    def enqueue_activation(self, state, kind):
        jobs = self.experiment / 'activation_jobs'
        jobs.mkdir(exist_ok=True)
        candidate = kind == 'candidate'
        job_id = str(uuid.uuid5(uuid.UUID(state['release_id']), kind))
        job_path = jobs / (job_id + '.job.json')
        if not job_path.exists():
            settings = load(self.experiment / 'activation_test.json', {})
            delay = settings.get('start_delay_seconds', 0) if candidate else 0
            save(job_path, {'id': job_id, 'kind': kind, 'run_id': state['run_id'],
                 'map': map_name(state['target'] if candidate else state['source']),
                 'lineage': state['target_lineage' if candidate else 'source_lineage'],
                 'prior': state['candidate_prior' if candidate else 'fallback_prior'],
                 'not_before': time.monotonic() + delay, 'deadline_seconds': 12 if candidate else 20})
        return job_id, load(jobs / (job_id + '.result.json'))

    def verified_now(self, job_id, lineage, run_id):
        snapshot = load(self.experiment / 'localization.json', {})
        health = load(self.experiment / 'sim/health.json', {})
        return (snapshot.get('activation_id') == job_id and snapshot.get('db_lineage') == lineage
                and snapshot.get('run_id') == health.get('run_id') == run_id and snapshot.get('ready')
                and 0 <= time.monotonic() - snapshot['observed_monotonic'] < 2
                and health.get('ready') and 0 <= time.monotonic() - health['monotonic_stamp'] < 3)

    def advance(self):
        state = load(self.journal)
        if not state or state['phase'] not in PENDING:
            return
        space = state['space']
        coordinator = self.coordinator(space)
        status = coordinator.status()
        pointer = coordinator.pointer()
        if state['phase'] == 'ARMED':
            # The job exists only after the original human release has committed its pointer.
            if not status['business_ready'] or pointer != state['target']:
                return
            with self.db:
                for row in self.db.execute('SELECT id,payload FROM map_operations WHERE response IS NULL').fetchall():
                    if json.loads(row['payload']) == pointer['map']:
                        self.db.execute('UPDATE map_operations SET response=? WHERE id=?',
                                        (encode({'published': True, 'descriptor': pointer}), row['id']))
            state = self.record(state, 'CANDIDATE', deadline_monotonic=time.monotonic() + 35)
        running = load(self.experiment / 'running.json', {})
        if running.get('run_id') != state['run_id']:
            self.record(state, 'BLOCKED', reason='SIMULATOR_RESTARTED')
            return
        if state['phase'] == 'CANDIDATE' and state['owner_boot'] != self.boot:
            state = self.record(state, 'ROLLBACK', reason='RESTART_DURING_ACTIVATION',
                                deadline_monotonic=time.monotonic() + 35)
        candidate = state['phase'] == 'CANDIDATE'
        job_id, result = self.enqueue_activation(state, 'candidate' if candidate else 'fallback')
        confirmed = result and result['phase'] == 'VERIFIED'
        failed = result and result['phase'] == 'FAILED'
        timeout = time.monotonic() > state['deadline_monotonic']
        if confirmed and self.verified_now(job_id, state['target_lineage' if candidate else 'source_lineage'], state['run_id']):
            if candidate:
                require(status['business_ready'] and pointer == state['target'], 'REVIEW_STATE_CHANGED')
                self.record(state, 'ACTIVE_CONFIRMED', active_job=job_id, active_revision=pointer['revision'])
            else:
                self._drop_runtime(space)
                if status['phase'] in {'PREPARING', 'QUIESCED', 'VALIDATED'}:
                    coordinator.recover()
                    status, pointer = coordinator.status(), coordinator.pointer()
                expected_revision = state['target']['revision'] + 1
                if status['business_ready'] and pointer['revision'] == expected_revision and pointer['map'] == state['source']['map']:
                    descriptor = pointer  # Restart after the recovery pointer commit.
                else:
                    require(pointer == state['target'], 'REVIEW_STATE_CHANGED')
                    restored = coordinator.publish(state['source']['map'])
                    require(restored['published'], 'ROLLBACK_PUBLICATION_BLOCKED', restored.get('reason', ''))
                    descriptor = restored['descriptor']
                self.record(state, 'ROLLED_BACK', active_job=job_id, active_revision=descriptor['revision'])
        elif failed or timeout:
            reason = result['reason'] if failed else 'ACTIVATION_DEADLINE'
            if candidate:
                self.record(state, 'ROLLBACK', reason=reason, failed_job=job_id, deadline_monotonic=time.monotonic() + 35)
            else:
                self.record(state, 'BLOCKED', reason=reason, failed_job=job_id)

    def tick(self):
        try:
            self.advance()
        except (RuntimeErrorA1, OSError) as error:
            state = load(self.journal)
            if state and state['phase'] in PENDING:
                self.record(state, 'BLOCKED', reason=getattr(error, 'code', 'ACTIVATION_IO_ERROR'))
            return
        state = load(self.journal)
        if state and state['phase'] in SETTLED:
            space = state['space']
            coordinator = self.coordinator(space)
            with coordinator.lease():
                runtime = self.runtime(space)
                active = runtime.db.execute("SELECT id FROM tasks WHERE state IN ('RUNNING','COMMITTING','CANCELLING','RECOVERING')").fetchall()
                for row in active:
                    runtime.run_until_wait(row['id'])

    def perform(self, conversation, action, fields, nonce):
        if action == 'inspect' and not self.db.execute('SELECT 1 FROM ui_requests WHERE id=?', (nonce,)).fetchone():
            space = self.conversation(conversation)['space']
            with self.coordinator(space).lease():
                runtime = self.runtime(space)
                require(runtime.provider.observation() is not None and runtime.inspector.available,
                        'NAVIGATION_AWAITING_MAP_CONFIRMATION')
        return super().perform(conversation, action, fields, nonce)

    def check_tool(self, turn, name, arguments, runtime):
        super().check_tool(turn, name, arguments, runtime)
        state = load(self.journal)
        if navigation_operation(name, arguments, runtime) and state and state['phase'] not in SETTLED:
            raise RuntimeErrorA1('NAVIGATION_AWAITING_MAP_CONFIRMATION')

    def state(self, cid=None):
        value = super().state(cid)
        activation = load(self.journal)
        if activation:
            value['activation'] = {field: activation.get(field) for field in
                                   ('phase', 'release_id', 'reason', 'active_revision', 'active_job')}
        value['rtab_catalogue']['scope'] = 'RTAB_CONFIRMED_NAVIGATION'
        return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('root')
    parser.add_argument('--port', type=int, default=19793)
    args = parser.parse_args()
    workbench = AutomaticWorkbench(args.root, True)
    serve(workbench, args.port, tick=workbench.tick)


if __name__ == '__main__':
    main()
