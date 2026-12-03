"""Offline memory adapter. Never imports ROS or connects to a robot."""
from pathlib import Path
import sys

UPSTREAM = Path(__file__).resolve().parents[1] / 'vendor/evergreen/adapters/agent/egs'
if str(UPSTREAM) not in sys.path:
    sys.path.insert(0, str(UPSTREAM))
__version__ = '0.1.0'
