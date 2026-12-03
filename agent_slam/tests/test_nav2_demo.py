import json
from pathlib import Path
import tempfile
import unittest
import uuid

from agent_slam.fixture import prepare
from agent_slam.nav2_demo import configure
from rtab_live.workbench import RTABWorkbench


class PublishedSimulationMap(unittest.TestCase):
    def test_restart_uses_the_workbenchs_published_map_and_alignment_epoch(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'case')
            app=RTABWorkbench(root/'workbench',True)
            space=app.state()['conversation']['space']
            app.publish_map(space,'B',str(uuid.uuid4()),1);app.close()
            config=root/'config';config.mkdir()
            (config/'world.sdf').write_text('<sdf><world><model name="vehicle_blue"><pose>0 0 0.325 0 0 0</pose></model></world></sdf>')
            commands,env=configure(config,root,str(uuid.uuid4()),[('world_tf',['static-tf']),('executor',['old-worker'])])
            settings=json.loads((root/'sim/executor.json').read_text())
            target=json.loads((root/'catalog/B_manifest.json').read_text())
            self.assertEqual(settings['map_context']['db_lineage'],target['database_sha256'])
            self.assertEqual(settings['robot_alignment_epoch'],2)
            self.assertEqual(commands[-1][0],'executor')
            self.assertIn('--x',commands[0][1])
            self.assertEqual(env['ROS_DOMAIN_ID'],'137')
