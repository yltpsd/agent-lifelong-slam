"""Manually started loopback UI/host, not a deployed or auto-start service."""
import argparse,hmac,json,os,secrets,time
from http.server import HTTPServer,BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse,parse_qs
from workbench.core import Workbench
from agent_runtime.common import RuntimeErrorA1,require,encode

WEB=Path(__file__).resolve().parent/'web'

def strict_json(data):
    def pairs(items):
        out={}
        for k,v in items:
            if k in out:raise ValueError('duplicate key')
            out[k]=v
        return out
    return json.loads(data,object_pairs_hook=pairs,parse_constant=lambda x:(_ for _ in ()).throw(ValueError(x)))

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def send(self,code,value,content_type='application/json; charset=utf-8',cookie=None):
        body=value if isinstance(value,bytes) else json.dumps(value,ensure_ascii=False).encode()
        self.send_response(code);self.send_header('Content-Type',content_type);self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
        if cookie:self.send_header('Set-Cookie',cookie)
        self.end_headers();self.wfile.write(body)
    def host_ok(self):
        require(self.headers.get('Host')==self.server.authority,'NOT_AUTHORIZED')
        require(self.headers.get('Sec-Fetch-Site')!='cross-site','NOT_AUTHORIZED')
    def ui_session(self,write=False):
        cookies=dict(x.strip().split('=',1) for x in self.headers.get('Cookie','').split(';') if '=' in x)
        value=self.server.sessions.get(cookies.get(self.server.cookie_name,''));require(value is not None,'NOT_AUTHORIZED')
        if write:
            require(self.headers.get('Origin')==self.server.origin and hmac.compare_digest(self.headers.get('X-WB-CSRF',''),value),'NOT_AUTHORIZED')
        return value
    def bearer(self):
        header=self.headers.get('Authorization','');require(header.startswith('Bearer '),'NOT_AUTHORIZED');return header[7:]
    def do_GET(self):
        try:
            self.host_ok();path=urlparse(self.path);app=self.server.app
            if path.path=='/':
                cookies=dict(x.strip().split('=',1) for x in self.headers.get('Cookie','').split(';') if '=' in x)
                session=cookies.get(self.server.cookie_name)
                if session not in self.server.sessions:
                    require(len(self.server.sessions)<100,'RESOURCE_EXHAUSTED')
                    session=secrets.token_urlsafe(32);self.server.sessions[session]=secrets.token_urlsafe(32)
                self.send(200,(WEB/'index.html').read_bytes(),'text/html; charset=utf-8',f'{self.server.cookie_name}={session}; HttpOnly; SameSite=Strict; Path=/');return
            if path.path in ('/app.js','/style.css'):
                self.send(200,(WEB/path.path[1:]).read_bytes(),'text/javascript; charset=utf-8' if path.path.endswith('.js') else 'text/css; charset=utf-8');return
            csrf=self.ui_session()
            if path.path=='/api/session':self.send(200,{'csrf':csrf,'test_mode':app.test_mode,'subject':app.subject,'requires_navigation_consent':app.requires_navigation_consent});return
            if path.path=='/api/state':
                cid=parse_qs(path.query).get('conversation',[None])[0];self.send(200,app.state(cid));return
            self.send(404,{'error':'NOT_FOUND'})
        except RuntimeErrorA1 as e:self.send(403,{'error':{'code':e.code,'message':str(e)}})
    def do_POST(self):
        try:
            self.host_ok();length=int(self.headers.get('Content-Length','0'));require(0<length<=65536,'INVALID_ARGUMENT')
            body=strict_json(self.rfile.read(length).decode('utf-8'));require(isinstance(body,dict),'INVALID_ARGUMENT')
            path=urlparse(self.path).path;app=self.server.app
            if path.startswith('/mcp/'):
                tid=app.ticket_turn(self.bearer())
                if path=='/mcp/call':result=app.tool(tid,body['name'],body.get('arguments',{}),body['call_id'])
                elif path=='/mcp/context':
                    turn=app._turn(tid);adapter=app.adapter(tid)
                    result={'message_ref':adapter.message_ref,'recordable':bool(turn['recordable']),'origin':app.origin,
                            'event_id':turn['id'],'authorization_scope':'CURRENT_USER_TURN',
                            'execution_mode':getattr(app,'execution_mode','GAZEBO_SIM' if app.supports_simulation else 'OFFLINE')}
                    if app.requires_navigation_consent:
                        result['navigation_authorized']=app.navigation_authorized(turn)
                else:raise RuntimeErrorA1('NOT_AUTHORIZED')
            elif path.startswith('/runner/'):
                require(hmac.compare_digest(self.bearer(),app.runner_token),'NOT_AUTHORIZED')
                app.runner_seen=time.time()
                if path=='/runner/capabilities':result={'protocol':'agent-slam-host-v1','durable_claims':True,'idempotent_completion':True}
                elif path=='/runner/claim':result=app.claim_job(body.get('turn_id'),body.get('claim_id'))
                elif path=='/runner/complete':result=app.complete_job(body['job_id'],body['answer'],body.get('error'))
                elif path=='/runner/status':
                    row=app.db.execute('SELECT state FROM jobs WHERE id=?',(body['job_id'],)).fetchone();require(row,'NOT_FOUND');result={'state':row[0]}
                elif path=='/runner/shutdown':self.server.stop_requested=True;result={'ok':True}
                else:raise RuntimeErrorA1('NOT_AUTHORIZED')
            else:
                self.ui_session(True)
                if path=='/api/action':result=app.perform(body['conversation'],body['action'],body['fields'],body['nonce'])
                elif path=='/api/chat':result=app.enqueue(body['conversation'],body['text'],body['recordable'],body['nonce'],body.get('allow_navigation',False))
                elif path=='/api/retry':result=app.retry_turn(body['turn_id'])
                elif path=='/api/stop':result=app.stop_turn(body['turn_id'])
                elif path=='/api/review':result=app.review_action(body['space'],body['action'],body['fields'])
                elif path=='/api/report':result=app.report_detail(body['space'],body['report_id'])
                elif path=='/api/conversation':
                    sid=body['space'];app._space(sid)
                    from workbench.core import uid,now
                    cid=uid()
                    n=app.db.execute('SELECT COUNT(*) FROM conversations WHERE space=?',(sid,)).fetchone()[0]+1
                    with app.db:app.db.execute('INSERT INTO conversations VALUES(?,?,?,?)',(cid,sid,'会话 '+str(n),now()))
                    result={'conversation_id':cid}
                else:raise RuntimeErrorA1('NOT_AUTHORIZED')
            self.send(200,{'ok':True,'data':result})
        except RuntimeErrorA1 as e:self.send(403 if e.code=='NOT_AUTHORIZED' else 409,{'ok':False,'error':{'code':e.code,'message':str(e)}})
        except (KeyError,ValueError,TypeError) as e:self.send(400,{'ok':False,'error':{'code':'INVALID_ARGUMENT','message':'输入字段不完整或格式无效。'}})
        except Exception as e:
            import traceback;traceback.print_exc()
            self.send(500,{'ok':False,'error':{'code':'INTERNAL_ERROR','message':'操作未完成，请查看任务状态与本机日志。'}})

