"""Lifecycle host extension, preserving the frozen seven-tool adapter source."""
import argparse,copy,json,sys
from pathlib import Path
from agent_mcp.server import Server as BaseServer
from agent_runtime.common import require,encode,digest,RuntimeErrorA1
from agent_runtime.storage_paths import StoragePaths
from multisession.database import file_hash
from multisession.snapshot_provider import DatabaseSnapshotProvider
from multisession.tools.accept_memory import activate


def load_provider(manifest_path,storage=None):
    storage=storage or StoragePaths(manifest_path)
    path=storage.resolve(manifest_path);m=json.loads(path.read_text(encoding='utf-8'))
    def asset(name):
        return storage.resolve(m[name],relative_to=path.parent)
    index_path,graph_path,db_path=asset('index'),asset('graph'),asset('database')
    require(file_hash(index_path)==m['index_sha256'] and file_hash(graph_path)==m['graph_sha256'],'MAP_VERSION_MISMATCH')
    index=json.loads(index_path.read_text());record=json.loads(graph_path.read_text())
    require(index['sha256']==m['database_sha256']==file_hash(db_path),'MAP_VERSION_MISMATCH')
    provider=DatabaseSnapshotProvider();activate(provider,record,index,m['epoch'],m.get('map_uuid','public-demo-site'))
    return provider


class Server(BaseServer):
    def __init__(self,root,host,log=None,provider=None):
        extended=copy.deepcopy(host);self.grant=extended.pop('selection_grant',None)
        # Old startup selection receipts cannot survive Runtime's restart epoch.
        require('selection' not in extended,'INVALID_HOST','use a scoped live host selection grant')
        super().__init__(root,extended,log=log)
        try:
            if provider is not None:
                # Runtime construction loads persistence only; attach the same
                # trusted provider to both consumers before exposing any tools.
                self.runtime.provider=provider
                self.runtime.memory.provider=provider
            self.ledger.execute('CREATE TABLE IF NOT EXISTS lifecycle_host(intent TEXT PRIMARY KEY,fingerprint TEXT)')
            row=self.ledger.execute('SELECT fingerprint FROM lifecycle_host WHERE intent=?',(self.intent,)).fetchone()
            require(not row or row[0]==digest(host),'HOST_INTENT_CHANGED')
            with self.ledger:self.ledger.execute('INSERT OR IGNORE INTO lifecycle_host VALUES(?,?)',(self.intent,digest(host)))
            if self.grant:
                g=self.grant
                require(set(g)=={'task_id','entity_uuid','candidate_digest','user_text','origin'},'INVALID_HOST')
                require(g['origin']=='SYNTHETIC_ACCEPTANCE_USER_SELECTION' and bool(g['user_text']),'INVALID_HOST')
                self.known_tasks.add(g['task_id'])
        except BaseException:self.close();raise

    def tools_call(self,params):
        name,args=params.get('name'),params.get('arguments',{})
        if name=='respond_to_task' and isinstance(args,dict) and args.get('action')=='select':
            try:
                require(self.initialized and self.calls<8,'RESOURCE_EXHAUSTED')
                require(self.runtime.validator.is_valid({'name':name,'arguments':args}),'INVALID_ARGUMENT')
                g=self.grant
                require(g and g['task_id']==args['task_id'],'NOT_AUTHORIZED','no explicit host selection')
                task=self.runtime._public_task(self.runtime.task(args['task_id']))
                require(task['state']=='WAITING_SELECTION','INVALID_TRANSITION')
                require(self.task_revisions.get(args['task_id'])==int(task['revision']),'REVISION_CONFLICT','read current choices first')
                require(digest(task['choices'])==g['candidate_digest'],'STALE_REFERENCE','candidate set changed')
                choice=next((x for x in task['choices'] if x['option_id']==args['option_id']),None)
                require(choice and choice['entity_uuid']==g['entity_uuid'],'NOT_AUTHORIZED','selected option differs from host user choice')
                self.selection=self.runtime.selection_receipt(self.context,args['task_id'],args['option_id'],int(task['revision']))
            except RuntimeErrorA1 as e:
                self.calls+=1
                result=self.runtime._response('REJECTED',error={'code':e.code,'message':str(e)})
                with self.ledger:self.ledger.execute('INSERT INTO audit(intent,tool,arguments,result) VALUES(?,?,?,?)',(self.intent,name,encode(args),encode(result)))
                return {'content':[{'type':'text','text':json.dumps(result,ensure_ascii=False)}],'structuredContent':result,'isError':True}
        return super().tools_call(params)


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--host-manifest',required=True);p.add_argument('--map-state')
    a=p.parse_args();provider=load_provider(a.map_state) if a.map_state else None
    s=Server(a.root,json.loads(Path(a.host_manifest).read_text()),provider=provider)
    inp,out=sys.stdin.buffer,sys.stdout.buffer;saved=sys.stdout;sys.stdout=sys.stderr
    try:
        while True:
            raw=inp.readline(65538)
            if not raw:break
            if len(raw)>65536:raise ValueError('MCP input exceeds 64 KiB')
            if not raw.strip():continue
            response=s.handle_line(raw.decode('utf-8'))
            if response is not None:out.write((json.dumps(response,ensure_ascii=False)+'\n').encode());out.flush()
    finally:sys.stdout=saved;s.close()


if __name__=='__main__':main()
