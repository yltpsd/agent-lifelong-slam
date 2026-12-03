"""Client-only CLI/MCP. A local server must be started explicitly by the harness."""
import argparse
import json
import os
import sys
from .interfaces import MCPServer, cli_call, http_invoke, serve_mcp


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--url',default='http://127.0.0.1:8644')
    p.add_argument('--space',required=True)
    p.add_argument('--mcp',action='store_true')
    args,rest=p.parse_known_args()
    token=os.environ.get('MEMORY_V2_TOKEN')
    if not token: p.error('MEMORY_V2_TOKEN must be set locally')
    invoke=lambda req:http_invoke(args.url,token,req)
    if args.mcp: serve_mcp(MCPServer(invoke,args.space),sys.stdin,sys.stdout)
    else:
        result=cli_call(rest,invoke,args.space)
        print(json.dumps(result,ensure_ascii=False)); return 0 if result['ok'] else 1


if __name__=='__main__': raise SystemExit(main())
