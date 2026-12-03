"""Windows integration driver: real HTTP channel, Nav2 process and durable stores.

This is automated test input, not a human observation. No business database edits.
"""
import argparse
import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlparse
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent.parent


class Client:
    def __init__(self, root):
        self.root = root
        self.config = json.loads((root / 'workbench/run/connection.json').read_text())
        self.url = self.config['url']
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.opener.open(self.url).read()
        self.csrf = self.request('/api/session')['csrf']
        self.cid = self.state()['conversation']['id']
        self.trace = root / 'acceptance_http.jsonl'

    def request(self, path, body=None, runner=False):
        headers = {'Origin': self.url, 'Content-Type': 'application/json'}
        if runner:
            headers['Authorization'] = 'Bearer ' + self.config['runner_token']
        elif hasattr(self, 'csrf'):
            headers['X-WB-CSRF'] = self.csrf
        req = urllib.request.Request(self.url + path, data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None, headers=headers)
        with self.opener.open(req, timeout=30) as response:
            value = json.load(response)
        if hasattr(self, 'trace') and body is not None:
            with self.trace.open('a', encoding='utf-8') as output:
                output.write(json.dumps({'path': path, 'body': body, 'response': value}, ensure_ascii=False) + '\n')
        if body is not None:
            assert value['ok'], value
            return value['data']
        return value

    def state(self):
        return self.request('/api/state' + ('?conversation=' + self.cid if hasattr(self, 'cid') else ''))

    def action(self, action, fields, nonce=None):
        body = {'conversation': self.cid, 'action': action, 'fields': fields, 'nonce': nonce or str(uuid.uuid4())}
        return self.request('/api/action', body), body

    def task(self, tid):
        return next(t for t in self.state()['tasks'] if t['task_id'] == tid)

    def start(self, name):
        result, request = self.action('inspect', {'name': name})
        task_id = result['result']['data']['task_id']
        task = self.task(task_id)
        if task['state'] == 'WAITING_SELECTION':
            option = next(c for c in task['choices'] if c['name'] == name)
            self.action('task_action', {'form': task['form'], 'action': 'select', 'option_id': option['option_id']})
        return task_id, request

    def wait(self, tid, expected):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            task = self.task(tid)
            if task['state'] in expected:
                return task
            assert task['state'] not in ('FAILED', 'CANCELLED', 'SUCCEEDED', 'WAITING_CAPABILITY', 'NEEDS_REVALIDATION'), task
            time.sleep(.4)
        raise AssertionError(('timeout', tid, self.task(tid)))

    def effect_running(self, tid):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            rows = [x for x in self.state()['simulation']['effects'] if x['state'] == 'RUNNING']
            if rows:
                return rows[0]
            time.sleep(.1)
        raise AssertionError(('no active Nav2 goal', tid))

    def reports(self):
        return self.state()['simulation']['reports']


