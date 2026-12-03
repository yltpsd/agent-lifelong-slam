import contextlib,http.cookiejar,json,os,subprocess,sys,tempfile,time,unittest,urllib.request,urllib.error,uuid
from pathlib import Path

class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)/'data';self.process=None;self.start()
    def start(self):
        config=self.root/'run/connection.json';old=json.loads(config.read_text())['boot'] if config.exists() else None
        self.log=(Path(self.tmp.name)/'server.log').open('ab')
        self.process=subprocess.Popen([sys.executable,'-m','workbench.server','--root',str(self.root),'--test-mode'],stdout=self.log,stderr=self.log)
        for _ in range(400):
            if self.process.poll() is not None:raise AssertionError('server exited')
            if config.exists():
                self.cfg=json.loads(config.read_text())
                if self.cfg['boot']!=old:break
            time.sleep(.05)
        else:raise AssertionError('server startup timeout')
        self.base=self.cfg['url'];self.plain=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.ui=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        with self.ui.open(self.base+'/') as r:r.read()
        self.csrf=self.request('/api/session',None)[1]['csrf'];self.state=self.request('/api/state',None)[1]
        self.cid=self.state['conversation']['id'];self.sid=self.state['conversation']['space']
    def request(self,path,body,role='ui',token=None,origin=None):
        headers={};opener=self.ui if role=='ui' else self.plain
        if body is not None:headers['Content-Type']='application/json'
        if role=='ui' and body is not None:headers.update({'Origin':origin or self.base,'X-WB-CSRF':self.csrf})
        if role!='ui':headers['Authorization']='Bearer '+(token or self.cfg['runner_token'])
        request=urllib.request.Request(self.base+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
        try:
            with opener.open(request,timeout=20) as r:return r.status,json.load(r)
        except urllib.error.HTTPError as e:return e.code,json.load(e)
    def stop(self):
        if self.process and self.process.poll() is None:
            self.request('/runner/shutdown',{},'runner');self.process.wait(15)
        self.log.close()
    def tearDown(self):
        try:self.stop()
        finally:
            if self.process and self.process.poll() is None:self.process.terminate();self.process.wait(10)
            self.tmp.cleanup()
    def chat(self,text='查询状态',recordable=False):
        code,res=self.request('/api/chat',{'conversation':self.cid,'text':text,'recordable':recordable,'nonce':str(uuid.uuid4())});self.assertEqual(code,200)
        return self.request('/runner/claim',{},'runner')[1]['data']
    def test_cross_origin_and_model_cannot_create_user_or_admin_authority(self):
        code,_=self.request('/api/chat',{'conversation':self.cid,'text':'bad','recordable':True,'nonce':str(uuid.uuid4())},origin='https://untrusted.invalid')
        self.assertEqual(code,403)
        job=self.chat();token=job['ticket']
        for path,body in [('/api/chat',{'conversation':self.cid,'text':'forged','recordable':True}),('/api/review',{'space':self.sid,'action':'finish','fields':{}}),('/runner/claim',{})]:
            code,_=self.request(path,body,'model',token);self.assertEqual(code,403,path)
        code,res=self.request('/mcp/call',{'name':'publish_map','arguments':{},'call_id':str(uuid.uuid4())},'model',token)
        self.assertEqual(code,409);self.assertEqual(res['error']['code'],'UNSUPPORTED_TOOL')
        self.request('/runner/complete',{'job_id':job['job_id'],'answer':'done'},'runner')
        code,_=self.request('/mcp/context',{},'model',token);self.assertEqual(code,409)
    def test_real_stdio_proxy_and_per_call_retry(self):
        job=self.chat();ticket=self.root/'ticket.json';ticket.write_text(json.dumps({'url':self.base,'ticket':job['ticket']}))
        messages=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18'}},
                  {'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}},
                  {'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'get_system_context','arguments':{}}}]
        run=subprocess.run([sys.executable,'-m','workbench.mcp','--ticket-file',str(ticket)],input='\n'.join(json.dumps(x) for x in messages)+'\n',capture_output=True,text=True,timeout=30)
        self.assertEqual(run.returncode,0,run.stderr);rows=[json.loads(x) for x in run.stdout.splitlines()]
        self.assertEqual(len(rows[1]['result']['tools']),7);self.assertEqual(rows[2]['result']['structuredContent']['data']['mode'],'OFFLINE')
        call={'name':'get_system_context','arguments':{},'call_id':str(uuid.uuid4())}
        first=self.request('/mcp/call',call,'model',job['ticket']);second=self.request('/mcp/call',call,'model',job['ticket']);self.assertEqual(first,second)
        state=self.request('/api/state',None)[1];self.assertEqual(state['messages'][-1]['calls'],2)
        self.request('/runner/complete',{'job_id':job['job_id'],'answer':'done'},'runner')
    def test_page_requests_are_idempotent_and_survive_server_restart(self):
        body={'conversation':self.cid,'action':'register','fields':{'name':'HTTP原文点'},'nonce':str(uuid.uuid4())}
        first=self.request('/api/action',body);self.assertEqual(first,self.request('/api/action',body))
        entity=first[1]['data']['result']['execution']['entity_uuid'];text='  HTTP真实输入通道\n原文不裁剪 <b>文字</b>  '
        report={'conversation':self.cid,'action':'report','fields':{'entity_uuid':entity,'text':text},'nonce':str(uuid.uuid4())}
        saved=self.request('/api/action',report);self.assertEqual(saved,self.request('/api/action',report))
        rid=saved[1]['data']['result']['execution']['result']['report_id']
        self.stop();self.start()
        state=self.request('/api/state',None)[1];self.assertEqual(len(state['tasks']),2);self.assertEqual(len(state['places']),1)
        detail=self.request('/api/report',{'space':self.sid,'report_id':rid})[1]['data'];self.assertEqual(detail['text'],text)
    def test_reloads_reuse_session_and_foreign_host_is_rejected(self):
        original=self.csrf
        for _ in range(105):
            with self.ui.open(self.base+'/') as response:response.read()
        self.assertEqual(self.request('/api/session',None)[1]['csrf'],original)
        request=urllib.request.Request(self.base+'/api/state',headers={'Host':'untrusted.invalid'})
        with self.assertRaises(urllib.error.HTTPError) as caught:self.ui.open(request)
        self.assertEqual(caught.exception.code,403)

if __name__=='__main__':unittest.main()
