"""CPU-only Nav2 action executor with a durable, non-redispatching receipt ledger."""
import argparse
import json
import os
import time
import uuid
from pathlib import Path
import rclpy
from rclpy.node import Node
from rclpy.action import ActionClient
from rclpy.clock import Clock, ClockType
from nav2_msgs.action import NavigateToPose
from nav_msgs.msg import Odometry
from geometry_msgs.msg import TransformStamped
from tf2_ros import TransformBroadcaster
from unique_identifier_msgs.msg import UUID
from action_msgs.srv import CancelGoal
from .adapter import GazeboInspector
from agent_runtime.common import encode


class Executor(Node):
    def __init__(self, root, run_id):
        super().__init__('lifelong_sim_executor')
        self.store = GazeboInspector(root)
        self.run_id = run_id
        self.latest = None
        self.odom_at = 0
        self.pending = {}
        self.cancel_sent = set()
        self.client = ActionClient(self, NavigateToPose, '/navigate_to_pose')
        self.result_client = self.create_client(NavigateToPose.Impl.GetResultService, '/navigate_to_pose/_action/get_result')
        self.cancel_client = self.create_client(CancelGoal, '/navigate_to_pose/_action/cancel_goal')
        self.tf = TransformBroadcaster(self)
        self.create_subscription(Odometry, '/odom', self.odom, 20)
        # Liveness is wall-execution time, independent of Gazebo's real-time factor.
        # Nav2 goals and odometry still carry ROS simulation timestamps.
        self.steady_clock = Clock(clock_type=ClockType.STEADY_TIME)
        self.create_timer(.2, self.step, clock=self.steady_clock)
        self.create_timer(.5, self.health, clock=self.steady_clock)
        self.trace = (Path(root) / 'trajectory.jsonl').open('a', buffering=1)
        # A restart cannot establish whether SENDING reached the action server.
        # Recover by UUID, never issue a fresh navigation goal for these rows.
        with self.store.db:
            self.store.db.execute("UPDATE effects SET state='UNKNOWN' WHERE state IN ('SENDING','RUNNING')")

    def odom(self, msg):
        self.latest = msg
        self.odom_at = time.monotonic()
        tf = TransformStamped()
        tf.header = msg.header
        tf.header.frame_id = 'odom'
        tf.child_frame_id = 'base_link'
        p = msg.pose.pose.position
        tf.transform.translation.x, tf.transform.translation.y, tf.transform.translation.z = p.x, p.y, p.z
        tf.transform.rotation = msg.pose.pose.orientation
        self.tf.sendTransform(tf)

    def health(self):
        fresh = time.monotonic() - self.odom_at < 2
        p = self.latest.pose.pose.position if self.latest else None
        value = {'stamp': time.time(), 'monotonic_stamp': time.monotonic(), 'run_id': self.run_id,
                 'ready': fresh and self.client.server_is_ready(), 'odom_fresh': fresh,
                 'pose': [p.x, p.y, p.z] if p else None,
                 'evidence_class': 'GAZEBO_SIM', 'localization': 'GAZEBO_ODOMETRY_KNOWN_WORLD',
                 'observation_scope': 'NAVIGATION_ONLY_NO_EQUIPMENT_SENSOR'}
        target = self.store.root / 'health.json'
        tmp = target.with_suffix('.tmp')
        tmp.write_text(encode(value))
        os.replace(tmp, target)
        self.trace.write(encode(value) + '\n')

    def finish(self, aid, status, result=None):
        states = {4: 'SUCCEEDED', 5: 'CANCELLED', 6: 'FAILED'}
        if status not in states:
            with self.store.db:
                self.store.db.execute("UPDATE effects SET state='UNKNOWN' WHERE id=?", (aid,))
                self.store.event(aid, 'result_unknown', {'status': status})
            self.pending.pop(aid, None)
            return
        row = self.store.db.execute('SELECT * FROM effects WHERE id=?', (aid,)).fetchone()
        p = self.latest.pose.pose.position if self.latest else None
        target = json.loads(row['payload'])['target_pose']['translation_xyz_m']
        text = ('Gazebo/Nav2 仿真导航已到达目标。' if status == 4 else 'Gazebo/Nav2 仿真导航未完成：' + states[status] + '。')
        text += '此记录只证明仿真导航结果，未检查设备状态。'
        value = {'text': text, 'evidence_class': 'GAZEBO_SIM', 'nav2_status': status,
                 'simulator_run': self.run_id, 'target_xyz_m': target,
                 'final_odom_xyz_m': [p.x, p.y, p.z] if p else None,
                 'equipment_observed': False}
        with self.store.db:
            self.store.db.execute('UPDATE effects SET state=?,result=?,updated=? WHERE id=?',
                                  (states[status], encode(value), time.time(), aid))
            self.store.event(aid, 'nav2_terminal_result', value)
        self.pending.pop(aid, None)

    def goal_response(self, aid, future):
        try:
            handle = future.result()
            if not handle.accepted:
                self.finish(aid, 6)
                return
            with self.store.db:
                self.store.db.execute("UPDATE effects SET state='RUNNING' WHERE id=?", (aid,))
                self.store.event(aid, 'nav2_accepted')
            future = handle.get_result_async()
            self.pending[aid] = future
            future.add_done_callback(lambda f: self.result(aid, f))
        except Exception as exc:
            self.get_logger().error(type(exc).__name__)
            self.finish(aid, 0)

    def result(self, aid, future):
        try:
            self.finish(aid, future.result().status)
        except Exception:
            self.finish(aid, 0)

    def step(self):
        if not self.client.server_is_ready():
            return
        pending = self.store.db.execute("SELECT * FROM effects WHERE state NOT IN ('SUCCEEDED','FAILED','CANCELLED') ORDER BY created").fetchall()
        # Previous worlds retain their evidence, but only this world's effects own its executor.
        rows = [row for row in pending if json.loads(row['payload'])['simulator_run'] == self.run_id]
        for row in rows:
            aid = row['id']
            payload = json.loads(row['payload'])
            if payload['simulator_run'] != self.run_id:
                continue  # World restarted: prior effect is not silently rerun.
            if row['cancel_requested'] and row['goal_uuid'] and aid not in self.cancel_sent:
                if self.cancel_client.service_is_ready():
                    request = CancelGoal.Request()
                    request.goal_info.goal_id.uuid = list(uuid.UUID(row['goal_uuid']).bytes)
                    self.cancel_client.call_async(request)
                    self.cancel_sent.add(aid)
            if aid in self.pending:
                continue
            if row['state'] == 'UNKNOWN' and row['goal_uuid']:
                if self.result_client.service_is_ready():
                    request = NavigateToPose.Impl.GetResultService.Request()
                    request.goal_id.uuid = list(uuid.UUID(row['goal_uuid']).bytes)
                    future = self.result_client.call_async(request)
                    self.pending[aid] = future
                    future.add_done_callback(lambda f, a=aid: self.result(a, f))
                continue
            if row['state'] != 'PREPARED' or any(x['state'] in ('SENDING', 'RUNNING', 'UNKNOWN') for x in rows):
                continue
            if time.monotonic() - self.odom_at > 2:
                continue
            goal_id = uuid.uuid5(uuid.NAMESPACE_URL, 'lifelong-simulation:' + aid)
            with self.store.db:
                self.store.db.execute("UPDATE effects SET state='SENDING',goal_uuid=?,dispatches=dispatches+1 WHERE id=?", (str(goal_id), aid))
                self.store.event(aid, 'nav2_send_intent', {'goal_uuid': str(goal_id)})
            goal = NavigateToPose.Goal()
            goal.pose.header.frame_id = 'map'
            goal.pose.header.stamp = self.get_clock().now().to_msg()
            xyz = payload['target_pose']['translation_xyz_m']
            q = payload['target_pose']['quaternion_xyzw']
            goal.pose.pose.position.x, goal.pose.pose.position.y = float(xyz[0]), float(xyz[1])
            goal.pose.pose.orientation.x, goal.pose.pose.orientation.y, goal.pose.pose.orientation.z, goal.pose.pose.orientation.w = map(float, q)
            future = self.client.send_goal_async(goal, goal_uuid=UUID(uuid=list(goal_id.bytes)))
            self.pending[aid] = future
            future.add_done_callback(lambda f, a=aid: self.goal_response(a, f))
            break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--run-id', required=True)
    args, ros_args = parser.parse_known_args()
    rclpy.init(args=ros_args)
    node = Executor(args.root, args.run_id)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.trace.close()
        node.store.close()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
