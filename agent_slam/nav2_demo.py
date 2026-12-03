"""Public synthetic-map Gazebo/Nav2 demonstration; no physical robot input."""
import argparse
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from agent_publication.coordinator import provider_for
from agent_runtime.common import encode
from .fixture import prepare
from .nav2_adapter import MAP_KEYS


def configure(config,root,run_id,commands):
    pointers=list((root/'workbench/spaces').glob('*/publication/CURRENT.json'))
    if len(pointers)>1:raise ValueError('the public simulation requires one workbench map space')
    spec=(json.loads(pointers[0].read_text(encoding='utf-8'))['map'] if pointers else
          {'kind':'recorded','manifest':str(root/'catalog/A_manifest.json')})
    provider=provider_for(spec,root/'workbench')
    settings={'execution_mode':'SIMULATION','executor_session':run_id,'robot_session':run_id,
        'robot_map_id':'synthetic-agent-site','robot_manifest_sha256':provider.context['db_lineage'],
        'robot_alignment_epoch':int(provider.context['alignment_epoch']),
        'map_context':{key:provider.context[key] for key in MAP_KEYS},
        'simulation_map_to_odom_xyz_m':[-3.,0.,0.],
        'source':'GAZEBO_KNOWN_WORLD_SYNTHETIC_GATE'}
    (root/'sim').mkdir(exist_ok=True)
    (root/'sim/executor.json').write_text(encode(settings))
    tree=ET.parse(config/'world.sdf')
    tree.find("world/model[@name='vehicle_blue']/pose").text='-3 0 0.325 0 0 0'
    tree.write(config/'world.sdf',encoding='utf-8',xml_declaration=True)
    commands=[item for item in commands if item[0]!='executor']
    commands=[(name,argv+['--x','-3']) if name=='world_tf' else (name,argv) for name,argv in commands]
    commands.extend([
        ('synthetic_gate',['python3','-m','agent_slam.simulation_gate','--root',str(root/'sim'),
                           '--ros-args','-p','use_sim_time:=true']),
        ('executor',['python3','-m','agent_slam.nav2_ros','--root',str(root/'sim'),
                     '--ros-args','-p','use_sim_time:=true'])])
    return commands,{'ROS_DOMAIN_ID':'137','IGN_PARTITION':'agent_slam_nav2_'+run_id}


def tick(root,processes,commands,folder,env):
    pass


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    print(prepare(parser.parse_args().root))


if __name__=='__main__':main()
