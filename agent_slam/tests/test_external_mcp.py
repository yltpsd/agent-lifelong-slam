import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

from agent_slam.fixture import prepare, REPORT
from gazebo_trial.acceptance import Client


class ExternalMCP(unittest.TestCase):
    def test_invalid_connection_address_is_rejected_before_runner_credential_use(self):
        from agent_slam.mcp import main
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'connection.json'
            path.write_text(json.dumps({'url':'http://127.0.0.1:3991@example.invalid','runner_token':'test-only-placeholder'}))
            args=['agent-slam-mcp','--connection',str(path),'--claim-next']
            with patch.object(sys,'argv',args), patch('agent_slam.mcp.post') as client:
                with self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code,2)
                client.assert_not_called()

    def test_standard_stdio_client_reads_trusted_turn_and_original_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root=prepare(Path(temp)/'case')
            with (root/'server.log').open('wb') as log:
                server=subprocess.Popen([sys.executable,'-m','agent_slam','--root',str(root/'workbench'),
                    '--backend','recorded','--test-mode'],stdout=log,stderr=log)
                transport=None
                client=None
                try:
                    path=root/'workbench/run/connection.json'
                    deadline=time.monotonic()+20
                    while not path.exists() and time.monotonic()<deadline:
                        self.assertIsNone(server.poll())
                        time.sleep(.05)
                    self.assertTrue(path.exists())
                    client=Client(root)
                    turn=client.request('/api/chat',{'conversation':client.cid,'text':'上次说漏水的地方',
                         'recordable':False,'nonce':str(uuid.uuid4())})['turn_id']
                    transport=subprocess.Popen([sys.executable,'-m','agent_slam.mcp','--connection',str(path),'--turn-id',turn],
                                               stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                    def rpc(number,method,params):
                        transport.stdin.write(json.dumps({'jsonrpc':'2.0','id':number,'method':method,'params':params})+'\n')
                        transport.stdin.flush()
                        response=json.loads(transport.stdout.readline())
                        self.assertNotIn('error',response)
                        return response['result']
                    init=rpc(1,'initialize',{'protocolVersion':'2025-06-18'})
                    self.assertIn('上次说漏水的地方',init['instructions'])
                    self.assertIn('operator_confirmation_required',init['instructions'])
                    self.assertEqual(len(rpc(2,'tools/list',{})['tools']),7)
                    found=rpc(3,'tools/call',{'name':'find_places','arguments':{'query':'漏水','search_by':'report'}})['structuredContent']['data']
                    hit,=found['items']
                    original=rpc(4,'tools/call',{'name':'read_place','arguments':{
                        'place_ref':hit['place_ref'],'view':'report','report_id':hit['report_id']}})['structuredContent']['data']
                    self.assertEqual(original['text'],REPORT)
                    transport.stdin.close()
                    self.assertEqual(transport.wait(timeout=15),0)
                    final=next(row for row in client.state()['messages'] if row['id']==turn)
                    self.assertEqual(final['state'],'DONE')
                    self.assertFalse(list(root.rglob('ticket.json')))
                finally:
                    if transport:
                        if transport.poll() is None:
                            transport.terminate()
                            transport.wait(timeout=10)
                        for stream in (transport.stdin,transport.stdout,transport.stderr):
                            stream.close()
                    if server.poll() is None:
                        if client:
                            client.request('/runner/shutdown',{},runner=True)
                        else:
                            server.terminate()
                    server.wait(timeout=15)
