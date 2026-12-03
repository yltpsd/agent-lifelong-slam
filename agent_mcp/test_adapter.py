import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
import jsonschema
from agent_mcp.server import Server


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.host = {'intent_id':str(uuid.uuid4()),'subject':'test-operator',
                     'report':{'text':'验收原文：柜门未关，尚未现场复核。','origin':'SYNTHETIC_ACCEPTANCE_USER_INPUT'}}
        self.s = Server(self.root/'state', self.host, log=io.StringIO())
        self.s.initialize({'protocolVersion':'2025-06-18'})

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def call(self,name,**args):
        return self.s.tools_call({'name':name,'arguments':args})['structuredContent']

    def place(self):
        result=self.call('start_task',template_id='register_place',target_query='测试柜')
        self.assertEqual(result['execution']['state'],'SUCCEEDED')
        ref=self.call('find_places',query='测试柜')['data']['items'][0]['place_ref']
        return result,ref

    def test_exact_seven_and_schema_equivalence(self):
        specs=self.s.tools_list({})['tools']
        self.assertEqual(len(specs),7)
        for spec in specs:
            jsonschema.Draft7Validator.check_schema(spec['inputSchema'])
            self.assertEqual(spec['inputSchema']['type'],'object')
            for args in [{},{'task_id':'task_x','action':'cancel'}, {'task_id':'task_x','action':'select','option_id':'o_x'},
                         {'query':'柜'}, {'template_id':'register_place','target_query':'柜'}, {'actor':'admin'}]:
                self.assertEqual(jsonschema.Draft7Validator(spec['inputSchema']).is_valid(args),
                    self.s.runtime.validator.is_valid({'name':spec['name'],'arguments':args}))

    def test_original_report_and_review(self):
        registered,ref=self.place()
        written=self.call('record_user_report',place_ref=ref,message_ref=self.s.message_ref)
        self.assertEqual(written['execution']['state'],'SUCCEEDED')
        history=self.call('read_place',place_ref=ref,view='history')['data']
        self.assertEqual(history['reports'][0]['text'],self.host['report']['text'])
        self.assertEqual(history['reports'][0]['evidence_class'],'USER_REPORT')
        review=self.call('start_task',template_id='review_place_history',target_query='测试柜',compare_with='last_observation')
        self.assertEqual(review['execution']['state'],'SUCCEEDED')
        self.assertFalse(review['execution']['result']['asserts_current_fact'])

    def test_find_place_by_report_and_read_full_text_from_new_intent(self):
        text = '  楼面观察\n' + '只是历史记录。' * 45 + '\n末尾发现漏水。  '
        self.s.close()
        self.host = {**self.host, 'intent_id':str(uuid.uuid4()), 'report':{**self.host['report'], 'text':text}}
        self.s = Server(self.root/'state', self.host, log=io.StringIO())
        self.s.initialize({})
        registered, ref = self.place()
        written = self.call('record_user_report', place_ref=ref, message_ref=self.s.message_ref)
        report_id = written['execution']['result']['report_id']
        self.s.close()
        self.s = Server(self.root/'state', {'intent_id':str(uuid.uuid4()), 'subject':'test-operator', 'write':False}, log=io.StringIO())
        self.s.initialize({})
        self.assertEqual([], self.call('find_places', query='漏水')['data']['items'])
        hit, = self.call('find_places', query='漏水', search_by='report')['data']['items']
        self.assertEqual((hit['name'], hit['report_id']), ('测试柜', report_id))
        ref = hit['place_ref']
        self.assertTrue(self.call('read_place', place_ref=ref, view='history')['data']['reports'][0]['truncated'])
        detail = self.call('read_place', place_ref=ref, view='report', report_id=report_id)['data']
        self.assertEqual((detail['text'], detail['evidence_class']), (text, 'USER_REPORT'))
        tasks = self.call('read_place', place_ref=ref, view='tasks')['data']['tasks']
        task_id = registered['execution']['task_id']
        self.assertIn(task_id, [task['task_id'] for task in tasks])
        self.assertEqual(self.call('get_task', task_id=task_id)['data']['state'], 'SUCCEEDED')

    def test_full_report_lookup_requires_matching_place(self):
        _, ref = self.place()
        written = self.call('record_user_report', place_ref=ref, message_ref=self.s.message_ref)
        report_id = written['execution']['result']['report_id']
        runtime = self.s.runtime
        context = runtime.begin_turn('test-operator')
        accepted = runtime.invoke({'name':'start_task','arguments':{'template_id':'register_place','target_query':'另一个地点'}},
                                  context, request_id=str(uuid.uuid4()))
        runtime.run_until_wait(accepted['data']['task_id'])
        other = self.call('find_places', query='另一个地点')['data']['items'][0]['place_ref']
        self.assertEqual(self.call('read_place', place_ref=other, view='report', report_id=report_id)['error']['code'], 'NOT_FOUND')

    def test_duplicate_write_and_changed_payload(self):
        a=self.call('start_task',template_id='register_place',target_query='柜')
        b=self.call('start_task',template_id='register_place',target_query='柜')
        self.assertEqual(a['execution']['task_id'],b['execution']['task_id'])
        c=self.call('start_task',template_id='register_place',target_query='其他柜')
        self.assertEqual(c['error']['code'],'IDEMPOTENCY_KEY_REUSED')
        self.assertEqual(len(self.s.runtime.memory.entities),1)

    def test_unissued_refs_and_forged_actor(self):
        for name,args in [('get_task',{'task_id':'task_fabricated'}),('read_place',{'place_ref':'place_fabricated'})]:
            self.assertEqual(self.call(name,**args)['error']['code'],'UNISSUED_REFERENCE')
        self.assertEqual(self.call('get_system_context',actor='admin')['error']['code'],'INVALID_ARGUMENT')
        self.assertEqual(self.s.runtime.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)

    def test_no_forged_report(self):
        _,ref=self.place()
        bad=self.call('record_user_report',place_ref=ref,message_ref='message_fake')
        self.assertEqual(bad['error']['code'],'EVIDENCE_REQUIRED')
        self.assertEqual(self.s.runtime.db.execute('SELECT COUNT(*) FROM provenance').fetchone()[0],0)

    def test_inspect_unavailable_and_cancel_finished_task(self):
        self.place()
        t=self.call('start_task',template_id='inspect_place',target_query='测试柜')['execution']
        self.assertEqual(t['error'],'CAPABILITY_UNAVAILABLE')
        self.assertEqual(self.call('get_task',task_id=t['task_id'])['data']['state'],'FAILED')
        x=self.call('respond_to_task',task_id=t['task_id'],action='cancel')
        self.assertEqual(x['execution']['state'],'FAILED')

    def test_restart_reuses_idempotency_and_preserves_report(self):
        _,ref=self.place()
        t=self.call('record_user_report',place_ref=ref,message_ref=self.s.message_ref)['execution']
        self.s.close()
        self.s=Server(self.root/'state',self.host,log=io.StringIO())
        self.s.initialize({})
        ref=self.call('find_places',query='测试柜')['data']['items'][0]['place_ref']
        retried=self.call('record_user_report',place_ref=ref,message_ref=self.s.message_ref)['execution']
        self.assertEqual(t['task_id'],retried['task_id'])
        self.assertEqual(self.call('read_place',place_ref=ref,view='history')['data']['report_count'],1)

    def test_rpc_guards(self):
        self.assertEqual(self.s.handle_line('{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"tools/call"}')['error']['code'],-32700)
        self.assertEqual(self.s.handle_line('[]')['error']['code'],-32600)
        self.assertIsNone(self.s.handle_line('{"jsonrpc":"2.0","method":"notifications/initialized"}'))
        unknown=self.s.handle({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'delete_map','arguments':{}}})
        self.assertEqual(unknown['error']['code'],-32602)

    def test_selection_requires_host_receipt(self):
        # Explicit trusted setup of ambiguity; this is not model acceptance.
        for name in ['一楼配电柜','二楼配电柜']:
            r=self.s.runtime
            accepted=r.invoke({'name':'start_task','arguments':{'template_id':'register_place','target_query':name}},
                              r.begin_turn('test-operator'),request_id=str(uuid.uuid4()))
            r.run_until_wait(accepted['data']['task_id'])
        waiting=self.call('start_task',template_id='review_place_history',target_query='配电柜')['execution']
        self.assertEqual(waiting['state'],'WAITING_SELECTION')
        choice=waiting['choices'][0]['option_id']
        rejected=self.call('respond_to_task',task_id=waiting['task_id'],action='select',option_id=choice)
        self.assertEqual(rejected['error']['code'],'NOT_AUTHORIZED')
        self.s.close()
        # Reopening marks nonterminal tasks RECOVERING: reconcile via the
        # trusted worker before installing an explicit user choice receipt.
        from agent_runtime import Runtime
        r=Runtime(self.root/'state')
        restored=r.run_until_wait(waiting['task_id']);r.close()
        # A fresh server marks WAITING_SELECTION recovering again; therefore
        # selection on a restarted pending task must first be resumed/read in
        # an active session, not silently assigned a fresh receipt.
        self.host={**self.host,'intent_id':str(uuid.uuid4())}
        self.s=Server(self.root/'state',self.host,log=io.StringIO());self.s.initialize({})
        self.s.known_tasks.add(waiting['task_id'])
        current=self.call('get_task',task_id=waiting['task_id'])['data']
        recovered=self.call('respond_to_task',task_id=waiting['task_id'],action='resume')['execution']
        self.assertEqual(recovered['state'],'WAITING_SELECTION')
        choice=recovered['choices'][0]['option_id']
        self.s.selection=self.s.runtime.selection_receipt(self.s.context,waiting['task_id'],choice,int(recovered['revision']))
        accepted=self.call('respond_to_task',task_id=waiting['task_id'],action='select',option_id=choice)
        self.assertEqual(accepted['execution']['state'],'SUCCEEDED')

    def test_budget_and_readonly_host(self):
        for _ in range(8):
            self.assertEqual(self.call('get_system_context')['status'],'COMPLETED')
        self.assertEqual(self.call('get_system_context')['error']['code'],'RESOURCE_EXHAUSTED')
        self.s.close()
        self.host={**self.host,'intent_id':str(uuid.uuid4()),'write':False}
        self.s=Server(self.root/'state',self.host,log=io.StringIO());self.s.initialize({})
        self.assertEqual(self.call('start_task',template_id='register_place',target_query='不应创建')['error']['code'],'NOT_AUTHORIZED')

    def test_real_stdio_transport(self):
        manifest=self.root/'host.json';manifest.write_text(json.dumps(self.host),encoding='utf-8')
        messages=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18'}},
                  {'jsonrpc':'2.0','method':'notifications/initialized'},
                  {'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}},
                  {'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'get_system_context','arguments':{}}}]
        p=subprocess.run([sys.executable,'-m','agent_mcp.server','--root',str(self.root/'stdio'),'--host-manifest',str(manifest)],
                         input='\n'.join(json.dumps(m) for m in messages)+'\n',capture_output=True,text=True,timeout=20)
        self.assertEqual(p.returncode,0,p.stderr)
        rows=[json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual(len(rows),3)
        self.assertEqual(len(rows[1]['result']['tools']),7)
        self.assertEqual(rows[2]['result']['structuredContent']['data']['mode'],'OFFLINE')


if __name__=='__main__':unittest.main()
