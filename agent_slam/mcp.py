"""Serve the seven tools to any MCP client for one trusted workbench turn."""
import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlparse

from workbench.launch import post
from workbench.mcp import Server


class ExternalSession(Server):
    def __init__(self, connection, job):
        self.host_job=job
        super().__init__({'url':connection['url'],'ticket':job['ticket']})

    def initialize(self, params):
        response=super().initialize(params)
        trusted={key:self.host_job[key] for key in ('text','history','recordable','origin')}
        response['instructions']+='\n本轮工作台用户输入及已存历史：'+json.dumps(trusted,ensure_ascii=False)
        return response


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection',type=Path,required=True)
    selection=parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--turn-id')
    selection.add_argument('--claim-next',action='store_true')
    args=parser.parse_args()
    connection=json.loads(args.connection.read_text(encoding='utf-8'))
    if not isinstance(connection,dict) or not isinstance(connection.get('url'),str):
        parser.error('connection must contain a local workbench URL')
    try:
        address=urlparse(connection.get('url',''))
        local=(address.scheme=='http' and address.hostname=='127.0.0.1'
               and address.username is None and address.password is None and address.port is not None
               and address.path in ('','/') and not address.params and not address.query and not address.fragment)
    except (ValueError,TypeError):
        local=False
    if not local:
        parser.error('connection must name the local workbench')
    connection['url']=connection['url'].rstrip('/')
    job=post(connection,'/runner/claim',{'turn_id':args.turn_id} if args.turn_id else {})
    if not job:
        parser.error('the specified turn has no queued job')
    server=ExternalSession(connection,job)
    error=None
    try:
        for raw in sys.stdin.buffer:
            if len(raw)>65536:
                raise ValueError('MCP request is too large')
            if not raw.strip():
                continue
            response=server.handle_line(raw.decode('utf-8'))
            if response is not None:
                sys.stdout.write(json.dumps(response,ensure_ascii=False)+'\n')
                sys.stdout.flush()
    except BaseException:
        error='外部 MCP 连接中断；请按持久任务回执核对本轮执行。'
        raise
    finally:
        try:
            post(connection,'/runner/complete',{'job_id':job['job_id'],
                 'answer':'外部 MCP 工具会话已结束。模型答复保留在接入端，业务结果见任务回执。','error':error})
        finally:
            server.config.clear()
            job.clear()
            connection.clear()


if __name__=='__main__':
    main()
