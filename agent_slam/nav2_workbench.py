"""Recorded map memory and standard Nav2 receipts through the normal workbench."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3

from agent_publication.coordinator import provider_for
from agent_review.reconcile import ReviewRuntime
from agent_runtime.common import require, RuntimeErrorA1
from agent_runtime.runtime import TERMINAL
from memory_v2.geometry import pose
from multisession.snapshot_provider import DatabaseSnapshotProvider
from rtab_live.workbench import RTABWorkbench
from rtab_nav_trial.stack_recovery import StackWorkbench
from rtab_nav_trial.workbench import NavigationCoordinator, OnlineGeometry
from workbench.core import Workbench, navigation_operation
from .nav2_adapter import EVIDENCE, MAP_KEYS, Nav2Inspector, Nav2Runtime


class GateGeometry(OnlineGeometry):
    def observation(self):
        health=self.simulator.health()
        try:
            if (health['fresh'] and health.get('ready') and health['gate']['reliable']
                    and health['map_context']=={key:self.context[key] for key in MAP_KEYS}):
                return health
        except (KeyError,TypeError):
            pass
        return None

    def read_context(self,view='current',expected=None,snapshot_id=None):
        context=DatabaseSnapshotProvider.read_context(self,view,expected,snapshot_id)
        if view=='current':
            try:
                context['execution_session']=self.simulator.config()['executor_session']
            except (OSError,ValueError,RuntimeErrorA1):
                context['execution_session']='unavailable'
            observation=self.observation()
            if observation:
                p=observation['gate']['map_base']
                context.update(localization_valid=True,live_robot_pose_available=True,
                    robot_pose=pose((p['x'],p['y'],0.),(0.,0.,math.sin(p['yaw']/2),math.cos(p['yaw']/2))),
                    pose_stamp_ns=str(observation['pose_stamp_ns']),
                    quality_basis='validated localization gate for the approved simulation execution identity')
        return context

    def navigation_grid(self):
        try:
            grid=json.loads((self.simulator.root.parent/'nav_grid.json').read_text(encoding='utf-8'))
            config=self.simulator.config()
            require(grid['executor_session']==config['executor_session'] and grid['map_epoch']==config['map_epoch'],
                    'MAP_VERSION_MISMATCH')
            require(0<=self.simulator.monotonic()-grid['received_monotonic']<10,'CAPABILITY_UNAVAILABLE')
            require(grid['header']['frame_id']=='map' and grid['info']['resolution']>0
                    and len(grid['data'])==grid['info']['width']*grid['info']['height'],'INVALID_ARGUMENT')
            return grid
        except (OSError,ValueError,TypeError,KeyError,RuntimeErrorA1):
            return None

    def verify_approach(self,context,candidate):
        self.assert_context(context)
        grid=self.navigation_grid()
        if not grid or not context['localization_valid'] or not self.observation() or context['view']!='current':return False
        try:
            return self.verify_grid_approach(grid,candidate)
        except (OSError,ValueError,TypeError,KeyError):
            return False


class Nav2ReviewRuntime(ReviewRuntime):
    inspection_evidence=Nav2Runtime.inspection_evidence
    inspection_source=Nav2Runtime.inspection_source


class Nav2Coordinator(NavigationCoordinator):
    review_runtime=Nav2ReviewRuntime

    def open_review_inspector(self):
        return Nav2Inspector(self.simulator_root) if (self.simulator_root/'effects.sqlite').is_file() else None

    def runtime(self,pointer,folder,receipts=True):
        inspector=Nav2Inspector(self.simulator_root)
        inspector.receipts_visible=receipts
        try:
            provider=GateGeometry(provider_for(pointer['map'],self.root),inspector)
            return Nav2Runtime(folder,provider=provider,mode='SIMULATION',inspector=inspector),inspector
        except BaseException:
            inspector.close()
            raise


class Nav2Workbench(StackWorkbench):
    execution_mode=EVIDENCE

    def __init__(self,root,*args,**kwargs):
        database=Path(root)/'workbench.sqlite'
        if database.is_file() and database.stat().st_size:
            with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                old=db.execute("SELECT value FROM meta WHERE key='execution_backend'").fetchone()
                require(old and old[0]==self.execution_mode,'WORKBENCH_IDENTITY_MISMATCH')
        super().__init__(root,*args,**kwargs)
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)',('execution_backend',self.execution_mode))

    def create_space(self,label,review_fixture=False):
        # Copy only an idle seed; change the copy's execution mode before opening it.
        # Historical seed tasks retain their original OFFLINE mode and evidence.
        result=RTABWorkbench.create_space(self,label,review_fixture)
        coordinator=self.coordinator(result['space_id'])
        database=coordinator.directory()/'tasks.sqlite'
        with closing(sqlite3.connect(database)) as db:
            require(db.execute('SELECT COUNT(*) FROM actions').fetchone()[0]==0,'EXECUTOR_IDENTITY_MISMATCH')
            require(all(row[0] in TERMINAL for row in db.execute('SELECT state FROM tasks')),'RECOVERY_REQUIRED')
            with db:
                db.execute("UPDATE meta SET value='SIMULATION' WHERE key='mode'")
                db.execute('INSERT INTO meta VALUES(?,?)',('executor_kind',EVIDENCE))
        return result

    def coordinator(self,space):
        if space not in self.coords:
            self.coords[space]=Nav2Coordinator(self._space(space)['root'],self.root.parent/'sim')
        return self.coords[space]

    publish_map=RTABWorkbench.publish_map

    def navigation_status(self,runtime):
        def blocked(reason,message,action):
            return {'ready':False,'reason':reason,'message':message,'operator_action':action,
                    'requires_operator_confirmation':False,'equipment_observation':False}
        try:
            config=runtime.inspector.config();session=config['executor_session']
        except FileNotFoundError:
            return blocked('NAVIGATION_EXECUTOR_UNCONFIGURED','导航执行器尚未配置。','START_SIMULATION_EXECUTOR')
        except (OSError,ValueError,RuntimeErrorA1):
            return blocked('NAVIGATION_EXECUTOR_CONFIG_INVALID','导航执行器配置不可用。','CHECK_EXECUTOR_CONFIGURATION')
        # Close the first-request window before the periodic quarantine tick runs.
        for row in runtime.inspector.db.execute("SELECT id FROM effects WHERE state IN ('SENDING','RUNNING','UNKNOWN') AND json_extract(payload,'$.executor_session')!=?",(session,)):
            review=self.db.execute('SELECT status FROM stack_unknown_effects WHERE action_id=?',(row[0],)).fetchone()
            if not review or review[0]=='WAITING_REVIEW':
                return blocked('OLD_EFFECT_REQUIRES_HUMAN_REVIEW','旧导航结果需要先对账。','REVIEW_OLD_EFFECT')
        pending=self.db.execute("SELECT 1 FROM stack_unknown_effects WHERE status='WAITING_REVIEW'").fetchone()
        if pending:return blocked('OLD_EFFECT_REQUIRES_HUMAN_REVIEW','旧导航结果需要先对账。','REVIEW_OLD_EFFECT')
        if config['map_context']!={key:runtime.provider.context[key] for key in MAP_KEYS}:
            return blocked('NAVIGATION_MAP_MISMATCH','执行器使用的地图与当前发布地图不一致。','ACTIVATE_MATCHING_EXECUTOR_MAP')
        health=runtime.inspector.health()
        if not health.get('fresh'):
            return blocked('NAVIGATION_EXECUTOR_OFFLINE','导航执行器没有新鲜状态回执。','START_OR_CHECK_SIMULATION_EXECUTOR')
        if not health.get('gate',{}).get('reliable') or not health.get('pose_stamp_ns'):
            return blocked('LOCALIZATION_NOT_CONFIRMED','定位状态尚未确认，导航保持关闭。','WAIT_FOR_LOCALIZATION_CONFIRMATION')
        if not health.get('ready'):
            return blocked('NAV2_ACTION_UNAVAILABLE','Nav2 目标服务当前不可用。','CHECK_NAV2_ACTION_SERVER')
        if not runtime.provider.observation():
            return blocked('LOCALIZATION_NOT_CONFIRMED','当前定位与地图上下文未确认。','WAIT_FOR_LOCALIZATION_CONFIRMATION')
        if not runtime.provider.navigation_grid():
            return blocked('NAVIGATION_GRID_UNAVAILABLE','导航栅格尚未就绪。','WAIT_FOR_NAVIGATION_GRID')
        return {'ready':True,'reason':None,'message':'仿真导航已就绪。','operator_action':None,
                'requires_operator_confirmation':False,'equipment_observation':False}

    def navigation_ready(self,runtime):return self.navigation_status(runtime)['ready']

    def check_tool(self,turn,name,arguments,runtime):
        if name=='respond_to_task' and self.db.execute(
                "SELECT 1 FROM stack_unknown_effects WHERE status!='RESOLVED' AND task_id=?",(arguments.get('task_id'),)).fetchone():
            raise RuntimeErrorA1('OLD_EFFECT_REQUIRES_HUMAN_REVIEW')
        if navigation_operation(name,arguments,runtime):
            if turn['kind']=='UI_CHAT':require(self.navigation_authorized(turn),'NAVIGATION_AUTHORIZATION_REQUIRED')
            status=self.navigation_status(runtime)
            require(status['ready'],status['reason'],status['message'])

    def project_agent_result(self,turn,result):
        super().project_agent_result(turn,result)
        data=result.get('data')
        if not isinstance(data,dict) or not ('capabilities' in data or 'geometry' in data):return
        runtime=self.adapter(turn['id']).runtime
        status=self.navigation_status(runtime)
        geometry=data.get('geometry')
        if status['ready'] and geometry and not geometry.get('navigation_ready'):
            reason=geometry.get('reason')
            review=reason in ('NEEDS_REVIEW','ANCHOR_ORPHAN')
            status={**status,'ready':False,'reason':'PLACE_BINDING_REQUIRES_REVIEW' if review else 'PLACE_APPROACH_UNAVAILABLE',
                'message':'地点绑定需要人工核对。' if review else '该地点的导航接近位姿尚不可用。',
                'requires_operator_confirmation':review,'operator_action':'CONFIRM_PLACE_BINDING' if review else 'CHECK_PLACE_APPROACH'}
        data.update(navigation=status,navigation_ready=status['ready'])

    def review_action(self,space,action,fields):
        if action in ('hold_unknown','resolve_unknown'):
            return StackWorkbench.review_action(self,space,action,fields)
        return Workbench.review_action(self,space,action,fields)

    def tick(self):
        # Memory tasks and receipt accounting continue while navigation is closed.
        for row in self.db.execute('SELECT id FROM spaces').fetchall():
            space=row[0];coordinator=self.coordinator(space)
            if not coordinator.status()['business_ready']:continue
            with coordinator.lease():
                runtime=self.runtime(space)
                try:
                    config=runtime.inspector.config()
                except (OSError,ValueError,RuntimeErrorA1):
                    config=None
            if config:self.quarantine(space,{'run_id':config['executor_session']})
            with coordinator.lease():
                runtime=self.runtime(space)
                held={item[0] for item in self.db.execute("SELECT task_id FROM stack_unknown_effects WHERE status!='RESOLVED'")}
                tasks=runtime.db.execute("SELECT id FROM tasks WHERE state IN ('RUNNING','COMMITTING','CANCELLING','RECOVERING')").fetchall()
                for task in tasks:
                    if task[0] not in held:runtime.run_until_wait(task[0])

    def state(self,cid=None):
        value=StackWorkbench.state(self,cid)
        value['rtab_catalogue']['scope']='NAV2_GATE_WITH_IMMUTABLE_MAP_SNAPSHOT'
        if value['publication']['business_ready']:
            runtime=self.runtime(value['conversation']['space'])
            ready=self.navigation_ready(runtime)
            value['simulation'].update(ready=ready,evidence_class=EVIDENCE)
            value['navigation']=self.navigation_status(runtime)
            value['stack_recovery']={'phase':'READY' if ready else 'WAITING_EXECUTION_GATE'}
        return value
