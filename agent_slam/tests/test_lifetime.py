from pathlib import Path
import tempfile
import unittest
import uuid

from agent_runtime.common import RuntimeErrorA1
from agent_slam.fixture import prepare
from rtab_live.workbench import RTABWorkbench


class RepeatedSessions(unittest.TestCase):
    def test_reports_and_old_tasks_survive_growth_and_four_publications(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'case')
            app=RTABWorkbench(root/'workbench',True)
            try:
                cid=app.state()['conversation']['id']
                sid=app.conversation(cid)['space']
                originals=[]
                places=[]
                for i in range(6):
                    value=app.perform(cid,'register',{'name':'检查点'+str(i)},str(uuid.uuid4()))
                    places.append(value['result']['execution']['entity_uuid'])
                for cycle in range(4):
                    for eid in places:
                        for text in ('漏水记录第'+str(cycle)+'轮','更正说明第'+str(cycle)+'轮：前条积水来源待核实。'):
                            saved=app.perform(cid,'report',{'entity_uuid':eid,'text':text},str(uuid.uuid4()))
                            originals.append((eid,saved['result']['execution']['result']['report_id'],text))
                    app.publish_map(sid,'B' if cycle%2==0 else 'A',str(uuid.uuid4()),cycle+1)
                    app.close()
                    app=RTABWorkbench(root/'workbench',True)
                runtime=app.runtime(sid)
                context=runtime.begin_turn(app.subject,write=False)
                for eid,rid,text in originals:
                    detail=runtime.report(context,rid)
                    self.assertEqual((detail['entity_uuid'],detail['text']),(eid,text))
                self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],49)
                self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0],0)
                first=runtime._place_tasks(context,places[0])
                tasks=list(first['tasks'])
                cursor=first['cursor']
                while cursor:
                    page=runtime._place_tasks(context,places[0],cursor)
                    tasks.extend(page['tasks'])
                    cursor=page['cursor']
                self.assertEqual(len(tasks),9)
                self.assertEqual(len({task['task_id'] for task in tasks}),9)
                self.assertTrue(any(task['template_id']=='register_place' for task in tasks))
                app.perform(cid,'report',{'entity_uuid':places[0],'text':'新的更新'},str(uuid.uuid4()))
                with self.assertRaises(RuntimeErrorA1) as error:
                    runtime._place_tasks(context,places[0],first['cursor'])
                self.assertEqual(error.exception.code,'STALE_REFERENCE')
            finally:
                app.close()
