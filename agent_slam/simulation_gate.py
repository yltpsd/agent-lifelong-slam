"""Synthetic localization gate derived only from the isolated Gazebo odometry."""
import argparse
import math

from agent_runtime.common import encode
from .nav2_adapter import configuration


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',required=True)
    args,ros_args=parser.parse_known_args()
    from pathlib import Path
    settings=configuration(Path(args.root)/'executor.json')
    if settings.get('source')!='GAZEBO_KNOWN_WORLD_SYNTHETIC_GATE':
        parser.error('this fixture requires an explicitly synthetic simulation configuration')
    if settings.get('simulation_map_to_odom_xyz_m')!=[-3.,0.,0.]:
        parser.error('the demonstration requires its known map/odom transform')
    import rclpy
    from rclpy.node import Node
    from nav_msgs.msg import Odometry
    from std_msgs.msg import String
    from geometry_msgs.msg import TransformStamped
    from tf2_ros import TransformBroadcaster

    class SyntheticGate(Node):
        def __init__(self):
            super().__init__('agent_slam_synthetic_gate')
            self.sequence=0
            self.tf=TransformBroadcaster(self)
            self.publisher=self.create_publisher(String,'/go2edge/localization/gate',10)
            self.create_subscription(Odometry,'/odom',self.odom,20)

        def odom(self,message):
            self.sequence+=1
            p=message.pose.pose.position;q=message.pose.pose.orientation
            yaw=math.atan2(2*(q.w*q.z+q.x*q.y),1-2*(q.y*q.y+q.z*q.z))
            stamp=message.header.stamp.sec*10**9+message.header.stamp.nanosec
            tf=TransformStamped()
            tf.header=message.header;tf.header.frame_id='odom';tf.child_frame_id='base_link'
            tf.transform.translation.x,tf.transform.translation.y,tf.transform.translation.z=p.x,p.y,p.z
            tf.transform.rotation=q
            self.tf.sendTransform(tf)
            gate={'schema':'go2edge.mid360.localization.v1','session_id':settings['robot_session'],
                'map_id':settings['robot_map_id'],'map_manifest_sha256':settings['robot_manifest_sha256'],
                'alignment_epoch':settings['robot_alignment_epoch'],'gate_sequence':self.sequence,
                'bridge_sequence':self.sequence,'source_sequence':self.sequence,'adapter_sequence':self.sequence,
                'reliable':True,'estimate_available':True,'pose_valid':True,'mode':'mid360_lio',
                'map_base':{'x':p.x-3.,'y':p.y,'yaw':yaw},'pose_unix_ns':stamp,
                'reason':'SYNTHETIC_GAZEBO_ODOMETRY_NOT_REAL_LOCALIZATION'}
            self.publisher.publish(String(data=encode(gate)))

    rclpy.init(args=ros_args)
    node=SyntheticGate()
    try:rclpy.spin(node)
    except KeyboardInterrupt:pass
    finally:
        node.destroy_node()
        if rclpy.ok():rclpy.shutdown()


if __name__=='__main__':main()