def main():
    p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--port',type=int,default=0);p.add_argument('--test-mode',action='store_true');p.add_argument('--seed-review',action='store_true');a=p.parse_args()
    app=Workbench(a.root,a.test_mode)
    if a.seed_review and not app.db.execute('SELECT 1 FROM spaces WHERE synthetic=1').fetchone():app.create_space('验收 · 待对账回执',True)
    serve(app,a.port)


def serve(app,port):
    server=HTTPServer(('127.0.0.1',port),Handler);server.app=app;server.sessions={}
    server.authority=f'127.0.0.1:{server.server_port}';server.origin='http://'+server.authority
    server.cookie_name='wb_session_'+str(server.server_port)
    run=app.root/'run';run.mkdir(exist_ok=True)
    config={'url':server.origin,'runner_token':app.runner_token,'boot':app.boot,'root':str(app.root),'pid':os.getpid()}
    path=run/'connection.json';path.write_text(json.dumps(config),encoding='utf-8');path.chmod(0o600)
    print(json.dumps({'url':server.origin,'test_mode':app.test_mode}),flush=True)
    server.timeout=.2;server.stop_requested=False
    try:
        while not server.stop_requested:server.handle_request()
    except KeyboardInterrupt:pass
    finally:server.server_close();app.close()

if __name__=='__main__':main()
