"""WSGI HTTP, CLI and MCP share the same v2 envelope.

MCP framing/dispatch and argparse tool schemas are inherited from Evergreen.
HTTP uses Python's wsgiref server. Local test use only; no production daemon setup.
"""
import argparse
import io
import json
import secrets
import sys
import urllib.request
from wsgiref.simple_server import make_server, WSGIRequestHandler
from egs import mcp, mcptools
from .errors import MemoryErrorV2
from .service import OPERATIONS, wire
from .schemas import REQUIRED, arguments_schema


def parser():
    p=argparse.ArgumentParser(prog='memory-v2')
    commands=p.add_subparsers(dest='operation',required=True)
    for op in sorted(OPERATIONS):
        cmd=commands.add_parser(op,help='v2 '+op)
        cmd.add_argument('--arguments',default='{}',help='JSON business object; required fields: '+', '.join(REQUIRED[op]))
        cmd.add_argument('--request-id',help='Stable UUID for a write; retry with the same payload')
        cmd.add_argument('--json',action='store_true',help=argparse.SUPPRESS)
    return p


def cli_call(argv,invoke,space):
    args=parser().parse_args(argv)
    req={'schema_version':2,'memory_space_uuid':space,'operation':args.operation,
         'arguments':json.loads(args.arguments)}
    if args.request_id: req['request_id']=args.request_id
    return invoke(req)


class MCPServer(mcp.Server):
    def __init__(self,invoke,space):
        # Reuse upstream protocol handling; replace only command tree and execution target.
        super().__init__(log=io.StringIO())
        self.tools=mcptools.build_tools(parser())
        self.by_name={t.name:t for t in self.tools}
        self.invoke,self.space=invoke,space

    def initialize(self,params):
        result=super().initialize(params)
        result['serverInfo']={'name':'evergreen-memory-v2-offline','version':'0.1.0'}
        result['instructions']='Offline memory v2. No robot control. Writes require request_id. Human review requires a separate credential.'
        return result

    def tools_list(self,params):
        result=super().tools_list(params)
        for spec in result['tools']:
            op=self.by_name[spec['name']].path[0]
            spec['inputSchema']['properties']['arguments']={'oneOf':[arguments_schema(op),
                {'type':'string','description':'Compatibility form: JSON-encoded business arguments'}]}
        return result

    def tools_call(self,params):
        tool=self.by_name.get(params.get('name'))
        if tool is None: raise mcp.RpcError(mcp.INVALID_PARAMS,'unknown memory tool')
        args=params.get('arguments',{})
        if not isinstance(args,dict): raise mcp.RpcError(mcp.INVALID_PARAMS,'arguments must be an object')
        if isinstance(args.get('arguments'),dict): args={**args,'arguments':json.dumps(args['arguments'],ensure_ascii=False)}
        try:
            opts,pos=mcptools.build_argv(tool,args)
            argv=list(tool.path)+opts+(['--']+pos if pos else [])
            result=cli_call(argv,self.invoke,self.space)
        except (mcptools.ToolInputError,ValueError,SystemExit) as e:
            raise mcp.RpcError(mcp.INVALID_PARAMS,str(e)) from e
        return {'content':[{'type':'text','text':json.dumps(result,ensure_ascii=False)}],
                'structuredContent':result,'isError':not result['ok']}


class HTTPApplication:
    def __init__(self,service,credentials):
        self.service=service; self.credentials=credentials

    def __call__(self,env,start):
        try:
            value=env.get('HTTP_AUTHORIZATION','')
            token=value[7:] if value.startswith('Bearer ') else ''
            actor=next((v for k,v in self.credentials.items() if secrets.compare_digest(k,token)),None)
            if actor is None: raise MemoryErrorV2('FORBIDDEN')
            path=env.get('PATH_INFO',''); method=env['REQUEST_METHOD']
            if method=='GET' and path=='/memory/v2/status': data=self.service.status()
            elif method=='GET' and path.startswith('/memory/v2/operations/'):
                data=self.service.operation(path.rsplit('/',1)[1])
            elif method=='POST' and path in ('/memory/v2/call','/memory/v2/attachments'):
                size=int(env.get('CONTENT_LENGTH') or 0)
                cap=self.service.policy['attachment_max'] if path.endswith('attachments') else 128*1024
                if size<0 or size>cap: raise MemoryErrorV2('ATTACHMENT_TOO_LARGE' if path.endswith('attachments') else 'LIMIT_EXCEEDED')
                body=env['wsgi.input'].read(size)
                if len(body)!=size: raise MemoryErrorV2('SCHEMA_CONFLICT','incomplete body')
                if path.endswith('attachments'):
                    if actor['role']=='reader': raise MemoryErrorV2('FORBIDDEN')
                    data=wire(self.service.upload(body,env.get('HTTP_X_CONTENT_SHA256'),env.get('CONTENT_TYPE','application/octet-stream'),size))
                else:
                    request=json.loads(body)
                    data=(self.service.submit(request,actor) if isinstance(request,dict) and
                          request.get('operation')=='create_memory_snapshot' else self.service.call(request,actor))
            else: raise MemoryErrorV2('NOT_FOUND')
            status='200 OK'
        except MemoryErrorV2 as e:
            status='403 Forbidden' if e.code=='FORBIDDEN' else '400 Bad Request'
            data={'ok':False,'error':{'code':e.code,'message':str(e)}}
        except (ValueError,TypeError) as e:
            status='400 Bad Request'; data={'ok':False,'error':{'code':'SCHEMA_CONFLICT','message':str(e)}}
        body=json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        start(status,[('Content-Type','application/json; charset=utf-8'),('Content-Length',str(len(body)))])
        return [body]


class QuietHandler(WSGIRequestHandler):
    def log_message(self,*args): pass


def local_server(service,credentials,port=0):
    return make_server('127.0.0.1',port,HTTPApplication(service,credentials),handler_class=QuietHandler)


def http_invoke(base_url,token,request):
    # Ignore ambient proxy settings for the isolated local endpoint.
    req=urllib.request.Request(base_url+'/memory/v2/call',data=json.dumps(request).encode(),
        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=30) as r:
        return json.load(r)


def serve_mcp(server,inp,outp):
    for line in inp:
        response=server.handle_line(line)
        if response is not None:
            outp.write(json.dumps(response,ensure_ascii=False)+'\n'); outp.flush()
