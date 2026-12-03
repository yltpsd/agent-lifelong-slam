"""Manual isolated simulator runner. Source ROS Humble before invoking."""
import argparse
import json
import os
import signal
import shutil
import subprocess
import time
import uuid
import importlib
from pathlib import Path
from .prepare import prepare


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--cpu-count', type=int, default=2)
    parser.add_argument('--backend', choices=['rtab_live.backend', 'rtab_nav_trial.backend', 'agent_slam.nav2_demo'])
    args = parser.parse_args()
    root = Path(args.root).resolve()
    project = Path(__file__).resolve().parents[2]
    if not args.root.strip() or root == project:
        raise ValueError('Use a dedicated simulation data directory, not the project root')
    root.mkdir(parents=True, exist_ok=True)
    import fcntl
    lock = (root / 'sim.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = prepare(root / 'config')
    run_id = str(uuid.uuid4())
    folder = root / 'runs' / run_id
    folder.mkdir(parents=True)
    source = folder / 'source'
    source.mkdir()
    for path in Path(__file__).resolve().parent.glob('*.py'):
        shutil.copy2(path, source / path.name)
    if not 1 <= args.cpu_count <= len(os.sched_getaffinity(0)):
        raise ValueError('cpu-count exceeds available affinity')
    cpus = sorted(os.sched_getaffinity(0))[:args.cpu_count]
    os.sched_setaffinity(0, cpus)
    os.nice(10)
    env = dict(os.environ, ROS_DOMAIN_ID='79', ROS_LOCALHOST_ONLY='1', IGN_PARTITION='lifelong_memory_s1',
               LIBGL_ALWAYS_SOFTWARE='1', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
    env.pop('DISPLAY', None)
    commands = [
        ('gazebo', ['ign', 'gazebo', '-s', '-r', str(config / 'world.sdf')]),
        ('bridge', ['ros2', 'run', 'ros_gz_bridge', 'parameter_bridge',
                    '/cmd_vel@geometry_msgs/msg/Twist]ignition.msgs.Twist',
                    '/odom@nav_msgs/msg/Odometry[ignition.msgs.Odometry',
                    '/clock@rosgraph_msgs/msg/Clock[ignition.msgs.Clock']),
        ('world_tf', ['ros2', 'run', 'tf2_ros', 'static_transform_publisher', '--frame-id', 'map', '--child-frame-id', 'odom']),
        ('map', ['ros2', 'run', 'nav2_map_server', 'map_server', '--ros-args', '--params-file', str(config / 'nav2.yaml')]),
        ('map_lifecycle', ['ros2', 'run', 'nav2_lifecycle_manager', 'lifecycle_manager', '--ros-args', '-r', '__node:=lifecycle_manager_map',
                           '-p', 'use_sim_time:=true', '-p', 'autostart:=true', '-p', 'node_names:=[map_server]']),
        ('nav2', ['ros2', 'launch', 'nav2_bringup', 'navigation_launch.py', 'use_sim_time:=true', 'autostart:=true',
                  'use_composition:=False', 'params_file:=' + str(config / 'nav2.yaml')]),
        ('executor', ['python3', '-m', 'gazebo_trial.worker', '--root', str(root / 'sim'), '--run-id', run_id,
                      '--ros-args', '-p', 'use_sim_time:=true']),
    ]
    backend=importlib.import_module(args.backend) if args.backend else None
    if backend:
        commands, extra_env = backend.configure(config,root,run_id,commands)
        env.update(extra_env)
    processes = []
    def stop(*_):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, stop)
    try:
        for name, command in commands:
            log = (folder / (name + '.log')).open('wb')
            process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            processes.append((name, process, log))
        (root / 'running.json').write_text(json.dumps({'run_id': run_id, 'runner_pid': os.getpid(), 'cpus': cpus,
            'ros_domain': 79, 'localhost_only': True, 'gpu_required': False,
            'processes': [{'name': name, 'pid': proc.pid} for name, proc, _ in processes]}, indent=2))
        print(json.dumps({'run_id': run_id, 'logs': str(folder), 'cpus': cpus}), flush=True)
        while True:
            if backend:backend.tick(root,processes,commands,folder,env)
            restart = root / 'restart-executor'
            if restart.exists():
                restart.unlink()
                index = next(i for i, item in enumerate(processes) if item[0] == 'executor')
                name, previous, log = processes[index]
                os.killpg(previous.pid, signal.SIGINT)
                previous.wait(timeout=8)
                log.close()
                log = (folder / ('executor-restart-' + str(time.time_ns()) + '.log')).open('wb')
                replacement = subprocess.Popen(commands[-1][1], env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                processes[index] = (name, replacement, log)
                with (folder / 'executor_restarts.jsonl').open('a') as record:
                    record.write(json.dumps({'old_pid': previous.pid, 'new_pid': replacement.pid, 'time': time.time()}) + '\n')
            for name, process, _ in processes:
                if process.poll() is not None:
                    raise RuntimeError(f'{name} exited {process.returncode}; inspect {folder}')
            time.sleep(.5)
    except KeyboardInterrupt:
        pass
    finally:
        for _, process, _ in reversed(processes):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGINT)
        for _, process, log in reversed(processes):
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            log.close()
        (folder / 'stopped.json').write_text(json.dumps({'stopped': True, 'time': time.time()}))
        lock.close()


if __name__ == '__main__':
    main()
