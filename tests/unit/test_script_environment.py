"""Generated scripts inherit explicit platform requirements only (plan 2026-12-18 item 1).

The second parametrized case fails on revisions that copy the parent
environment: a generated program must not observe unrelated settings
without making an authorized tool call.
"""
import json
import os
from pathlib import Path
import sys
import threading
import time

import psutil
import pytest

from hanni.native.code_execution import run_code


@pytest.mark.parametrize("present", [False, True])
def test_script_environment(tmp_path, monkeypatch, present):
    for key in list(os.environ):
        if key.upper() not in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}:
            monkeypatch.delenv(key, raising=False)
    if present:
        monkeypatch.setenv("PLAN_DUMMY", "fixture")
    result = run_code(
        "import os; print(os.getenv('PLAN_DUMMY', 'absent'))",
        runtime=None, call_id=f"env-{present}", workspace=tmp_path,
        cancelled=lambda: False,
    )
    assert result["ok"]
    assert result["data"]["tool_calls"] == 0
    assert result["data"]["stdout"].strip() == "absent"


def test_script_does_not_inherit_parent_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HANNI_DATA_DIR", str(tmp_path / "parent-secrets"))
    monkeypatch.setenv("HANNI_MODEL_API_KEY", "fixture-secret")
    monkeypatch.setenv("PATH", "/parent-bin" + os.pathsep + os.environ.get("PATH", ""))
    code = ("import os\n"
            "print(os.getenv('HANNI_DATA_DIR', 'absent'),"
            " os.getenv('HANNI_MODEL_API_KEY', 'absent'),"
            " 'PATHHASPARENTBIN' if '/parent-bin' in os.environ.get('PATH', '') else '')\n")
    result = run_code(code, runtime=None, call_id='env-leak', workspace=tmp_path,
                      cancelled=lambda: False)
    assert result["ok"]
    stdout = result["data"]["stdout"]
    assert "absent absent" in stdout and "PATHHASPARENTBIN" not in stdout


class _RecordingRuntime:
    def __init__(self):
        self.calls = []

    def call(self, name, arguments, action_id):
        self.calls.append({'name': name, 'arguments': arguments, 'action_id': action_id})
        return {'ok': True, 'id': f'receipt-{len(self.calls)}', 'result': {'echo': arguments}}


def test_one_permitted_rpc_produces_one_receipt(tmp_path):
    runtime = _RecordingRuntime()
    code = ("import hanni_tools\n"
            "r = hanni_tools.call('calendar.list_events', {'limit': 2})\n"
            "print(r['ok'], r['id'])\n")
    result = run_code(code, runtime=runtime, call_id='rpc-ok', workspace=tmp_path,
                      cancelled=lambda: False)
    assert result['ok'] and result['data']['tool_calls'] == 1 and len(runtime.calls) == 1
    assert 'True receipt-1' in result['data']['stdout']
    assert runtime.calls[0]['action_id'] == 'rpc-ok:rpc:1'


def test_denied_dispatches_never_reach_the_runtime(tmp_path):
    runtime = _RecordingRuntime()
    code = ("import hanni_tools\n"
            "for blocked in ('execute_code', 'delegate_task'):\n"
            "    try:\n"
            "        hanni_tools.call(blocked, {})\n"
            "        print('DISPATCHED', blocked)\n"
            "    except Exception:\n"
            "        print('blocked', blocked)\n")
    result = run_code(code, runtime=runtime, call_id='rpc-deny', workspace=tmp_path,
                      cancelled=lambda: False)
    assert runtime.calls == []  # zero denied writes dispatched
    assert result['ok'] and result['data']['tool_calls'] == 0
    assert result['data']['stdout'].count('blocked') == 2 and 'DISPATCHED' not in result['data']['stdout']


def test_cancelled_script_leaves_no_surviving_children(tmp_path):
    pid_file = tmp_path / 'child.json'
    code = ("import json, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
            " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"Path({str(pid_file)!r}).write_text(json.dumps(child.pid))\n"
            "print('spawned', flush=True)\n"
            "time.sleep(30)\n")
    flag = {'cancel': False}
    timer = threading.Timer(1.0, lambda: flag.update(cancel=True))
    timer.start()
    try:
        result = run_code(code, runtime=None, call_id='cancel-tree', workspace=tmp_path,
                          cancelled=lambda: flag['cancel'], timeout=20)
    finally:
        timer.cancel()
    assert result['message'] == 'cancelled'
    pid = json.loads(pid_file.read_text())
    try:
        child = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return  # reaped with the group: zero surviving children
    try:
        _, alive = psutil.wait_procs([child], timeout=2)
        assert not alive, 'A cancelled script left its background child running.'
    finally:
        if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
            child.kill()
            child.wait(timeout=5)
