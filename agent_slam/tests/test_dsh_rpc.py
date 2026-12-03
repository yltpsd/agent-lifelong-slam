from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest

from agent_slam.dsh_rpc import HarnessControl, ControlError, local_url


class HarnessMCPControl(unittest.TestCase):
    def setUp(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                message=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if message['method']=='notifications/initialized':
                    self.send_response(204);self.end_headers();return
                if message['method']=='initialize':
                    body=json.dumps({'jsonrpc':'2.0','id':message['id'],'result':{'protocolVersion':'2024-11-05'}}).encode()
                    content='application/json'
                else:
                    name=message['params']['name']
                    value={'isError':False,'structuredContent':{'answer':'原生模型控制结果'}}
                    if name=='failure':value={'isError':True,'content':[{'type':'text','text':'controlled refusal'}]}
                    packet={'jsonrpc':'2.0','id':message['id'],'result':value}
                    body=(': keepalive\n\ndata: '+json.dumps({'jsonrpc':'2.0','method':'progress'})+'\n\n'
                          +'data: '+json.dumps(packet,ensure_ascii=False)+'\n\n').encode('utf-8')
                    content='text/event-stream'
                self.send_response(200);self.send_header('Content-Type',content)
                self.send_header('Content-Length',str(len(body)));self.send_header('Mcp-Session-Id','test-control-session')
                self.end_headers();self.wfile.write(body)
        self.server=HTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever);self.thread.start()
        self.client=HarnessControl('http://127.0.0.1:'+str(self.server.server_port)+'/mcp')

    def tearDown(self):
        self.server.shutdown();self.thread.join();self.server.server_close()

    def test_json_initialize_and_sse_tool_result_use_the_same_protocol_session(self):
        self.assertEqual(self.client.call('session-read',{}),{'answer':'原生模型控制结果'})
        self.assertEqual(self.client.headers['Mcp-Session-Id'],'test-control-session')

    def test_tool_failure_is_not_a_success_and_control_urls_cannot_leave_loopback(self):
        with self.assertRaises(ControlError):self.client.call('failure',{})
        for value in ('https://127.0.0.1:8391/mcp','http://127.0.0.1.attacker.invalid:8391/mcp'):
            with self.assertRaises(ValueError):local_url(value)
