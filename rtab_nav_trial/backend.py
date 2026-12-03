"""Configure the existing simulator with RTAB as the sole map/odom authority."""
import json
import os
import shutil
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

from rtab_live import backend
from multisession.database import file_hash
from .localizer_switch import load, save


def process_start(pid):
    """Linux process birth identity, excluding dead or zombie owners."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return fields[19] if fields[0] != 'Z' else None
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return None


def extra_room(world):
    for name, x, y, dx, dy in [('west', 30, 3, .25, 4), ('east', 35, 3, .25, 4),
                               ('south', 32.5, 1, 5.25, .25), ('north', 32.5, 5, 5.25, .25)]:
        model = ET.SubElement(world, 'model', name='outside_room_' + name)
        ET.SubElement(model, 'static').text = 'true'
        ET.SubElement(model, 'pose').text = f'{x} {y} 2 0 0 0'
        link = ET.SubElement(model, 'link', name='wall')
        for kind in ('collision', 'visual'):
            item = ET.SubElement(link, kind, name=kind)
            box = ET.SubElement(ET.SubElement(item, 'geometry'), 'box')
            ET.SubElement(box, 'size').text = f'{dx} {dy} 4'


def configure(config, root, run_id, commands):
    settings = json.loads((root / 'trial.json').read_text())
    manifest = json.loads((root / 'catalog/A_rebuilt_manifest.json').read_text())
    source = Path(manifest['database'])
    if file_hash(source) != manifest['database_sha256']:
        raise ValueError('Source database differs from the published manifest')
    commands, environment = backend.configure(config, root, run_id, commands)
    legacy = root / 'rtab/localization.db'
    stack = settings.get('stack_restart_experiment', False)
    marker = root / 'stack_boot.json'
    previous = load(marker) if stack else None
    cold = settings.get('cold_profile') if previous else None
    working_db = root / 'rtab' / (f'localization_{run_id}.db' if stack else legacy.name)
    if working_db.exists():
        raise FileExistsError(working_db)
    shutil.copyfile(source, working_db)
    tree = ET.parse(config / 'world.sdf')
    if cold == 'ambiguous':
        x, y = -2.7, .6
    elif cold == 'covered':
        x, y = -.9, .25
    elif cold == 'outside':
        x, y = 32.5, 3.
        extra_room(tree.getroot().find('world'))
    else:
        x, y = settings['start_x'], 0.
    if cold:
        save(root / 'cold_scene_ground_truth.json', {'xyz': [x, y, .325], 'yaw_rad': 0., 'run_id': run_id})
    tree.find("world/model[@name='vehicle_blue']/pose").text = f'{x} {y} 0.325 0 0 0'
    tree.write(config / 'world.sdf', encoding='utf-8', xml_declaration=True)
    path = config / 'rtab.yaml'
    content = yaml.safe_load(path.read_text())
    params = content['/**']['ros__parameters']
    params.update(map_frame_id='map', publish_tf=True, initial_pose='' if cold else f"{settings['start_x']} 0 0 0 0 0",
                  database_path=str(working_db))
    params.update({'Mem/IncrementalMemory': 'false', 'Mem/LocalizationReadOnly': 'true',
                   'Reg/Force3DoF': 'true', 'RGBD/ProximityGlobalScanMap': 'true',
                   'RGBD/ProximityPathMaxNeighbors': '10', 'RGBD/ProximityMaxGraphDepth': '0',
                   'RGBD/OptimizeFromGraphEnd': 'false'})
    path.write_text(yaml.safe_dump(content))
    nav_path = config / 'nav2.yaml'
    nav = yaml.safe_load(nav_path.read_text())
    for name in ('global_costmap', 'local_costmap'):
        nav[name][name]['ros__parameters']['static_layer']['map_topic'] = settings['costmap_topic']
    nav_path.write_text(yaml.safe_dump(nav))
    excluded = {'world_tf', 'capture'}
    if settings['costmap_topic'] != '/map':
        excluded.update(('map', 'map_lifecycle'))
    output = [(name, argv) for name, argv in commands if name not in excluded]
    monitor = (['rtab_nav_trial.cold_localizer', str(root), run_id, settings.get('cold_matcher', '')] if cold else
               ['rtab_nav_trial.monitor', str(root), run_id, '--ros-args', '-p', 'use_sim_time:=true'])
    output.append(('localization', ['python3', '-m', *monitor]))
    if stack:
        epoch = 1 + (previous['epoch'] if previous else 0)
        save(marker, {'epoch': epoch, 'run_id': run_id, 'owner_pid': os.getpid(),
                      'owner_start': process_start(os.getpid()), 'expected_lineage': manifest['database_sha256'],
                      'launch_monotonic': time.monotonic(), 'boot_map': 'A_rebuilt', 'cold_start': bool(cold)})
        if settings.get('hold_restart_scan') and previous:
            # Acceptance interlock: restart ROS/odom normally while holding the first lidar stream.
            topic = '/lidar/points@sensor_msgs/msg/PointCloud2[ignition.msgs.PointCloudPacked'
            for index, (name, argv) in enumerate(output):
                if name == 'bridge':
                    output[index] = (name, [arg for arg in argv if arg != topic])
                    break
            output.append(('restart_lidar', ['bash', '-c', 'while [ ! -f "$1" ]; do sleep .15; done; shift; exec "$@"',
                           'restore-scan', str(root / f'release_scan_{epoch}'), 'ros2', 'run', 'ros_gz_bridge', 'parameter_bridge', topic]))
    environment.update(ROS_DOMAIN_ID=str(settings.get('ros_domain', 83)), IGN_PARTITION='lifelong_rtab_nav_' + run_id)
    return output, environment


def tick(root, processes, commands, folder, env):
    if (root / 'activation_jobs').is_dir():
        from .localizer_switch import step
        step(root, processes, commands, folder, env)
