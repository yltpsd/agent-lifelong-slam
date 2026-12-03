"""Start a fresh evidence subscriber for exactly one managed RTAB incarnation."""
import argparse
from pathlib import Path

import rclpy

from .monitor import Monitor


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    parser.add_argument('run_id')
    parser.add_argument('map_name')
    parser.add_argument('activation_id')
    parser.add_argument('cutoff', type=int)
    args = parser.parse_args()
    rclpy.init(args=['--ros-args', '-p', 'use_sim_time:=true'])
    node = Monitor(args.root, args.run_id, args.map_name, accept_after_ns=args.cutoff, activation_id=args.activation_id)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.log.close()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
