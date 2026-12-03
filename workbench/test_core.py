import tempfile,unittest,uuid
from pathlib import Path
from workbench.core import Workbench
from agent_runtime.common import RuntimeErrorA1

class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)/'work';self.app=Workbench(self.root,True)
        self.cid=self.app.state()['conversation']['id'];self.sid=self.app.conversation(self.cid)['space']
    def tearDown(self):self.app.close();self.tmp.cleanup()
    def op(self,name,fields,nonce=None):return self.app.perform(self.cid,name,fields,nonce or str(uuid.uuid4()))
    def create(self,name='二楼设备柜'):
        result=self.op('register',{'name':name});return result['result']['execution']['entity_uuid']
    def test_exact_original_and_no_transport_duplicate(self):
        entity=self.create();text='  用户原文：灯未亮。\n第二行 <script>不可执行</script>\n尾部空格  '
        nonce=str(uuid.uuid4());first=self.op('report',{'entity_uuid':entity,'text':text},nonce)
        self.assertEqual(first,self.op('report',{'entity_uuid':entity,'text':text},nonce))
        data=self.op('history',{'entity_uuid':entity})['result']['data'];self.assertEqual(data['report_count'],1)
        full=self.app.report_detail(self.sid,data['reports'][0]['report_id']);self.assertEqual(full['text'],text)
        self.assertEqual(full['source_subject'],self.app.subject)

    def test_review_projection_keeps_test_fixture_adapter_compatible(self):
        import json
        from agent_runtime import SimulatedInspector
        self.create()
        sid=self.sid
        runtime=self.app.runtime(sid)
        task=runtime.db.execute('SELECT id FROM tasks').fetchone()[0]
        inspector=SimulatedInspector(self.root/'projection_fixture.sqlite')
        self.addCleanup(inspector.close)
        runtime.inspector=inspector
        review=self.app.coordinator(sid).review_db
        with review:
            review.execute('INSERT INTO requests(id,principal,status,release_status,plan) VALUES(?,?,?,?,?)',
                (str(uuid.uuid4()),self.app.subject,'APPLIED','DONE',json.dumps({'task_id':task,'action_id':'synthetic-action'})))
        tid=self.app.enqueue(self.cid,'查看任务',False,str(uuid.uuid4()))['turn_id']
        job=self.app.claim_job()
        result=self.app.tool(tid,'get_task',{'task_id':task})['structuredContent']
        self.assertEqual(result['data']['reconciliation'],{'status':'APPLIED','release_status':'DONE','result_known':True})
        self.app.complete_job(job['job_id'],'读取完成')
    def test_real_choice_click_uses_current_receipt(self):
        self.create('一楼配电柜');second=self.create('二楼配电柜')
        self.op('review',{'name':'配电柜'});t=next(x for x in self.app.state(self.cid)['tasks'] if x['state']=='WAITING_SELECTION')
        choice=next(x for x in t['choices'] if x['name']=='二楼配电柜')
        result=self.op('task_action',{'form':t['form'],'action':'select','option_id':choice['option_id']})
        self.assertEqual(result['result']['execution']['entity_uuid'],second)
        self.assertEqual(result['result']['execution']['state'],'SUCCEEDED')
    def test_multiple_turns_and_bounded_agent_budget(self):
        for i in range(10):self.create('点'+str(i))
        turn=self.app.enqueue(self.cid,'查询状态',False,str(uuid.uuid4()))['turn_id'];job=self.app.claim_job()
        self.assertEqual(self.app.ticket_turn(job['ticket']),turn)
        for _ in range(8):self.assertFalse(self.app.tool(turn,'get_system_context',{})['isError'])
        with self.assertRaises(RuntimeErrorA1):self.app.tool(turn,'get_system_context',{})
        self.app.complete_job(job['job_id'],'已查询');self.create('下一轮可以继续')
    def test_model_cannot_record_without_current_user_consent(self):
        entity=self.create();tid=self.app.enqueue(self.cid,'仅查询，不记录',False,str(uuid.uuid4()))['turn_id'];job=self.app.claim_job()
        found=self.app.tool(tid,'find_places',{'query':'二楼设备柜'})['structuredContent']['data']['items'][0]
        denied=self.app.tool(tid,'record_user_report',{'place_ref':found['place_ref'],'message_ref':'message_forged'})
        self.assertTrue(denied['isError']);self.assertEqual(denied['structuredContent']['error']['code'],'EVIDENCE_REQUIRED')
        self.app.complete_job(job['job_id'],'未记录');self.assertEqual(self.op('history',{'entity_uuid':entity})['result']['data']['report_count'],0)
    def test_authorized_raw_agent_message_saved_unchanged(self):
        entity=self.create();text='请记录此原话：二楼设备柜仍待检查。'
        tid=self.app.enqueue(self.cid,text,True,str(uuid.uuid4()))['turn_id'];job=self.app.claim_job()
        place=self.app.tool(tid,'find_places',{'query':'二楼设备柜'})['structuredContent']['data']['items'][0]['place_ref']
        record=self.app.tool(tid,'record_user_report',{'place_ref':place,'message_ref':job['message_ref']})['structuredContent']
        self.app.complete_job(job['job_id'],'已保存');body=self.app.report_detail(self.sid,record['execution']['result']['report_id'])
        self.assertEqual(body['text'],text)
    def test_restart_and_retry_preserves_committed_action(self):
        tid=self.app.enqueue(self.cid,'登记断点测试点',False,str(uuid.uuid4()))['turn_id'];job=self.app.claim_job()
        first=self.app.tool(tid,'start_task',{'template_id':'register_place','target_query':'断点测试点'})['structuredContent']
        self.app.close();self.app=Workbench(self.root,True)
        self.assertEqual(self.app._turn(tid)['state'],'INTERRUPTED');self.app.retry_turn(tid);job2=self.app.claim_job()
        second=self.app.tool(tid,'start_task',{'template_id':'register_place','target_query':'断点测试点'})['structuredContent']
        self.assertEqual(first['execution']['task_id'],second['execution']['task_id'])
        with self.assertRaises(RuntimeErrorA1):self.app.ticket_turn(job['ticket'])
        self.app.complete_job(job2['job_id'],'已查回');self.assertEqual(len(self.app.state(self.cid)['places']),1)
    def test_stale_choice_is_not_silently_reauthorized(self):
        self.create('一楼配电柜');self.create('二楼配电柜');self.op('review',{'name':'配电柜'})
        old=next(t for t in self.app.state(self.cid)['tasks'] if t['state']=='WAITING_SELECTION')
        self.app.close();self.app=Workbench(self.root,True)
        with self.assertRaises(RuntimeErrorA1):self.op('task_action',{'form':old['form'],'action':'select','option_id':old['choices'][0]['option_id']})
        current=next(t for t in self.app.state(self.cid)['tasks'] if t['task_id']==old['task_id'])
        self.assertEqual(current['state'],'RECOVERING')
    def test_review_form_has_no_manual_json_and_survives_hold(self):
        info=self.app.create_space('测试对账',True);sid=info['space_id'];cid=info['conversation_id']
        view=self.app.state(cid);item=view['reviews']['items'][0]
        held=self.app.review_action(sid,'resolve',{'form':item['form'],'disposition':'hold','note':'继续等待核验'})
        self.assertEqual(held['status'],'HELD')
        next_item=self.app.state(cid)['reviews']['items'][0];self.assertNotEqual(item['form'],next_item['form'])
        accepted=self.app.review_action(sid,'resolve',{'form':next_item['form'],'disposition':'accept_completed','note':'核对原始模拟完成回执一致'})
        released=self.app.review_action(sid,'finish',{'request_id':accepted['request_id']})
        self.assertTrue(released['publication_released']);self.assertEqual(self.app.state(cid)['publication']['phase'],'ACTIVE')
    def test_late_stopped_attempt_cannot_overwrite_new_retry(self):
        tid=self.app.enqueue(self.cid,'查询系统',False,str(uuid.uuid4()))['turn_id'];old=self.app.claim_job()
        self.app.stop_turn(tid);self.app.retry_turn(tid)
        self.app.complete_job(old['job_id'],'迟到答复')
        self.assertEqual(self.app._turn(tid)['state'],'QUEUED');self.assertIsNone(self.app._turn(tid)['error'])
        new=self.app.claim_job();self.assertEqual(new['attempt'],1)
        self.assertEqual(self.app.ticket_turn(new['ticket']),tid)
        with self.assertRaises(RuntimeErrorA1):self.app.ticket_turn(old['ticket'])
        self.app.complete_job(new['job_id'],'本轮答复');self.assertEqual(self.app._turn(tid)['response'],'本轮答复')

if __name__=='__main__':unittest.main()
