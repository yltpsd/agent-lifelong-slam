"""Derive the minimal world from the pinned official Gazebo example."""
import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path
import yaml

HERE = Path(__file__).resolve().parent


def prepare(root):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    tree = ET.parse(HERE / 'assets/upstream_diff_drive.sdf')
    world = tree.getroot().find('world')
    world.set('name', 'lifelong_room')
    world.remove(world.find("model[@name='vehicle_green']"))
    robot = world.find("model[@name='vehicle_blue']")
    robot.find('pose').text = '0 0 0.325 0 0 0'
    plugin = robot.find("plugin[@filename='ignition-gazebo-diff-drive-system']")
    plugin.find('odom_publish_frequency').text = '30'
    for key, value in {'topic': '/cmd_vel', 'odom_topic': '/odom', 'frame_id': 'odom', 'child_frame_id': 'base_link'}.items():
        ET.SubElement(plugin, key).text = value
    # Headless dynamics only: no rendering sensors or GPU allocation.
    for plugin in world.findall('plugin'):
        if plugin.get('filename') == 'ignition-gazebo-scene-broadcaster-system':
            world.remove(plugin)
    for name, xyz, size in [('north', '0 10 1', '20 .2 2'), ('south', '0 -10 1', '20 .2 2'),
                             ('east', '10 0 1', '.2 20 2'), ('west', '-10 0 1', '.2 20 2')]:
        model = ET.SubElement(world, 'model', name=name)
        ET.SubElement(model, 'static').text = 'true'
        ET.SubElement(model, 'pose').text = xyz + ' 0 0 0'
        link = ET.SubElement(model, 'link', name='wall')
        for kind in ('collision', 'visual'):
            obj = ET.SubElement(link, kind, name=kind)
            ET.SubElement(ET.SubElement(ET.SubElement(obj, 'geometry'), 'box'), 'size').text = size
    tree.write(root / 'world.sdf', encoding='utf-8', xml_declaration=True)
    size = 400
    cells = bytearray([254] * size * size)
    for y in range(size):
        for x in range(size):
            if min(x, y, size - 1 - x, size - 1 - y) < 4:
                cells[y * size + x] = 0
    (root / 'map.pgm').write_bytes(f'P5\n{size} {size}\n255\n'.encode() + cells)
    (root / 'map.yaml').write_text(yaml.safe_dump({'image': str(root / 'map.pgm'), 'resolution': .05,
        'origin': [-10., -10., 0.], 'negate': 0, 'occupied_thresh': .65, 'free_thresh': .196}))
    original = Path('/opt/ros/humble/share/nav2_bringup/params/nav2_params.yaml')
    params = yaml.safe_load(original.read_text())
    (root / 'upstream_nav2_params.yaml').write_bytes(original.read_bytes())
    for cfg in params.values():
        if isinstance(cfg, dict) and 'ros__parameters' in cfg:
            cfg['ros__parameters']['use_sim_time'] = True
    params['map_server']['ros__parameters']['yaml_filename'] = str(root / 'map.yaml')
    for key in ('global_costmap', 'local_costmap'):
        cfg = params[key][key]['ros__parameters']
        cfg.update(use_sim_time=True, robot_base_frame='base_link', robot_radius=1.2,
                   plugins=['static_layer', 'inflation_layer'], global_frame='map', transform_tolerance=1.)
        cfg['static_layer'] = {'plugin': 'nav2_costmap_2d::StaticLayer', 'map_subscribe_transient_local': True}
        cfg['inflation_layer']['inflation_radius'] = 1.5
        cfg.pop('footprint', None)
    ctrl = params['controller_server']['ros__parameters']
    ctrl['controller_frequency'] = 10.
    ctrl['FollowPath'].update(max_vel_x=.4, max_vel_theta=.6, max_speed_xy=.4, acc_lim_x=1., acc_lim_theta=2.)
    ctrl['general_goal_checker'].update(xy_goal_tolerance=.25, yaw_goal_tolerance=.25)
    (root / 'nav2.yaml').write_text(yaml.safe_dump(params))
    return root


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('root')
    print(prepare(p.parse_args().root))
