"""Manage a serial RTAB/monitor replacement inside the simulator supervisor."""
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import time
from pathlib import Path

import yaml

from memory_v2.persistence import atomic
from multisession.database import file_hash


def load(path, default=None):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, value):
    atomic(path, json.dumps(value, ensure_ascii=False, indent=2).encode())


def stop_localizers(processes):
    for name, process, output in list(processes):
        if name not in {'rtab', 'localization'}:
            continue
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        output.close()
        processes.remove((name, process, output))


def pose_parameter(pose):
    x, y, z = pose['translation_xyz_m']
    qx, qy, qz, qw = pose['quaternion_xyzw']
    roll = math.atan2(2 * (qw*qx + qy*qz), 1 - 2 * (qx*qx + qy*qy))
    pitch = math.asin(max(-1, min(1, 2 * (qw*qy - qz*qx))))
    yaw = math.atan2(2 * (qw*qz + qx*qy), 1 - 2 * (qy*qy + qz*qz))
    return ' '.join(str(value) for value in (x, y, z, roll, pitch, yaw))


def start(root, processes, commands, folder, env, job, state_path):
    ticket = job['id']
    state = {'id': ticket, 'run_id': job['run_id'], 'map': job['map'], 'phase': 'LOADING',
             'started_monotonic': time.monotonic()}
    save(state_path, state)  # A crash before replacing the process leaves an unresolved attempt.
    try:
        assert job['map'] in ('A', 'A_rebuilt')
        manifest = load(root / 'catalog' / (job['map'] + '_manifest.json'))
        source = Path(manifest['database'])
        assert manifest['database_sha256'] == job['lineage']
        attempt = root / 'activation_native' / ticket
        attempt.mkdir(parents=True, exist_ok=False)
        working = attempt / 'localization.db'
        shutil.copyfile(source, working)
        # Test controls are local scenario inputs, never HTTP or model arguments.
        test = load(root / 'activation_test.json', {}) if job['kind'] == 'candidate' else {}
        if test.get('fault') == 'corrupt_copy':
            working.write_bytes(b'S4 fault injection: unreadable SQLite working database')
        with sqlite3.connect(working.as_uri() + '?mode=ro', uri=True) as connection:
            if connection.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite quick_check failed')
        if file_hash(working) != job['lineage']:
            raise ValueError('working database hash mismatch')
        last = load(root / 'localization.json', {})
        cutoff = max((last.get('native_graph') or {}).get('stamp_ns', 0),
                     (last.get('localization_pose') or {}).get('stamp_ns', 0))
        stop_localizers(processes)
        config = yaml.safe_load((root / 'config/rtab.yaml').read_text())
        params = config['/**']['ros__parameters']
        params.update(database_path=str(working), initial_pose=pose_parameter(job['prior']))
        if test.get('fault') == 'wrong_prior':
            params['initial_pose'] = '35 35 0 0 0 0'
        params_path = attempt / 'rtab.yaml'
        params_path.write_text(yaml.safe_dump(config))
        argv = list(next(argv for name, argv in commands if name == 'rtab'))
        argv[argv.index('--params-file') + 1] = str(params_path)
        if test.get('fault') == 'withhold_candidate_scan':
            argv[argv.index('scan_cloud:=/lidar/points')] = 'scan_cloud:=/stack_test/no_candidate_input'
        launch = [('localization', ['python3', '-m', 'rtab_nav_trial.activation_monitor', str(root),
                                    job['run_id'], job['map'], ticket, str(cutoff)]), ('rtab', argv)]
        for name, command in launch:
            log = (attempt / (name + '.log')).open('wb')
            try:
                process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            except BaseException:
                log.close()
                raise
            processes.append((name, process, log))
        state.update(phase='MATCHING', cutoff_ns=cutoff, lineage=job['lineage'])
        save(state_path, state)
    except (ValueError, AssertionError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        state.update(phase='FAILED', reason='LOAD_FAILED', error=str(error))
        save(state_path, state)


def step(root, processes, commands, folder, env):
    jobs = root / 'activation_jobs'
    runtime = load(root / 'running.json', {})
    activation = load(root / 'activation_state.json', {})
    for path in sorted(jobs.glob('*.job.json')):
        job = load(path)
        if not job:
            continue
        state_path = jobs / (job['id'] + '.result.json')
        state = load(state_path)
        if state and state['phase'] in {'FAILED', 'VERIFIED'}:
            continue
        phase = 'CANDIDATE' if job['kind'] == 'candidate' else 'ROLLBACK'
        if activation.get('phase') != phase:
            save(state_path, {'id': job['id'], 'phase': 'FAILED', 'reason': 'SUPERSEDED'})
            continue
        if job['run_id'] != runtime.get('run_id'):
            save(state_path, {'id': job['id'], 'phase': 'FAILED', 'reason': 'SIMULATOR_RESTARTED'})
            continue
        if state is None:
            if time.monotonic() >= job.get('not_before', 0):
                start(root, processes, commands, folder, env, job, state_path)
            return
        if state['phase'] == 'LOADING':
            state.update(phase='FAILED', reason='INTERRUPTED_LOAD')
        elif any(process.poll() is not None for name, process, _ in processes if name in {'rtab', 'localization'}):
            stop_localizers(processes)
            state.update(phase='FAILED', reason='LOCALIZER_EXITED')
        else:
            value = load(root / 'localization.json', {})
            current = value.get('activation_id') == job['id'] and value.get('db_lineage') == job['lineage']
            if (current and value['ready'] and value['native_match']['stamp_ns'] > state['cutoff_ns']
                    and 0 <= time.monotonic() - value['observed_monotonic'] < 2):
                state.update(phase='VERIFIED', evidence=value)
            elif time.monotonic() - state['started_monotonic'] > job['deadline_seconds']:
                state.update(phase='FAILED', reason='LOCALIZATION_REJECTED', evidence=value if current else None)
            else:
                return
        save(state_path, state)
        return
