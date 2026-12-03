"""One removable, explicitly owned Harness preset; other settings are preserved."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import time

import yaml


def atomic(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.pending')
    with temp.open('wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
    os.replace(temp,path)


def save(path,value):
    atomic(path,json.dumps(value,ensure_ascii=False,indent=2).encode('utf-8'))


def digest(value):return hashlib.sha256(value).hexdigest()


def configuration_rows(value):
    """Safely compare only our marked rows after the Harness YAML formatter runs."""
    class UniqueLoader(yaml.SafeLoader):pass
    def unique(loader,node,deep=False):
        result={}
        for key,item in loader.construct_pairs(node,deep=deep):
            if key in result:raise ValueError('duplicate generated configuration key')
            result[key]=item
        return result
    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,unique)
    rows=yaml.load(value.decode('utf-8'),Loader=UniqueLoader)
    if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
        raise ValueError('owned configuration must contain object rows')
    return rows


def linux_path(path):
    path=Path(path).resolve()
    if not path.drive:raise ValueError('WSL transport requires a Windows drive path')
    return '/mnt/'+path.drive[0].lower()+path.as_posix()[2:]


class ProfileLease:
    def __init__(self,profile,work,preset,command,args,model_selection=None):
        self.profile=Path(profile).resolve();self.work=Path(work).resolve();self.preset=preset
        self.manifest=self.work/'profile-lease.json'
        self.work.mkdir(parents=True,exist_ok=True)
        source=Path(__file__).resolve().parent/'harness/boundary.mjs'
        guard=self.work/('boundary-'+digest(source.read_bytes())[:12]+'.mjs')
        shutil.copyfile(source,guard)
        self.ready=self.work/'preset-ready.json'
        row={'id':preset,'name':'@deepseek-ai/dsh-agent-preset','config':{'id':preset,
            'name':'Agent SLAM 七工具工作台','plugins':[
                {'id':'persona','name':'@deepseek-ai/dsh-persona','config':{
                    'prefix':'你是四足机器人空间记忆和任务助手。根据用户原文和工具回执回答。',
                    'complete':False,'includeRuntimeContext':False}},
                {'id':'native-executor','name':'@deepseek-ai/dsh-tool-executor-native'},
                {'id':'boundary','name':guard.as_uri(),'inject':['tools'],'config':{
                    'traceFile':str(self.work/'model-steps.jsonl'),'readyFile':str(self.ready),'preset':preset,
                    'requiredModel':model_selection,
                    'sessionReadyDirectory':str(self.work/'session-readiness')}},
                {'id':'lifelong-mcp','name':'@deepseek-ai/dsh-mcp-client','config':{
                    'serverName':'lifelong_memory','transport':'stdio','command':command,'args':args,
                    'startupTimeoutMs':90000,'toolCallTimeoutMs':40000,'failOnStartupError':True,
                    'reconnect':{'enabled':False}}}]}}
        endpoint=('\n- '+json.dumps({'id':'llm-deepseek','config':{
            'baseURL':'https://api.deepseek.com/anthropic'}},indent=2)
            if model_selection and model_selection['provider']=='deepseek-official' else '')
        self.block=('\n# BEGIN '+preset+endpoint+'\n- '+json.dumps({'insert':[row]},ensure_ascii=False,indent=2)
                    +'\n# END '+preset+'\n').encode('utf-8')
        self.active=False

    def owned_span(self,current):
        begin=('# BEGIN '+self.preset+'\n').encode();end=('# END '+self.preset+'\n').encode()
        if current.count(begin)!=1 or current.count(end)!=1:
            raise RuntimeError('owned preset markers changed; preserving current profile for review')
        start=current.index(begin);finish=current.index(end,start)+len(end)
        if start and current[start-1:start]!=b'\n':raise RuntimeError('owned marker is not a separate line')
        actual=current[start+len(begin):finish-len(end)]
        expected=self.block[self.block.index(begin)+len(begin):self.block.index(end)]
        try:unchanged=configuration_rows(actual)==configuration_rows(expected)
        except (ValueError,UnicodeError,yaml.YAMLError):unchanged=False
        if not unchanged:raise RuntimeError('owned preset changed; preserving current profile for review')
        return start,finish

    def apply(self):
        current=self.profile.read_bytes()
        if self.block in current:
            if not self.manifest.is_file():raise RuntimeError('existing preset has no local ownership record')
            self.active=True;return
        if ('# BEGIN '+self.preset).encode() in current:
            if not self.manifest.is_file():raise RuntimeError('existing preset has no local ownership record')
            self.owned_span(current);self.active=True;return
        save(self.manifest,{'profile':str(self.profile),'before_sha256':digest(current),
                            'block':self.block.decode('utf-8'),'preset':self.preset})
        self.ready.unlink(missing_ok=True)
        # Append never overwrites a concurrent user's earlier edit.
        with self.profile.open('ab') as stream:stream.write(self.block);stream.flush();os.fsync(stream.fileno())
        if self.profile.read_bytes().count(self.block)!=1:raise RuntimeError('profile changed while adding preset')
        self.active=True

    def wait_ready(self,timeout=90):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if self.ready.is_file():
                value=json.loads(self.ready.read_text(encoding='utf-8'))
                if value.get('preset')==self.preset and value.get('policy')=='seven-tools-v1':return
            time.sleep(.2)
        raise RuntimeError('Harness did not activate the owned preset; inspect its configuration diagnostics')

    def close(self):
        if not self.active:return {'removed':False}
        record=json.loads(self.manifest.read_text(encoding='utf-8'))
        current=self.profile.read_bytes()
        normalized=current.count(self.block)!=1
        if normalized:
            start,finish=self.owned_span(current)
            updated=current[:start]+current[finish:]
        else:updated=current.replace(self.block,b'',1)
        if self.profile.read_bytes()!=current:raise RuntimeError('profile changed during cleanup; preserving it for review')
        atomic(self.profile,updated);self.active=False
        return {'removed':True,'original_restored':digest(updated)==record['before_sha256'],
                'other_edits_preserved':digest(updated)!=record['before_sha256'],
                'formatting_normalized':normalized}

    @classmethod
    def close_owned(cls,profile,work):
        work=Path(work).resolve();manifest=work/'profile-lease.json'
        record=json.loads(manifest.read_text(encoding='utf-8'))
        if Path(record['profile']).resolve()!=Path(profile).resolve():raise RuntimeError('profile ownership path differs')
        lease=cls.__new__(cls);lease.profile=Path(profile).resolve();lease.work=work
        lease.manifest=manifest;lease.block=record['block'].encode('utf-8');lease.preset=record['preset'];lease.active=True
        return lease.close()
