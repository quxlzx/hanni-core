"""Owner-configured child model routing (improvement plan 2026-12-18 item 3).

Routes resolve task classes to models declared in the owner model
configuration only; prompt-supplied endpoints fail schema and config
validation, and the routing pilot keeps write tools out of reach.
"""
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from hanni.hermes.state import TaskStore
from hanni.native import routing, worker
from hanni.native.agent_tools import AgentTools, agent_tool_specs

CONFIG = {'models': [
    {'id': 'supervisor', 'role': 'supervisor', 'endpoint': 'http://127.0.0.1:9', 'api_model': 'sup'},
    {'id': 'small-extractor', 'endpoint': 'http://127.0.0.1:9', 'api_model': 'small'},
], 'routes': {'short_extraction': {'model': 'small-extractor', 'deadline_seconds': 120, 'token_allowance': 4096}}}


def write_config(tmp_path, monkeypatch, doc=CONFIG):
    path = tmp_path / 'models.yaml'
    path.write_text(yaml.safe_dump(doc), encoding='utf-8')
    monkeypatch.setenv('HANNI_MODEL_CONFIG', str(path))
    return path


def spec(name='inspect'):
    return {'name': name, 'target': 'local', 'hash': 'test', 'remote': {}, 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {
            'type': 'object', 'properties': {}, 'additionalProperties': False}}}}


def reply(content=''):
    return {'message': {'content': content}}


def test_routes_resolve_only_to_declared_models(tmp_path, monkeypatch):
    write_config(tmp_path, monkeypatch)
    assert routing.resolve('short_extraction') == {'model': 'small-extractor', 'deadline_seconds': 120,
                                                   'token_allowance': 4096, 'pilot_read_only': True}
    assert routing.resolve('unclassified') is None and routing.resolve(None) is None


def test_route_configuration_fails_closed(tmp_path, monkeypatch):
    smuggled = deepcopy(CONFIG)
    smuggled['routes']['short_extraction']['endpoint'] = 'http://prompt-controlled.example'
    write_config(tmp_path, monkeypatch, smuggled)
    with pytest.raises(ValueError):
        routing.routes()
    undefined = deepcopy(CONFIG)
    undefined['routes']['short_extraction']['model'] = 'not-in-owner-file'
    write_config(tmp_path, monkeypatch, undefined)
    with pytest.raises(ValueError):
        routing.routes()


def test_delegate_persists_route_and_rejects_prompt_endpoints(tmp_path, monkeypatch):
    write_config(tmp_path, monkeypatch)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        task = store.submit('parent', {'origin': 'hanni', 'prompt': 'fan out', 'context': {}, 'windows_tools': []})
        agent = AgentTools(store, task, [*agent_tool_specs(), spec()], cancelled=lambda: False)
        result = agent.execute('delegate_task',
                               {'task': 'extract names', 'tools': ['inspect'], 'task_class': 'short_extraction'}, 'c1')
        child = store.get(result['data']['job_id'])
        assert child['request']['context']['route'] == {
            'task_class': 'short_extraction', 'model': 'small-extractor', 'deadline_seconds': 120,
            'token_allowance': 4096, 'pilot_read_only': True, 'attempt': 1}
        # The logical action id is deterministic per parent call, so a
        # retry of the same call carries the same identity.
        assert child['key'].startswith('child-')
        again = agent.execute('delegate_task',
                              {'task': 'extract names', 'tools': ['inspect'], 'task_class': 'short_extraction'}, 'c1')
        assert again['data']['job_id'] == result['data']['job_id']
        with pytest.raises(ValueError, match='routing configuration'):
            agent.execute('delegate_task', {'task': 'x', 'tools': ['inspect'], 'task_class': 'arbitrary_host'}, 'c2')
        from jsonschema import Draft202012Validator
        delegate = next(s for s in agent_tool_specs() if s['name'] == 'delegate_task')
        validator = Draft202012Validator(delegate['schema']['function']['parameters'])
        assert not validator.is_valid({'task': 'x', 'tools': [], 'endpoint': 'http://evil.example'})
    finally:
        store.close()


@pytest.mark.parametrize('routed_available', [True, False])
def test_worker_selects_routed_model_or_falls_back(tmp_path, monkeypatch, routed_available):
    write_config(tmp_path, monkeypatch)
    # Discovery opens a host-relative live catalog if one exists; pin home
    # to the temporary root so the test does not depend on host layout.
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    selections = []

    def fake_load_model(config_path=None, model_id=None, *, output_settings=True):
        selections.append(model_id)
        if model_id and not routed_available:
            raise ValueError('offline worker')
        return {'context_length': 65536, 'id': model_id or 'supervisor'}
    monkeypatch.setattr(worker, 'load_model', fake_load_model)
    menus = []

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            self.model_cfg = model_cfg

        def chat(self, messages, tools):
            menus.append([t['function']['name'] for t in (tools or [])])
            return reply('Extracted and summarized')
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        child = store.submit('routed-child', {
            'origin': 'hanni', 'prompt': 'summarize the transcript',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search', 'local_write_file'],
                        'route': {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        done = store.get(child['id'])
        assert done['state'] in worker.TERMINAL or done['state'] == 'completed', done['state']
        assert selections == [None, 'small-extractor'], done['state']
        events = [e['text'] for e in done['events']]
        if routed_available:
            assert any('Child routed to' in e for e in events)
        else:
            assert any('unavailable; running on the supervisor selection' in e for e in events)
        # Pilot read-only: the write tool is admitted by the parent scope
        # but withheld from the routed child's menu.
        assert 'local_write_file' not in menus[-1] and 'session_search' in menus[-1]
    finally:
        store.close()
