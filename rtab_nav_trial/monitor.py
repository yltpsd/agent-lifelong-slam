"""Record native RTAB matches and the TF and grid consumed by Nav2."""
import json
import sys
import time
from pathlib import Path

import rclpy
from rclpy.clock import Clock, ClockType
from rclpy.node import Node
from rclpy.qos import QoSProfile, DurabilityPolicy
from rclpy.time import Time
from geometry_msgs.msg import PoseWithCovarianceStamped
from nav_msgs.msg import OccupancyGrid
from rtabmap_msgs.msg import Info, MapGraph
from tf2_ros import Buffer, TransformListener, TransformException
from rosidl_runtime_py.convert import message_to_ordereddict
from memory_v2.persistence import atomic


def stamp(header):
    return header.stamp.sec * 10**9 + header.stamp.nanosec


class Monitor(Node):
    def __init__(self, root, run_id, map_name='A_rebuilt', evidence_root=None, accept_after_ns=0, activation_id=None):
        super().__init__('rtab_nav_evidence')
        self.root = evidence_root or root
        self.accept_after_ns = accept_after_ns
        self.run_id = run_id
        self.activation_id = activation_id
        self.info_count = 0
        self.graph = None
        self.match = None
        self.pose = None
        self.pose_candidates = {}
        self.match_candidates = {}
        self.confirmed = None
        self.grid = None
        self.buffer = Buffer()
        self.listener = TransformListener(self.buffer, self)
        manifest = json.loads((root / 'catalog' / (map_name + '_manifest.json')).read_text())
        self.lineage = manifest['database_sha256']
        graph = json.loads(Path(manifest['graph']).read_text())['graph']
        self.ids = set(graph['poses_id'])
        self.log = (root / 'localization_events.jsonl').open('a', buffering=1)
        self.create_subscription(Info, '/rtabmap/info', self.on_info, 10)
        self.create_subscription(MapGraph, '/rtabmap/mapGraph', self.on_graph, 10)
        self.create_subscription(PoseWithCovarianceStamped, '/rtabmap/localization_pose', self.on_pose, 10)
        topic = json.loads((root / 'trial.json').read_text())['costmap_topic']
        self.create_subscription(OccupancyGrid, topic, self.on_grid,
                                 QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.create_timer(.25, self.save, clock=Clock(clock_type=ClockType.STEADY_TIME))

    def on_info(self, msg):
        if stamp(msg.header) <= self.accept_after_ns:
            return
        self.info_count += 1
        key = msg.loop_closure_id or msg.proximity_detection_id
        if key in self.ids:
            event = {'matched_node': key, 'stamp_ns': stamp(msg.header), 'received': time.monotonic()}
            self.match_candidates[event['stamp_ns']] = event
            self.confirm(event['stamp_ns'])

    def on_graph(self, msg):
        if stamp(msg.header) <= self.accept_after_ns:
            return
        self.graph = {'stamp_ns': stamp(msg.header), 'trusted_catalogue_ids': len(self.ids.intersection(msg.poses_id)),
                      'frame': msg.header.frame_id, 'received': time.monotonic()}

    def on_pose(self, msg):
        if stamp(msg.header) <= self.accept_after_ns:
            return
        self.pose = {'stamp_ns': stamp(msg.header), 'frame': msg.header.frame_id,
                     'pose': message_to_ordereddict(msg.pose.pose), 'variance_x': msg.pose.covariance[0]}
        self.pose_candidates[self.pose['stamp_ns']] = self.pose
        self.confirm(self.pose['stamp_ns'])

    def confirm(self, key):
        pose = self.pose_candidates.get(key)
        match = self.match_candidates.get(key)
        if match and pose and pose['frame'] == 'map' and 0 <= pose['variance_x'] < 9999:
            self.match = match
            self.confirmed = pose
            self.log.write(json.dumps({'native_match': match, 'localization_pose': pose}) + '\n')
        for items in (self.pose_candidates, self.match_candidates):
            for stamp_key in list(items)[:-12]:
                del items[stamp_key]

    def on_grid(self, msg):
        self.grid = message_to_ordereddict(msg)
        atomic(self.root / 'nav_grid.json', json.dumps(self.grid).encode())

    def save(self):
        try:
            map_odom = self.buffer.lookup_transform('map', 'odom', Time())
            robot = self.buffer.lookup_transform('map', 'base_link', Time())
        except TransformException:
            map_odom = robot = None
        now = time.monotonic()
        localization_confirmed = bool(self.confirmed and self.pose and self.pose['frame'] == 'map'
            and 0 <= self.pose['variance_x'] < 9999)
        live = bool(map_odom and robot and self.graph and now - self.graph['received'] < 3
                    and self.graph['trusted_catalogue_ids'] and self.grid and localization_confirmed)
        value = {'ready': live, 'run_id': self.run_id, 'db_lineage': self.lineage, 'observed_monotonic': now,
                 'activation_id': self.activation_id, 'native_info_count': self.info_count,
                 'native_match': self.match, 'native_graph': self.graph, 'confirmed_pose': self.confirmed, 'localization_pose': self.pose,
                 'map_to_odom': message_to_ordereddict(map_odom) if map_odom else None,
                 'map_to_base': message_to_ordereddict(robot) if robot else None,
                 'grid': [self.grid['info']['width'], self.grid['info']['height']] if self.grid else None}
        atomic(self.root / 'localization.json', json.dumps(value).encode())


def main():
    root, run_id = Path(sys.argv[1]), sys.argv[2]
    rclpy.init(args=sys.argv[3:])
    monitor = Monitor(root, run_id)
    try:
        rclpy.spin(monitor)
    except KeyboardInterrupt:
        pass
    finally:
        monitor.log.close()
        monitor.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
