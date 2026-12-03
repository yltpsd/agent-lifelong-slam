"""Reuse S1 processes and add the official Gazebo lidar plus native RTAB."""
import copy
import json
import os
import signal
import subprocess
import time
import yaml
from memory_v2.persistence import atomic


def active_state(root,value):atomic(root/'active_rtab.json',json.dumps(value).encode())
from pathlib import Path
import xml.etree.ElementTree as ET

HERE=Path(__file__).resolve().parent


def configure(config,root,run_id,commands):
    tree=ET.parse(config/'world.sdf');world=tree.getroot().find('world')
    official=ET.parse(HERE/'assets/upstream_gpu_lidar.sdf').getroot()
    sensors=official.find("world/plugin[@filename='ignition-gazebo-sensors-system']")
    world.append(copy.deepcopy(sensors))
    sensor=copy.deepcopy(official.find('.//sensor'))
    sensor.find('topic').text='/lidar'
    sensor.find('update_rate').text='5'
    sensor.find('lidar/scan/horizontal/min_angle').text='-3.141592653589793'
    sensor.find('lidar/scan/horizontal/max_angle').text='3.141592653589793'
    sensor.find('lidar/range/max').text='20'
    sensor.find('visualize').text='false'
    ET.SubElement(sensor,'pose').text='.15 0 .8 0 0 0'
    robot=world.find("model[@name='vehicle_blue']")
    robot.find("link[@name='chassis']").append(sensor)
    # Asymmetric scene outside the first navigation corridor.
    for name,xyz,size in [('pillar_a','-4 3 1','1 1 2'),('pillar_b','5 -4 1','1.5 .8 2'),('pillar_c','-3 -5 1','.7 2 2')]:
        model=ET.SubElement(world,'model',name=name);ET.SubElement(model,'static').text='true';ET.SubElement(model,'pose').text=xyz+' 0 0 0'
        link=ET.SubElement(model,'link',name='pillar')
        for kind in ('collision','visual'):
            obj=ET.SubElement(link,kind,name=kind);ET.SubElement(ET.SubElement(ET.SubElement(obj,'geometry'),'box'),'size').text=size
    tree.write(config/'world.sdf',encoding='utf-8',xml_declaration=True)
    output=[]
    for name,args in commands:
        args=list(args)
        if name=='gazebo':args.insert(-1,'--headless-rendering')
        if name=='bridge':args+=['/lidar/points@sensor_msgs/msg/PointCloud2[ignition.msgs.PointCloudPacked']
        output.append((name,args))
    (root/'rtab').mkdir(exist_ok=True)
    active_state(root,{'database':'session_A.db','generation':1,'phase':'MAPPING','accept_after_ns':0})
    parameters={'use_sim_time':True,'frame_id':'base_link','odom_frame_id':'odom','map_frame_id':'rtab_map','publish_tf':False,
      'subscribe_depth':False,'subscribe_rgb':False,'subscribe_scan_cloud':True,'qos_scan':1,
      'database_path':str(root/'rtab/session_A.db'),'Reg/Strategy':'1','RGBD/ProximityBySpace':'true',
      'Mem/IncrementalMemory':'true','Mem/InitWMWithAllNodes':'true','Grid/Sensor':'0','Grid/3D':'true','Grid/RayTracing':'true'}
    (config/'rtab.yaml').write_text(yaml.safe_dump({'/**':{'ros__parameters':parameters}}))
    output.extend([
      ('lidar_tf',['ros2','run','tf2_ros','static_transform_publisher','--x','-0.001427','--z','1.3',
                   '--frame-id','base_link','--child-frame-id','vehicle_blue/chassis/gpu_lidar']),
      ('rtab',['ros2','run','rtabmap_slam','rtabmap','--ros-args','-r','__ns:=/rtabmap','--params-file',str(config/'rtab.yaml'),
        '-r','scan_cloud:=/lidar/points']),
      ('capture',['python3','-m','rtab_live.capture','--root',str(root),'--run-id',run_id,'--ros-args','-p','use_sim_time:=true'])
    ])
    return output,{'EGL_PLATFORM':'surfaceless','GALLIUM_DRIVER':'llvmpipe','LIBGL_ALWAYS_SOFTWARE':'1'}


def tick(root,processes,commands,folder,env):
    request=root/'rtab_control.json'
    if not request.exists():return
    job=json.loads(request.read_text());request.rename(root/('rtab_control_'+job['id']+'.json'))
    assert job['operation'] in ('stop','switch')
    active=json.loads((root/'active_rtab.json').read_text());active['phase']='STOPPING'
    active_state(root,active)
    previous=next((x for x in processes if x[0]=='rtab'),None)
    if previous:
        os.killpg(previous[1].pid,signal.SIGINT);previous[1].wait(timeout=30);previous[2].close();processes.remove(previous)
    active['phase']='STOPPED'
    if job['operation']=='switch':
        name=job['database'];assert name.endswith('.db') and name[:-3].replace('_','').isalnum()
        args=list(next(args for label,args in commands if label=='rtab'))
        args+=['-p','database_path:='+str(root/'rtab'/name)]
        log=(folder/('rtab_'+str(time.time_ns())+'.log')).open('wb')
        process=subprocess.Popen(args,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True);processes.append(('rtab',process,log))
        cutoff=json.loads((root/'capture/health.json').read_text()).get('clock_ns',0)
        active.update(database=name,generation=active['generation']+1,phase='MAPPING',accept_after_ns=cutoff)
    active_state(root,active)
    (root/'rtab_control_result.json').write_text(json.dumps({'id':job['id'],'active':active,'completed':True}))