def main():
    p = argparse.ArgumentParser()
    p.add_argument('root')
    args = p.parse_args()
    root = Path(args.root).resolve()
    result = {'passed': False, 'input_channel': 'automated integration requests via workbench HTTP', 'cases': []}
    spawned = None
    try:
        client = Client(root)
        initial = client.state()
        north = next((t for t in initial['tasks'] if t['template_id'] == 'inspect_place'), None)
        if north is None:
            task_id, _ = client.start('仿真北侧点')
            north = client.wait(task_id, {'SUCCEEDED'})
        assert north['state'] == 'SUCCEEDED'
        result['cases'].append({'case': 'navigation_to_north', 'task': north['task_id'], 'state': north['state']})
        original_places = {x['name']: x['entity_uuid'] for x in initial['places']}

        tid, request = client.start('仿真远侧点')
        effect = client.effect_running(tid)
        task = client.task(tid)
        response, cancel = client.action('task_action', {'form': task['form'], 'action': 'cancel'})
        assert client.request('/api/action', cancel) == response
        final = client.wait(tid, {'CANCELLED'})
        assert not any(x['task_id'] == tid for x in client.reports())
        result['cases'].append({'case': 'cancel_inflight_and_retry', 'task': tid, 'action': effect['id'], 'state': final['state']})
        print('CANCEL_PASSED', flush=True)

        tid, request = client.start('仿真远侧点')
        effect = client.effect_running(tid)
        (root / 'restart-executor').touch()
        final = client.wait(tid, {'SUCCEEDED'})
        result['cases'].append({'case': 'executor_restart_inflight', 'task': tid, 'action': effect['id'], 'goal_uuid': effect['goal_uuid'], 'state': final['state']})
        print('EXECUTOR_RESTART_PASSED', flush=True)

        text = '  仿真验收原文：仅记录测试备注，未检查真实设备。\n重启后必须逐字保留。  '
        response, report_request = client.action('report', {'entity_uuid': original_places['仿真北侧点'], 'text': text})
        assert response['result']['execution']['state'] == 'SUCCEEDED'
        before = client.reports()
        tid, request = client.start('仿真返回点')
        effect = client.effect_running(tid)
        old_boot = client.config['boot']
        client.request('/runner/shutdown', {}, runner=True)
        # Wait until the server has closed its writer lock before restarting.
        time.sleep(1.)
        log = (root / 'workbench_restart_launcher.log').open('wb')
        command = ([sys.executable, '-m', 'gazebo_trial.server', '--test-mode', '--root', str(root/'workbench'), '--port', str(urlparse(client.url).port)]
            if os.name == 'posix' else [sys.executable, '-X', 'utf8', str(HERE.parent / 'workbench/launch.py'), '--gazebo', '--test-mode',
                '--root', str(root / 'workbench'), '--no-open'])
        spawned = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, cwd=PROJECT)
        for _ in range(90):
            config = json.loads((root / 'workbench/run/connection.json').read_text())
            if config['boot'] != old_boot:
                break
            assert spawned.poll() is None, 'workbench failed to restart'
            time.sleep(.5)
        else:
            raise AssertionError('restart timeout')
        client = Client(root)
        final = client.wait(tid, {'SUCCEEDED'})
        repeated = client.request('/api/action', request)
        assert repeated['result']['data']['task_id'] == tid
        for _ in range(3):
            client.state()
        after = client.reports()
        assert len(after) == len(before) + 1
        assert {x['id'] for x in before} <= {x['id'] for x in after}
        assert any(x['text'] == text and x['evidence_class'] == 'USER_REPORT' for x in after)
        assert original_places == {x['name']: x['entity_uuid'] for x in client.state()['places']}
        result['cases'].append({'case': 'workbench_restart_inflight_and_retry', 'task': tid, 'action': effect['id'], 'state': final['state'],
                                'old_reports_preserved': len(before), 'raw_text_exact': True, 'place_ids_preserved': True})
        print('WORKBENCH_RESTART_PASSED', flush=True)

        state = client.state()
        new = client.request('/api/conversation', {'space': state['conversation']['space']})
        client.cid = new['conversation_id']
        target = original_places['仿真北侧点']
        query, _ = client.action('history', {'entity_uuid': target})
        report_ids = [x['report_id'] for x in query['result']['data']['reports']]
        assert len(report_ids) == 2
        full = [client.request('/api/report', {'space': state['conversation']['space'], 'report_id': rid}) for rid in report_ids]
        assert any(x['text'] == text for x in full)
        result['cases'].append({'case': 'new_conversation_readback', 'report_ids': report_ids, 'raw_text_exact': True})

        result['effects'] = client.state()['simulation']['effects']
        assert len(result['effects']) == 4, result['effects']
        assert all(x['dispatches'] == 1 for x in result['effects'])
        assert sorted(x['state'] for x in result['effects']) == ['CANCELLED', 'SUCCEEDED', 'SUCCEEDED', 'SUCCEEDED']
        assert len(client.reports()) == 4
        result.update(passed=True, reports=4, simulation_reports=3, user_reports=1, url=client.url)
        print(json.dumps({'passed': True, 'effects': 4, 'reports': 4, 'url': client.url}), flush=True)
        # Keep the replacement manually launched workbench available for final UI verification.
    except BaseException as exc:
        result['error'] = repr(exc)
        raise
    finally:
        (root / 'acceptance.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
