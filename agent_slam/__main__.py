"""One manual entry point for persistent offline and recorded-map workspaces."""
import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--backend', choices=('offline', 'recorded', 'rtab-nav', 'nav2-sim'), default='offline')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--test-mode', action='store_true')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('--port must be between 0 and 65535')
    if args.backend == 'nav2-sim':
        from agent_slam.nav2_workbench import Nav2Workbench
        from rtab_live.server import serve
        app = Nav2Workbench(args.root, args.test_mode)
        serve(app, args.port, tick=app.tick)
    elif args.backend == 'rtab-nav':
        from rtab_nav_trial.stack_recovery import StackWorkbench
        from rtab_live.server import serve
        app = StackWorkbench(args.root, args.test_mode)
        serve(app, args.port, tick=app.tick)
    elif args.backend == 'recorded':
        from rtab_live.workbench import RTABWorkbench
        from rtab_live.server import serve
        app = RTABWorkbench(args.root, args.test_mode)
        serve(app, args.port)
    else:
        from workbench.core import Workbench
        from workbench.server import serve
        app = Workbench(args.root, args.test_mode)
        serve(app, args.port)


if __name__ == '__main__':
    main()
