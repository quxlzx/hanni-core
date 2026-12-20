"""Dec-20 R3 · H51 item 1: verify the usage ledger under a REAL process
interruption. The worker runs in a child process against a local
OpenAI-compatible server; the child hard-exits (os._exit — no cleanup,
no atexit, no SQLite close) at the Nth ledger write. The parent then
reopens the store with recover=True and asserts the ledger contract:
subtotals are lower bounds, pending markers make loss visible, and
task state reflects the interruption.

Usage: python scripts/dec20r3_death_probe.py [iterations]
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from hanni.hermes.state import TaskStore

USAGE_TOTALS = [20, 15]


class Handler(http.server.BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        self.rfile.read(length)
        Handler.calls += 1
        if Handler.calls == 1:
            message = {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 'c1', 'type': 'function',
                 'function': {'name': 'session_search', 'arguments': json.dumps({'query': 'alpha'})}}]}
        else:
            message = {'role': 'assistant', 'content': 'the final answer'}
        tokens = USAGE_TOTALS[min(Handler.calls, len(USAGE_TOTALS)) - 1]
        data = json.dumps({'choices': [{'message': message}],
                           'usage': {'prompt_tokens': 0, 'completion_tokens': tokens,
                                     'total_tokens': tokens}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


CHILD = r'''
import json, os, sys
import hanni.hermes.state as st
real = st.TaskStore.record_usage
n = [0]

def wrap(self, *a, **k):
    n[0] += 1
    if n[0] >= int(sys.argv[3]):
        os._exit(9)  # real death: no cleanup, mid-write
    return real(self, *a, **k)

st.TaskStore.record_usage = wrap
from hanni.native import worker
worker.run(sys.argv[1], sys.argv[2], {'entries': []})
'''


def run_case(root: Path, death_at: int) -> str:
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    port = server.server_address[1]
    thread = __import__('threading').Thread(target=server.serve_forever, daemon=True)
    thread.start()
    Handler.calls = 0
    models = {'models': [
        {'id': 'supervisor', 'role': 'supervisor',
         'endpoint': f'http://127.0.0.1:{port}/v1', 'api_model': 'sup'},
        {'id': 'small-extractor', 'endpoint': f'http://127.0.0.1:{port}/v1', 'api_model': 'small'}],
        'routes': {'short_extraction': {'model': 'small-extractor',
                                        'deadline_seconds': 120, 'token_allowance': 4096}}}
    (root / 'models.yaml').write_text(yaml.safe_dump(models), encoding='utf-8')
    (root / 'bundled').mkdir(exist_ok=True)
    db = root / 'tasks.sqlite3'
    store = TaskStore(db)
    try:
        route = {'model': 'small-extractor', 'deadline_seconds': 120, 'token_allowance': 4096,
                 'pilot_read_only': True, 'task_class': 'short_extraction', 'attempt': 1}
        task = store.submit(f'death-{death_at}-{os.getpid()}', {
            'origin': 'hanni', 'prompt': 'summarize the evidence',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        env = {**os.environ, 'HOME': str(root), 'HANNI_MODEL_CONFIG': str(root / 'models.yaml'),
               'HANNI_SKILLS_DIR': str(root / 'bundled'), 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
        env.pop('HANNI_DASHBOARD_URL', None)
        script = root / 'child.py'
        script.write_text(CHILD, encoding='utf-8')
        done = subprocess.run([sys.executable, str(script), str(db), task['id'], str(death_at)],
                              env=env, capture_output=True, text=True, timeout=120)
        if done.returncode == 0:
            raise AssertionError(f'child was expected to die at write {death_at}, but completed')
        child_note = f'child rc={done.returncode} stderr_tail={done.stderr[-600:]}'
        reopened = TaskStore(db, recover=True)
        try:
            done_task = reopened.get(task['id'])
            assert done_task['state'] == 'interrupted', (done_task['state'], child_note)
            usage = done_task['usage']
            assert usage['incomplete'] is True, (death_at, usage, child_note)  # never silently cheap
            assert usage['pending_attempts'], (usage, child_note)
            if death_at == 1:
                assert usage['tokens'] == 0, (usage, child_note)
            elif death_at == 3:
                assert usage['tokens'] == 35, (usage, child_note)  # meter-time rows survived
                assert len([a for a in done_task['actions'] if a['state'] == 'fulfilled']) == 1
            else:
                assert 0 <= usage['tokens'] <= 35, (usage, child_note)
        finally:
            reopened.close()
    finally:
        store.close()
        server.shutdown()
    return f'death-at-write-{death_at}: OK'


def main():
    iterations = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    for iteration in range(iterations):
        for death_at in (1, 2, 3):
            with tempfile.TemporaryDirectory() as tmp:
                print(run_case(Path(tmp), death_at))
    print('DEATH-PROBE: ALL OK')


if __name__ == '__main__':
    main()
