"""Optional ROS2 transport for the simulation adapter; localization owns TF."""
import argparse
import fcntl
import json
from pathlib import Path
import time
import uuid

from agent_runtime.common import encode
from memory_v2.persistence import atomic
from .nav2_adapter import Nav2Executor, Nav2Inspector


def run(root,action_name,gate_topic,grid_topic,ros_args):
    # Keep ROS optional for the normal offline install and source checks.
    import rclpy
    from rclpy.node import Node
    from rclpy.action import ActionClient
    from rclpy.clock import Clock, ClockType
    from nav2_msgs.action import NavigateToPose
    from nav_msgs.msg import OccupancyGrid
    from std_msgs.msg import String
    from unique_identifier_msgs.msg import UUID
    from action_msgs.srv import CancelGoal
    from rosidl_runtime_py.convert import message_to_ordereddict

    class Transport:
        def __init__(self,node):
            self.node=node
            self.client=ActionClient(node,NavigateToPose,action_name)
            self.results=node.create_client(NavigateToPose.Impl.GetResultService,action_name+'/_action/get_result')
            self.cancels=node.create_client(CancelGoal,action_name+'/_action/cancel_goal')
            self.inflight={}
            self.cancel_requests={}

        def ready(self):
            return self.client.server_is_ready()

        def watch(self,future,done,failure,timeout=5.):
            # A missing response becomes UNKNOWN; the engine may query the same UUID.
            token=str(uuid.uuid4())
            self.inflight[token]=(None if timeout is None else time.monotonic()+timeout,future,failure)
            def complete(value):
                if self.inflight.pop(token,None) is None:
                    return
                try:
                    done(value.result())
                except Exception as error:
                    self.node.get_logger().error(type(error).__name__)
                    failure()
            future.add_done_callback(complete)

        def expire(self):
            for token,(deadline,future,failure) in list(self.inflight.items()):
                if (deadline is not None and time.monotonic()>=deadline) or (deadline is None and not self.ready()):
                    self.inflight.pop(token,None)
                    future.cancel()
                    failure()

        def send(self,goal_id,target,accepted,finished):
            goal=NavigateToPose.Goal()
            goal.pose.header.frame_id='map'
            goal.pose.header.stamp=self.node.get_clock().now().to_msg()
            xyz=target['translation_xyz_m'];q=target['quaternion_xyzw']
            goal.pose.pose.position.x,goal.pose.pose.position.y,goal.pose.pose.position.z=map(float,xyz)
            goal.pose.pose.orientation.x,goal.pose.pose.orientation.y,goal.pose.pose.orientation.z,goal.pose.pose.orientation.w=map(float,q)
            def response(handle):
                accepted(handle.accepted)
                if handle.accepted:
                    # A known accepted goal can run for longer than an RPC timeout.
                    # Server loss releases this wait into same-UUID recovery.
                    self.watch(handle.get_result_async(),lambda result:finished(result.status),lambda:finished(0),timeout=None)
            self.watch(self.client.send_goal_async(goal,goal_uuid=UUID(uuid=list(uuid.UUID(goal_id).bytes))),
                       response,lambda:finished(0))

        def query(self,goal_id,finished):
            if not self.results.service_is_ready():return False
            request=NavigateToPose.Impl.GetResultService.Request()
            request.goal_id.uuid=list(uuid.UUID(goal_id).bytes)
            self.watch(self.results.call_async(request),lambda result:finished(result.status),lambda:finished(0))
            return True

        def cancel(self,goal_id):
            if goal_id in self.cancel_requests:return self.cancel_requests[goal_id]
            if not self.cancels.service_is_ready():return False
            request=CancelGoal.Request()
            request.goal_info.goal_id.uuid=list(uuid.UUID(goal_id).bytes)
            self.cancel_requests[goal_id]=False
            def failed():self.cancel_requests.pop(goal_id,None)
            def response(result):
                matched=any(bytes(item.goal_id.uuid)==uuid.UUID(goal_id).bytes for item in result.goals_canceling)
                if matched or result.return_code==3:self.cancel_requests[goal_id]=True
                else:failed()
            self.watch(self.cancels.call_async(request),response,failed)
            return False

    class ExecutorNode(Node):
        def __init__(self):
            super().__init__('agent_slam_nav2_executor')
            self.store=Nav2Inspector(root)
            self.transport=Transport(self)
            self.engine=Nav2Executor(self.store,self.transport)
            self.create_subscription(String,gate_topic,self.gate,10)
            self.create_subscription(OccupancyGrid,grid_topic,self.grid,10)
            self.steady_clock=Clock(clock_type=ClockType.STEADY_TIME)
            self.create_timer(.2,self.step,clock=self.steady_clock)
            self.create_timer(.5,self.engine.health,clock=self.steady_clock)

        def gate(self,message):
            try:
                self.engine.update_gate(json.loads(message.data))
            except (ValueError,TypeError,KeyError) as error:
                self.engine.gate.invalidate(str(error))
            self.engine.health()

        def grid(self,message):
            value=message_to_ordereddict(message)
            value.update(executor_session=self.engine.config['executor_session'],map_epoch=self.engine.config['map_epoch'],
                         received_monotonic=time.monotonic())
            atomic(Path(root).parent/'nav_grid.json',encode(value).encode())

        def step(self):
            self.transport.expire()
            self.engine.step()

    root=Path(root).resolve()
    root.mkdir(parents=True,exist_ok=True)
    with (root/'executor.lock').open('a+b') as owner:
        fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
        rclpy.init(args=ros_args)
        node=None
        try:
            node=ExecutorNode()
            rclpy.spin(node)
        except KeyboardInterrupt:
            pass
        finally:
            if node is not None:
                node.store.close()
                node.destroy_node()
            if rclpy.ok():rclpy.shutdown()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--action',default='/navigate_to_pose')
    parser.add_argument('--gate-topic',default='/go2edge/localization/gate')
    parser.add_argument('--grid-topic',default='/global_costmap/costmap')
    args,ros_args=parser.parse_known_args()
    if not args.action.startswith('/') or args.action.endswith('/'):
        parser.error('--action must be an absolute ROS action name')
    run(args.root,args.action,args.gate_topic,args.grid_topic,ros_args)


if __name__=='__main__':main()
