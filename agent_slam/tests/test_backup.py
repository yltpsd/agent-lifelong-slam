from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid

from agent_runtime.common import RuntimeErrorA1
from agent_slam.backup import create, restore, verify
from agent_slam.fixture import prepare
from agent_slam.nav2_adapter import Nav2Executor
from agent_slam.nav2_workbench import Nav2Workbench
from agent_slam.tests import test_nav2_workbench as nav2_fixture
from rtab_live.workbench import RTABWorkbench
from workbench.core import Workbench


class PortableBackup(unittest.TestCase):
    def test_existing_destination_path_escape_and_linked_source_are_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'case');app=RTABWorkbench(root/'workbench',True);app.close()
            backup=Path(temp)/'backup';create(root,backup)
            existing=Path(temp)/'existing';existing.mkdir();(existing/'keep.txt').write_text('keep')
            with self.assertRaises(RuntimeErrorA1):restore(backup,existing)
            self.assertEqual((existing/'keep.txt').read_text(),'keep')
            value=json.loads((backup/'BACKUP.json').read_text());value['files']['../outside']={'bytes':0,'sha256':'0'*64}
            (backup/'BACKUP.json').write_text(json.dumps(value))
            destination=Path(temp)/'restored'
            with self.assertRaises(RuntimeErrorA1):restore(backup,destination)
            self.assertFalse(destination.exists());self.assertFalse((Path(temp)/'outside').exists())
            (root/'linked-input').symlink_to(existing/'keep.txt')
            with self.assertRaises(RuntimeErrorA1):create(root,Path(temp)/'linked-backup')

    def test_external_map_assets_and_pending_binding_confirmation_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'original');external=Path(temp)/'external';external.mkdir()
            for name in ('maps','graphs','indexes'):(root/name).rename(external/name)
            for path in (root/'catalog').glob('*_manifest.json'):
                value=json.loads(path.read_text())
                for key in ('database','index','graph'):
                    value[key]=str(external/Path(value[key]).relative_to(root))
                path.write_text(json.dumps(value))
            app=RTABWorkbench(root/'workbench',True);state=app.state();sid=state['conversation']['space']
            app.publish_map(sid,'B',str(uuid.uuid4()),1);app.close()
            backup=Path(temp)/'backup';create(root,backup)
            root.rename(Path(temp)/'source-unavailable');external.rename(Path(temp)/'external-unavailable')
            destination=Path(temp)/'restored';restore(backup,destination)
            app=RTABWorkbench(destination/'workbench',True)
            try:
                review,=app.state()['binding_reviews']
                self.assertEqual(len(review['candidates']),2)
                chosen=app.review_action(sid,'confirm_binding',{'form':review['form'],
                    'option_id':review['candidates'][0]['option_id'],'request_id':str(uuid.uuid4()),'note':'恢复后核对同一观测'})
                self.assertEqual(chosen['reference_node_id'],10)
                app.publish_map(sid,'A',str(uuid.uuid4()),2)
                self.assertEqual(app.state()['publication']['revision'],3)
            finally:app.close()

    def test_waiting_review_release_after_restore_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'case';app=Workbench(root/'workbench',True)
            info=app.create_space('待核对发布',True);sid=info['space_id'];cid=info['conversation_id']
            item=app.state(cid)['reviews']['items'][0]
            self.assertEqual(app.state(cid)['publication']['phase'],'WAITING_REVIEW')
            app.close();backup=Path(temp)/'backup';create(root,backup)
            root.rename(Path(temp)/'source-unavailable');destination=Path(temp)/'restored';restore(backup,destination)
            app=Workbench(destination/'workbench',True)
            try:
                self.assertEqual(app.state(cid)['publication']['phase'],'WAITING_REVIEW')
                fields={'form':item['form'],'disposition':'accept_completed','note':'恢复后核对同一完成回执'}
                accepted=app.review_action(sid,'resolve',fields)
                self.assertEqual(app.review_action(sid,'resolve',fields),accepted)
                released=app.review_action(sid,'finish',{'request_id':accepted['request_id']})
                self.assertEqual(app.review_action(sid,'finish',{'request_id':accepted['request_id']}),released)
                self.assertEqual(app.state(cid)['publication']['phase'],'ACTIVE')
                self.assertEqual(app.runtime(sid).db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],1)
            finally:app.close()

    def test_restore_elsewhere_without_original_files_preserves_text_and_binding_decisions(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'original')
            app=RTABWorkbench(root/'workbench',True)
            state=app.state();cid=state['conversation']['id'];sid=state['conversation']['space']
            entity=state['places'][0]['entity_uuid']
            text='  原文中的路径必须保留：'+str(root)+'\n更正：漏水来源尚未核实。  '
            saved=app.perform(cid,'report',{'entity_uuid':entity,'text':text},str(uuid.uuid4()))
            report=saved['result']['execution']['result']['report_id']
            app.publish_map(sid,'B',str(uuid.uuid4()),1)
            review,=app.state()['binding_reviews']
            fields={'form':review['form'],'option_id':review['candidates'][1]['option_id'],
                    'request_id':str(uuid.uuid4()),'note':'确认第二个有观测对应证据的地点'}
            decision=app.review_action(sid,'confirm_binding',fields)
            app.close()
            backup=Path(temp)/'backup';create(root,backup)
            self.assertFalse(any('connection.json' in name for name in verify(backup)['files']))
            root.rename(Path(temp)/'original-unavailable')
            destination=Path(temp)/'restored';restore(backup,destination)
            app=RTABWorkbench(destination/'workbench',True)
            try:
                state=app.state();runtime=app.runtime(sid)
                context=runtime.begin_turn(app.subject,write=False)
                self.assertEqual(runtime.report(context,report)['text'],text)
                self.assertEqual(runtime.memory.anchors['1']['entity_uuid'],entity)
                self.assertEqual(runtime.memory.anchors['1']['reference_node_id'],11)
                self.assertEqual(app.review_action(sid,'confirm_binding',fields),decision)
                self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0],0)
            finally:app.close()
            # Compose location mappings through a second generation of backup.
            second=Path(temp)/'backup-two';create(destination,second)
            destination.rename(Path(temp)/'restored-unavailable')
            third=Path(temp)/'restored-two';restore(second,third)
            app=RTABWorkbench(third/'workbench',True)
            try:
                self.assertEqual(app.runtime(sid).memory.anchors['1']['reference_node_id'],11)
                app.publish_map(sid,'A',str(uuid.uuid4()),2)
                context=app.runtime(sid).begin_turn(app.subject,write=False)
                self.assertEqual(app.runtime(sid).report(context,report)['text'],text)
            finally:app.close()

    def test_held_unknown_goal_survives_restore_and_navigation_is_closed(self):
        case=nav2_fixture.Nav2WorkbenchTests('test_normal_workbench_commits_nav2_result_once')
        case.setUp()
        app=case.app
        try:
            task=case.start();case.engine.step()
            case.config['executor_session']='executor-two';case.write_config()
            case.engine=Nav2Executor(case.store,case.transport);case.refresh();app.tick()
            review,=app.state()['stack_reviews']
            app.review_action(case.sid,'hold_unknown',{'action_id':review['action_id'],
                'request_id':str(uuid.uuid4()),'note':'保留未知目标，禁止自动重发'})
            app.close();app=None;case.store.close()
            backup=case.root.parent/'backup';create(case.root,backup)
            source=case.root;source.rename(source.with_name('source-unavailable'))
            destination=source.with_name('restored');restore(backup,destination)
            app=Nav2Workbench(destination/'workbench',True);app.tick()
            state=app.state()
            self.assertEqual(state['stack_reviews'][0]['status'],'HELD')
            self.assertFalse(state['simulation']['ready'])
            self.assertEqual(app.runtime(case.sid).task(task)['state'],'RECOVERING')
            with closing(sqlite3.connect(destination/'sim/effects.sqlite')) as db:
                self.assertEqual(db.execute('SELECT state,dispatches FROM effects').fetchone(),('UNKNOWN',1))
            turn=app.enqueue(case.cid,'上次说漏水的地方',False,str(uuid.uuid4()),False)['turn_id']
            job=app.claim_job()
            hit,=app.tool(turn,'find_places',{'query':'漏水','search_by':'report'})['structuredContent']['data']['items']
            history=app.tool(turn,'read_place',{'place_ref':hit['place_ref'],'view':'tasks'})['structuredContent']['data']
            old=next(item for item in history['tasks'] if item['task_id']==task)
            self.assertEqual(old['reconciliation']['status'],'HELD')
            app.complete_job(job['job_id'],'记忆与对账状态已读回')
            self.assertEqual(len(case.transport.sends),1)
        finally:
            if app:app.close()
            case.store.close();case.doCleanups()

    def test_busy_workbench_and_modified_backup_are_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'case');app=RTABWorkbench(root/'workbench',True)
            try:
                with self.assertRaises(RuntimeErrorA1) as error:create(root,Path(temp)/'busy')
                self.assertEqual(error.exception.code,'BACKUP_SOURCE_BUSY')
            finally:app.close()
            backup=Path(temp)/'backup';create(root,backup)
            manifest=verify(backup)
            name=next(name for name in manifest['files'] if name.endswith('/notes.md'))
            with (backup/'data'/name).open('ab') as stream:stream.write(b'changed')
            destination=Path(temp)/'restored'
            with self.assertRaises(RuntimeErrorA1):restore(backup,destination)
            self.assertFalse(destination.exists())

    def test_cold_committed_wal_is_kept(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'case');app=RTABWorkbench(root/'workbench',True);app.close()
            database=root/'workbench/workbench.sqlite'
            code='import sqlite3,os,sys; d=sqlite3.connect(sys.argv[1]); d.execute("PRAGMA journal_mode=WAL"); d.execute("INSERT INTO meta VALUES(?,?)",("wal_probe","committed")); d.commit(); os._exit(0)'
            subprocess.run([sys.executable,'-c',code,str(database)],check=True)
            self.assertTrue(database.with_name(database.name+'-wal').is_file())
            backup=Path(temp)/'backup';create(root,backup)
            root.rename(Path(temp)/'source-unavailable')
            destination=Path(temp)/'restored';restore(backup,destination)
            with closing(sqlite3.connect(destination/'workbench/workbench.sqlite')) as db:
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='wal_probe'").fetchone()[0],'committed')
