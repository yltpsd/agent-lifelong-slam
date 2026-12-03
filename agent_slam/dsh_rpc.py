"""Small loopback MCP control client for the optional Harness host adapter."""
import json
import os
import urllib.request
from urllib.parse import urlparse


class ControlError(RuntimeError):
    pass


def local_url(value):
    address=urlparse(value)
    if not (address.scheme=='http' and address.hostname=='127.0.0.1' and address.port is not None
            and address.username is None and address.password is None and not address.query and not address.fragment):
        raise ValueError('control endpoint must be local loopback')
    return value.rstrip('/')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ControlError('local control redirect refused')


def opener(*handlers):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),*handlers)


class HarnessControl:
    def __init__(self,url='http://127.0.0.1:8391/mcp',token=None):
        self.url=local_url(url)
        self.headers={'Accept':'application/json, text/event-stream','Content-Type':'application/json'}
        token=token if token is not None else os.environ.get('DSH_MCP_TOKEN')
        if token:self.headers['Authorization']='Bearer '+token
        self.sequence=0;self.ready=False;self.http=opener()

    def rpc(self,method,params,notification=False,timeout=30):
        self.sequence+=1
        identifier=None if notification else self.sequence
        body={'jsonrpc':'2.0','method':method,'params':params}
        if identifier is not None:body['id']=identifier
        request=urllib.request.Request(self.url,data=json.dumps(body,ensure_ascii=False).encode('utf-8'),headers=self.headers)
        with self.http.open(request,timeout=timeout) as response:
            session=response.headers.get('mcp-session-id')
            if session:self.headers['Mcp-Session-Id']=session
            if notification or response.status==204:return None
            if 'text/event-stream' in response.headers.get('Content-Type',''):
                packet=None;data=[]
                for raw in response:
                    line=raw.decode('utf-8').rstrip('\r\n')
                    if line.startswith('data:'):data.append(line[5:].lstrip())
                    elif not line and data:
                        candidate=json.loads('\n'.join(data));data=[]
                        if candidate.get('id')==identifier:packet=candidate;break
                if packet is None:raise ControlError('MCP response ended without the requested result')
            else:packet=json.load(response)
        if packet.get('id')!=identifier or packet.get('error'):raise ControlError('MCP control request failed')
        return packet['result']

    def initialize(self):
        value=self.rpc('initialize',{'protocolVersion':'2024-11-05','capabilities':{},
            'clientInfo':{'name':'agent-slam-host','version':'0.4.0'}})
        self.headers['MCP-Protocol-Version']=value['protocolVersion']
        self.rpc('notifications/initialized',{},True)
        self.ready=True
        return value

    def call(self,name,arguments=None):
        if not self.ready:self.initialize()
        arguments=arguments or {}
        value=self.rpc('tools/call',{'name':name,'arguments':arguments},timeout=15+arguments.get('timeoutMs',30000)/1000)
        if value.get('isError'):
            message='\n'.join(item.get('text','') for item in value.get('content',[]) if item.get('type')=='text')
            raise ControlError(message[:1000] or 'Harness control tool failed')
        if isinstance(value.get('structuredContent'),dict):return value['structuredContent']
        text='\n'.join(item.get('text','') for item in value.get('content',[]) if item.get('type')=='text')
        return json.loads(text)
