import argparse
import json
import os
from http.server import HTTPServer
from urllib.parse import urlparse
from workbench.server import Handler,strict_json
from agent_runtime.common import RuntimeErrorA1
from .workbench import RTABWorkbench


class RTABHandler(Handler):
    def do_POST(self):
        if urlparse(self.path).path!='/api/map':return super().do_POST()
        try:
            self.host_ok();self.ui_session(True)
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=65536:raise ValueError()
            body=strict_json(self.rfile.read(length).decode())
            result=self.server.app.publish_map(body['space'],body['map'],body['request_id'],body['expected_revision'])
            self.send(200,{'ok':True,'data':result})
        except RuntimeErrorA1 as error:self.send(403 if error.code=='NOT_AUTHORIZED' else 409,{'ok':False,'error':{'code':error.code,'message':str(error)}})
        except (ValueError,KeyError,TypeError):self.send(400,{'ok':False,'error':{'code':'INVALID_ARGUMENT','message':'地图发布字段无效'}})


def serve(app, port, tick=None):
    server=HTTPServer(('127.0.0.1',port),RTABHandler)
    server.app=app;server.sessions={};server.authority=f'127.0.0.1:{server.server_port}';server.origin='http://'+server.authority
    server.cookie_name='wb_session_'+str(server.server_port);server.timeout=.2;server.stop_requested=False
    run=app.root/'run';run.mkdir(exist_ok=True);path=run/'connection.json'
    path.write_text(json.dumps({'url':server.origin,'runner_token':app.runner_token,'boot':app.boot,'root':str(app.root),'pid':os.getpid()}));path.chmod(0o600)
    print(json.dumps({'url':server.origin,'mode':'RTAB_NATIVE_SNAPSHOTS'}),flush=True)
    try:
        while not server.stop_requested:
            server.handle_request()
            if tick is not None and not server.stop_requested:
                tick()
    except KeyboardInterrupt:pass
    finally:server.server_close();app.close()


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--port',type=int,default=19792);args=p.parse_args()
    serve(RTABWorkbench(args.root,True), args.port)


if __name__=='__main__':main()
