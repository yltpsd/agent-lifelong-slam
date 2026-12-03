import json
from pathlib import Path
import subprocess
import sys
import unittest

from agent_slam.host_mcp import HostServer
from egs.mcp import RpcError
from workbench import test_http as http_fixture


class HostTurnProxy(unittest.TestCase):
    def setUp(self):
        self.fixture=http_fixture.HTTPTests('test_real_stdio_proxy_and_per_call_retry')
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.ticket=Path(self.fixture.tmp.name)/'host_ticket.json'
        self.write(None)

    def write(self,job):
        self.ticket.write_text(json.dumps({'url':self.fixture.base,'ticket':None if job is None else job['ticket']}),encoding='utf-8')

    def finish(self,job):
        self.fixture.request('/runner/complete',{'job_id':job['job_id'],'answer':'测试宿主已结算该模型回合'},'runner')

    def test_probe_has_no_claim_or_completion_even_with_a_bound_ticket(self):
        job=self.fixture.chat('登记配电柜')
        self.write(job)
        messages=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18'}},
                  {'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}}]
        for _ in range(2):
            run=subprocess.run([sys.executable,'-m','agent_slam.host_mcp','--ticket-file',str(self.ticket)],
                input='\n'.join(json.dumps(item) for item in messages)+'\n',text=True,capture_output=True,timeout=30)
            self.assertEqual(run.returncode,0,run.stderr)
            rows=[json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(len(rows[1]['result']['tools']),7)
            self.assertNotIn(job['ticket'],run.stdout)
        status=self.fixture.request('/runner/status',{'job_id':job['job_id']},'runner')[1]['data']
        self.assertEqual(status['state'],'RUNNING')
        self.assertEqual(self.fixture.request('/api/state',None)[1]['messages'][-1]['calls'],0)
        self.finish(job)

    def test_one_connection_tracks_new_host_turn_and_revokes_old_grant(self):
        server=HostServer(self.ticket)
        initialized=server.initialize({})
        self.assertIn('NO_ACTIVE_HOST_TURN',initialized['instructions'])
        with self.assertRaises(RpcError):server.tools_call({'name':'get_system_context','arguments':{}})
        first=self.fixture.chat('登记配电柜')
        self.write(first)
        args={'name':'start_task','arguments':{'template_id':'register_place','target_query':'配电柜'}}
        one=server.tools_call(args)['structuredContent']
        self.assertEqual(one['execution']['state'],'SUCCEEDED')
        self.assertEqual(one['execution']['task_id'],server.tools_call(args)['structuredContent']['execution']['task_id'])
        self.finish(first)
        with self.assertRaises(RpcError):server.tools_call({'name':'get_system_context','arguments':{}})
        second=self.fixture.chat('  本轮真实原文\n不改写。  ',True)
        self.write(second)
        context=server.tools_call({'name':'get_system_context','arguments':{}})
        data=context['structuredContent']
        self.assertTrue(data['host_context']['recordable'])
        self.assertEqual(data['host_context']['message_ref'],second['message_ref'])
        self.assertNotIn(first['ticket'],json.dumps(context))
        self.assertNotIn(second['ticket'],json.dumps(context))
        rendered=json.loads(context['content'][0]['text'])
        self.assertEqual(rendered['host_context'],data['host_context'])
        self.finish(second);self.write(None)
        with self.assertRaises(RpcError):server.tools_call({'name':'get_system_context','arguments':{}})

    def test_rotated_url_is_validated_before_any_capability_is_sent(self):
        server=HostServer(self.ticket);server.initialize({})
        self.ticket.write_text(json.dumps({'url':'http://127.0.0.1.attacker.invalid:8080','ticket':'must-not-send'}))
        with self.assertRaises(RpcError):server.tools_call({'name':'get_system_context','arguments':{}})
