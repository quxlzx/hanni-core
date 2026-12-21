"""Owner-configured child model routing (improvement plan 2026-12-18 item 3).

Routes resolve task classes to models declared in the owner model
configuration only; prompt-supplied endpoints fail schema and config
validation, and the routing pilot keeps write tools out of reach.
"""
from copy import deepcopy
import json
from pathlib import Path
import time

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
                                                   'token_allowance': 4096, 'pilot_read_only': True,
                                                   'strict_usage': False}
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
        persisted = child['request']['context']['route']
        assert persisted == {'task_class': 'short_extraction', 'model': 'small-extractor', 'deadline_seconds': 120,
                             'token_allowance': 4096, 'pilot_read_only': True, 'strict_usage': False, 'attempt': 1}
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


@pytest.mark.parametrize('value', [None, 0, 1, 'false', 'true'])
def test_pilot_policy_must_be_an_explicit_boolean(tmp_path, monkeypatch, value):
    doc = deepcopy(CONFIG)
    doc['routes']['short_extraction']['pilot_read_only'] = value
    write_config(tmp_path, monkeypatch, doc)
    with pytest.raises(ValueError):
        routing.routes()


def test_explicit_pilot_booleans_and_zero_children_on_invalid_policy(tmp_path, monkeypatch):
    for value in (True, False):
        doc = deepcopy(CONFIG)
        doc['routes']['short_extraction']['pilot_read_only'] = value
        write_config(tmp_path, monkeypatch, doc)
        assert routing.resolve('short_extraction')['pilot_read_only'] is value
    doc = deepcopy(CONFIG)
    doc['routes']['short_extraction']['pilot_read_only'] = 'false'
    write_config(tmp_path, monkeypatch, doc)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        task = store.submit('parent2', {'origin': 'hanni', 'prompt': 'fan out', 'context': {}, 'windows_tools': []})
        agent = AgentTools(store, task, [*agent_tool_specs(), spec()], cancelled=lambda: False)
        with pytest.raises(ValueError):
            agent.execute('delegate_task', {'task': 'x', 'tools': ['inspect'], 'task_class': 'short_extraction'}, 'c9')
        assert not [t for t in store.active() if (t['request']['context'] or {}).get('parent_task_id') == task['id']]
    finally:
        store.close()


@pytest.mark.parametrize('mode', ['healthy', 'offline', 'refused', 'denied', 'invalid'])
def test_worker_routes_falls_back_at_selection_and_on_transport(tmp_path, monkeypatch, mode):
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
        if model_id and mode == 'offline':
            raise ValueError('offline worker')
        return {'context_length': 65536, 'id': model_id or 'supervisor'}
    monkeypatch.setattr(worker, 'load_model', fake_load_model)
    menus = []

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            self.model_cfg = model_cfg

        def chat(self, messages, tools):
            menus.append((self.model_cfg.get('id'), tuple(t['function']['name'] for t in (tools or []))))
            if mode == 'refused' and self.model_cfg.get('id') == 'small-extractor':
                raise ConnectionRefusedError('connection refused by fixture')
            if mode == 'denied' and self.model_cfg.get('id') == 'small-extractor':
                import httpx
                request = httpx.Request('POST', 'http://127.0.0.1:9/chat/completions')
                raise httpx.HTTPStatusError('synthetic policy denial', request=request,
                                            response=httpx.Response(403, request=request))
            if mode == 'invalid' and self.model_cfg.get('id') == 'small-extractor':
                return {'not-a-message': True}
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
        events = [e['text'] for e in done['events']]
        assert selections[:2] == [None, 'small-extractor'], (done['state'], done.get('error'), done.get('result'))
        assert selections[2:] == ([None] if mode == 'refused' else [])
        if mode == 'healthy':
            assert done['state'] == 'review_required', done['state']
            assert menus[0][0] == 'small-extractor' and all(m[0] == 'small-extractor' for m in menus)
            assert 'local_write_file' not in menus[-1][1] and 'session_search' in menus[-1][1]
            assert any('Child routed to' in e for e in events)
            # Pilot read-only: the write tool is admitted by the parent
            # scope but withheld from the routed child's menu.
        elif mode == 'offline':
            assert menus and menus[0][0] == 'supervisor'
            assert any('unavailable; running on the supervisor selection' in e for e in events)
        elif mode == 'refused':
            assert any('failed on transport; retrying the untouched request once' in e for e in events)
            assert menus[-1][0] == 'supervisor' and menus[0][0] == 'small-extractor', menus
            assert done['state'] == 'review_required', (done['state'], done.get('error'))
        else:
            # R2 · H50: a policy denial or malformed response must NOT
            # migrate the same input to the supervisor: zero supervisor
            # requests, and the failure stays visible.
            assert not any('retrying the untouched request' in e for e in events)
            assert all(m[0] == 'small-extractor' for m in menus), menus
            assert done['state'] == 'failed', (done['state'], done.get('error'))
    finally:
        store.close()


@pytest.mark.parametrize('violation', ['deadline', 'allowance', 'healthy'])
def test_route_budgets_are_enforced_at_acceptance(tmp_path, monkeypatch, violation):
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            if violation == 'deadline':
                time.sleep(1.25)
            return {'message': {'content': 'Extracted and summarized'},
                    'usage': {'prompt_tokens': 20, 'completion_tokens': 0}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}
    if violation == 'deadline':
        route['deadline_seconds'] = 1
        route['token_allowance'] = 4096
    elif violation == 'allowance':
        route['token_allowance'] = 1
    else:
        route['token_allowance'] = 4096
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        child = store.submit('budget-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        done = store.get(child['id'])
        result = done.get('result') or {}
        if violation == 'healthy':
            assert done['state'] == 'review_required', done['state']
            assert result.get('route_violation') is None and result.get('route_spend_tokens') == 20
        else:
            expected = 'route_deadline_exceeded' if violation == 'deadline' else 'token_allowance_exceeded'
            assert done['state'] == 'failed' and done.get('error') == expected, (done['state'], done.get('error'))
            # Usage is preserved separately from the rejected answer.
            assert result.get('route_spend_tokens') == 20 and result.get('route_violation') == expected
            assert 'Extracted and summarized' not in [e['text'] for e in done['events']][-1]
    finally:
        store.close()


def test_fallback_client_keeps_the_remaining_cap(tmp_path, monkeypatch):
    # R2 · H51: both clients are clamped through the same budget check;
    # the supervisor fallback must not request 256 under a 40-token class.
    doc = deepcopy(CONFIG)
    doc['routes']['short_extraction']['token_allowance'] = 40
    write_config(tmp_path, monkeypatch, doc)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    caps = []

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            self.model_cfg = model_cfg

        def chat(self, messages, tools):
            caps.append((self.model_cfg.get('id'), self.max_tokens))
            if self.model_cfg.get('id') == 'small-extractor':
                raise ConnectionRefusedError('connection refused by fixture')
            return reply('Recovered within budget')
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        child = store.submit('cap-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'],
                        'route': {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        assert caps and all(cap == 40 for _, cap in caps), caps
    finally:
        store.close()


def test_rejected_output_never_reaches_the_parent(tmp_path, monkeypatch):
    # R2 · H51: a parent retrieving a budget-rejected child sees the failed
    # state and receipts, never the rejected answer.
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            return {'message': {'content': 'SYNTHETIC-SECRET-ANSWER'},
                    'usage': {'prompt_tokens': 20, 'completion_tokens': 0}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        parent = store.submit('privacy-parent', {'origin': 'hanni', 'prompt': 'fan out', 'context': {}, 'windows_tools': []})
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1, 'token_allowance': 1}
        child = store.submit('privacy-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': parent['id'], 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        done = store.get(child['id'])
        assert done['state'] == 'failed' and done.get('error') == 'token_allowance_exceeded'
        assert (done.get('result') or {}).get('route_spend_tokens') == 20
        assert (done.get('result') or {}).get('model_claims') == ''
        parent_agent = AgentTools(store, store.get(parent['id']), agent_tool_specs(), cancelled=lambda: False)
        observed = parent_agent.execute('agent_job', {'id': child['id'], 'action': 'result'}, 'check')
        assert observed['ok'] and observed['data']['state'] == 'failed'
        assert 'SYNTHETIC-SECRET-ANSWER' not in json.dumps(observed)
    finally:
        store.close()


def _budget_reply(content, usage, tool_call=False):
    message = {'role': 'assistant', 'content': content}
    if tool_call:
        message['tool_calls'] = [{'id': 'c1', 'type': 'function',
                                  'function': {'name': 'lookup', 'arguments': '{}'}}]
    return {'message': message, 'usage': usage}


@pytest.mark.parametrize('allowance,expected', [(400, 'two'), (35, 'bounded'), (20, 'single')])
def test_loop_token_budget_bounds_every_request(allowance, expected):
    # R3 · H51: the loop tracks remaining spend per request — output caps
    # shrink with the prompt cost reserved, and no request starts once the
    # allowance is exhausted.
    from hanni.native.loop import run_loop
    caps = []

    class Client:
        max_tokens = 256

        def chat(self, messages, tools):
            caps.append(self.max_tokens)
            if len(caps) == 1:
                return _budget_reply('', {'prompt_tokens': 12, 'completion_tokens': 8}, tool_call=True)
            return _budget_reply('finished', {'prompt_tokens': 10, 'completion_tokens': 5})

    result = run_loop(Client(), system_prompt='sys', user_message='go',
                      tool_specs=[spec('lookup')],
                      execute=lambda name, args, receipt: {'ok': True, 'data': {'value': 'x'}},
                      max_iterations=4, token_budget={'allowance': allowance, 'spent': 0})
    stats = result['stats']
    if expected == 'two':
        assert caps == [256, 256] and stats['usage_tokens'] == 35 and stats['model_requests'] == 2
    elif expected == 'bounded':
        assert caps[0] <= 35 and stats['usage_tokens'] <= 35
        assert len(caps) == 1 or caps[1] <= 15
    else:
        assert len(caps) == 1 and result['stop_reason'] == 'token_budget'
        assert stats['usage_tokens'] == 20


@pytest.mark.parametrize('allowance,state', [(15, 'failed'), (40, 'review_required')])
def test_aggregate_only_usage_counts_once(tmp_path, monkeypatch, allowance, state):
    # R3 · H51: a provider that reports only total_tokens must still cost
    # the route that many tokens; the aggregate is never double-counted.
    doc = deepcopy(CONFIG)
    doc['routes']['short_extraction']['token_allowance'] = allowance
    write_config(tmp_path, monkeypatch, doc)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            return {'message': {'content': 'Extracted and summarized'}, 'usage': {'total_tokens': 20}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        child = store.submit('total-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'],
                        'route': {**routing.resolve('short_extraction'),
                                  'task_class': 'short_extraction', 'attempt': 1}},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        done = store.get(child['id'])
        assert done['state'] == state, (done['state'], done.get('error'), done.get('result'))
        assert (done.get('result') or {}).get('route_spend_tokens') == 20
        claims = (done.get('result') or {}).get('model_claims', '')
        assert claims == '' if state == 'failed' else 'Extracted and summarized' in claims
    finally:
        store.close()


def test_strict_route_rejects_unreported_usage(tmp_path, monkeypatch):
    doc = deepcopy(CONFIG)
    doc['routes']['short_extraction']['strict_usage'] = True
    write_config(tmp_path, monkeypatch, doc)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            return {'message': {'content': 'Extracted and summarized'}, 'usage': {}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        child = store.submit('strict-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'],
                        'route': {**routing.resolve('short_extraction'),
                                  'task_class': 'short_extraction', 'attempt': 1}},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        done = store.get(child['id'])
        assert done['state'] == 'failed' and done.get('error') == 'usage_unreported_strict_route'
        assert (done.get('result') or {}).get('model_claims') == ''
    finally:
        store.close()


@pytest.mark.parametrize('iterations,allowance,expect', [
    (1, 20, 'no-final'),
    (1, 35, 'capped-final'),
    (1, 400, 'free-final'),
    (4, 20, 'ordinary-exhaustion'),
    (4, 35, 'ordinary-shrink'),
])
def test_final_request_budget(iterations, allowance, expect):
    # Brief 001 · H51: when tool iterations run out, the forced final
    # answer may request inference only if the route can still afford it,
    # capped by the same remaining-balance rule as an ordinary turn.
    from hanni.native.loop import run_loop
    caps = []

    class Client:
        max_tokens = 256

        def chat(self, messages, tools):
            caps.append(self.max_tokens)
            if len(caps) == 1:
                return _budget_reply('', {'total_tokens': 20}, tool_call=True)
            return {'message': {'role': 'assistant', 'content': 'final answer'},
                    'usage': {'total_tokens': 15}}

    result = run_loop(Client(), system_prompt='sys', user_message='go',
                      tool_specs=[spec('lookup')],
                      execute=lambda name, args, receipt: {'ok': True, 'data': {'value': 'x'}},
                      max_iterations=iterations, token_budget={'allowance': allowance, 'spent': 0})
    stats = result['stats']
    if expect == 'no-final':
        assert caps == [20], caps
        assert stats['model_requests'] == 1 and stats['usage_tokens'] == 20
        assert result['stop_reason'] == 'token_budget'
        assert 'token allowance was exhausted' in result['claims']
    elif expect == 'capped-final':
        assert caps == [35, 15], caps
        assert stats['usage_tokens'] == 35 and result['claims'] == 'final answer'
    elif expect == 'free-final':
        assert caps == [256, 256], caps
        assert stats['usage_tokens'] == 35 and result['claims'] == 'final answer'
    elif expect == 'ordinary-exhaustion':
        assert caps == [20], caps
        assert result['stop_reason'] == 'token_budget' and stats['usage_tokens'] == 20
    else:
        assert caps == [35, 15], caps
        assert result['claims'] == 'final answer' and stats['usage_tokens'] == 35


def test_real_request_bodies_obey_route_budget(tmp_path, monkeypatch):
    # Brief 001: prove the actual outbound path — production NativeClient,
    # recording transport, serialized request bodies, no external network.
    import httpx
    from hanni.native.provider import NativeClient
    from hanni.native.loop import run_loop

    scripted = [
        {'message': {'role': 'assistant', 'content': '',
                     'tool_calls': [{'id': 'c1', 'type': 'function',
                                     'function': {'name': 'lookup', 'arguments': '{}'}}]},
         'usage': {'total_tokens': 20}},
        {'message': {'role': 'assistant', 'content': 'final answer'}, 'usage': {'total_tokens': 15}},
    ]
    bodies = []

    class Recording:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json=None, headers=None):
            bodies.append(json)
            reply = scripted[min(len(bodies), len(scripted)) - 1]
            return httpx.Response(
                200, request=httpx.Request('POST', url),
                json={'choices': [{'message': reply['message'], 'finish_reason': 'stop'}],
                      'usage': reply['usage']})

        def stream(self, method, url, json=None, headers=None):
            response = self.post(url, json=json, headers=headers)
            response.headers['content-type'] = 'application/json'

            class _Stream:
                def __enter__(self_inner):
                    return response

                def __exit__(self_inner, *exc):
                    return False
            return _Stream()

    monkeypatch.setattr(httpx, 'Client', Recording)

    def fresh_client():
        return NativeClient({'id': 'fixture', 'endpoint': 'http://127.0.0.1:9/v1',
                             'source': 'local', 'native_max_tokens': 256})

    executions = []
    common = dict(system_prompt='sys', user_message='go', tool_specs=[spec('lookup')],
                  execute=lambda name, args, receipt: (executions.append(name),
                                                       {'ok': True, 'data': {'v': 1}})[1],
                  max_iterations=1)

    bodies.clear()
    outcome = run_loop(fresh_client(), token_budget={'allowance': 20, 'spent': 0}, **common)
    assert len(bodies) == 1, [b['max_tokens'] for b in bodies]
    assert bodies[0]['max_tokens'] == 20 and 'tools' in bodies[0]
    assert executions == ['lookup'] and outcome['stop_reason'] == 'token_budget'

    bodies.clear()
    executions.clear()
    outcome = run_loop(fresh_client(), token_budget={'allowance': 35, 'spent': 0}, **common)
    assert len(bodies) == 2
    assert bodies[0]['max_tokens'] == 35 and bodies[1]['max_tokens'] <= 15
    assert 'tools' not in bodies[1]
    assert executions == ['lookup'] and outcome['claims'] == 'final answer'

    bodies.clear()
    executions.clear()
    outcome = run_loop(fresh_client(), token_budget={'allowance': 400, 'spent': 0}, **common)
    assert len(bodies) == 2 and bodies[1]['max_tokens'] == 256 and outcome['claims'] == 'final answer'

    # Cancel immediately before finalization: no second request, no new
    # success credit.
    bodies.clear()
    executions.clear()
    state = {'cancel': False}
    outcome = run_loop(fresh_client(), token_budget={'allowance': 400, 'spent': 0},
                       cancelled=lambda: state['cancel'],
                       system_prompt='sys', user_message='go', tool_specs=[spec('lookup')],
                       execute=lambda name, args, receipt: (state.__setitem__('cancel', True),
                                                            {'ok': True, 'data': {'v': 1}})[1],
                       max_iterations=1)
    assert len(bodies) == 1 and outcome['interrupted']
    assert 'final answer' not in outcome['claims']
    assert outcome['stop_reason'] == 'cancelled' and state['cancel']

    # No route budget: ordinary forced-final behavior is preserved.
    bodies.clear()
    executions.clear()
    outcome = run_loop(fresh_client(), **common)
    assert len(bodies) == 2 and outcome['claims'] == 'final answer'


class _SummaryFake:
    """Fake provider whose lookup replies grow context past the compaction
    budget; counts each request with the cap offered and tags compaction
    summary inference by its system prompt."""

    lookup_turns = 99

    def __init__(self, reply_usage, summary_usage):
        from hanni.native.compact import SUMMARY_INSTRUCTION
        self.max_tokens = 256
        self.calls = []
        self.reply_usage = reply_usage
        self.summary_usage = summary_usage
        self.instruction = SUMMARY_INSTRUCTION

    def chat(self, messages, tools):
        if messages and messages[0].get('content') == self.instruction:
            self.calls.append(('summary', self.max_tokens))
            return {'message': {'role': 'assistant', 'content': 'Goal: compacted summary of prior work.'},
                    'usage': dict(self.summary_usage)}
        self.calls.append(('main', self.max_tokens))
        if len([c for c in self.calls if c[0] == 'main']) > self.lookup_turns:
            return {'message': {'role': 'assistant', 'content': 'final answer'}, 'usage': {'total_tokens': 0}}
        return {'message': {'role': 'assistant', 'content': '',
                            'tool_calls': [{'id': f'c{len(self.calls)}', 'type': 'function',
                                            'function': {'name': 'lookup', 'arguments': '{}'}}]},
                'usage': dict(self.reply_usage)}


def _fold(messages, keep=1):
    tail = [{**m, 'content': str(m.get('content') or '')[:400]} if m.get('role') == 'tool' else m
            for m in messages[-keep:]]
    return [messages[0],
            {'role': 'user', 'content': '[PRIOR CONTEXT — compacted summary]\n' + 'y' * 400},
            *tail]


def _compacts(messages, cli, kwargs):
    from hanni.native.compact import estimate_tokens
    return estimate_tokens(messages) > kwargs.get('max_tokens', 24000)


def _counting_compact(messages, cli, **kwargs):
    """Deterministic stand-in for compact(): one metered summary call plus
    a fold when history is long and over budget — what the R6 fixtures
    exercise. Mirrors compact()'s catch-to-extractive-fallback."""
    from hanni.native.compact import SUMMARY_INSTRUCTION
    if _compacts(messages, cli, kwargs):
        try:
            cli.chat([{'role': 'system', 'content': SUMMARY_INSTRUCTION},
                      {'role': 'user', 'content': 'prior history'}], None)
        except Exception:
            pass
        return _fold(messages)
    return messages


def _summary_case(allowance, *, context=1600, reply_usage=None, summary_usage=None,
                  lookup_turns=99, max_iterations=5, payload=2000):
    import hanni.native.loop as loop_module
    from hanni.native.loop import run_loop
    client = _SummaryFake(reply_usage or {'total_tokens': 20}, summary_usage or {'total_tokens': 7})
    client.lookup_turns = lookup_turns
    original = loop_module.compact
    loop_module.compact = _counting_compact
    try:
        result = run_loop(client, system_prompt='sys', user_message='go',
                          tool_specs=[spec('lookup')],
                          execute=lambda name, args, receipt: {'ok': True, 'data': {'payload': 'x' * payload}},
                          max_iterations=max_iterations, context_budget_tokens=context,
                          token_budget={'allowance': allowance, 'spent': 0})
    finally:
        loop_module.compact = original
    return client, result


@pytest.mark.parametrize('case', ['spare', 'summary-charged', 'summary-capped', 'stop-before-summary'])
def test_r6_summary_accounting(case):
    if case == 'spare':
        client, result = _summary_case(500, context=24000, lookup_turns=5, payload=9000)
        assert [kind for kind, _ in client.calls] == ['main'] * 6
        assert result['stats']['usage_tokens'] == 100
        assert result['claims'] == 'final answer'
    elif case == 'summary-charged':
        client, result = _summary_case(500, lookup_turns=5)
        summaries = [cap for kind, cap in client.calls if kind == 'summary']
        assert len(summaries) == 1
        assert result['stats']['usage_tokens'] == 107 and result['stats'].get('summary_usage_tokens') == 7
        assert result['claims'] == 'final answer'
    elif case == 'summary-capped':
        client, result = _summary_case(67)
        summaries = [cap for kind, cap in client.calls if kind == 'summary']
        assert summaries and all(cap <= 7 for cap in summaries), client.calls
        assert result['stats']['usage_tokens'] == 67
        assert result['stop_reason'] == 'token_budget'
        kinds = [kind for kind, _ in client.calls]
        assert kinds == ['main', 'main', 'main', 'summary'], kinds
    else:
        client, result = _summary_case(60)
        assert result['stats']['usage_tokens'] == 60 and result['stop_reason'] == 'token_budget'
        assert all(kind == 'main' for kind, _ in client.calls), client.calls


def _metered_fake_compact():
    """R6 substitution: a compaction callback that performs exactly one
    metered summary call, only when history is over budget."""
    from hanni.native.compact import SUMMARY_INSTRUCTION
    fired = []

    def fake(messages, cli, **kwargs):
        if fired or not _compacts(messages, cli, kwargs):
            return messages
        fired.append(True)
        try:
            cli.chat([{'role': 'system', 'content': SUMMARY_INSTRUCTION},
                      {'role': 'user', 'content': 'history'}], None)
        except Exception:
            pass
        return _fold(messages, keep=1)
    return fake


def test_r6_final_budget_stop_stays_token_budget():
    # Brief 002 item 3 / R6 case 5: after a metered final compaction leaves
    # zero, the stop must stay token_budget and issue no extra request.
    import hanni.native.loop as loop_module
    from hanni.native.loop import run_loop
    budget = {'allowance': 27, 'spent': 0}
    client = _SummaryFake({'total_tokens': 10}, {'total_tokens': 7})
    client.lookup_turns = 2
    original = loop_module.compact
    loop_module.compact = _metered_fake_compact()
    try:
        outcome = run_loop(client, system_prompt='sys', user_message='go',
                           tool_specs=[spec('lookup')],
                           execute=lambda name, args, receipt: {'ok': True, 'data': {'payload': 'x' * 40000}},
                           max_iterations=2, context_budget_tokens=1600, token_budget=budget)
    finally:
        loop_module.compact = original
    assert [kind for kind, _ in client.calls] == ['main', 'main', 'summary'], client.calls
    assert budget['spent'] == 27 and outcome['stop_reason'] == 'token_budget'
    assert 'cancelled' not in outcome['claims'].lower()
    assert 'token allowance' in outcome['claims']


def test_r6_zero_cost_compaction_keeps_the_final_answer():
    # R6 case 6: a zero-cost compaction keeps the final request at the
    # remaining cap and returns the answer.
    import hanni.native.loop as loop_module
    from hanni.native.loop import run_loop
    budget = {'allowance': 27, 'spent': 0}
    client = _SummaryFake({'total_tokens': 10}, {'total_tokens': 0})
    client.lookup_turns = 2
    original = loop_module.compact
    loop_module.compact = _metered_fake_compact()
    try:
        outcome = run_loop(client, system_prompt='sys', user_message='go',
                           tool_specs=[spec('lookup')],
                           execute=lambda name, args, receipt: {'ok': True, 'data': {'payload': 'x' * 40000}},
                           max_iterations=2, context_budget_tokens=1600, token_budget=budget)
    finally:
        loop_module.compact = original
    kinds = [kind for kind, _ in client.calls]
    assert kinds == ['main', 'main', 'summary', 'main'], kinds
    assert client.calls[-1][1] == 7 and outcome['claims'] == 'final answer'
    assert budget['spent'] == 20


def test_r6_unreported_summary_usage_hits_the_unknown_counter():
    import hanni.native.loop as loop_module
    from hanni.native.loop import run_loop
    budget = {'allowance': 500, 'spent': 0}
    client = _SummaryFake({'total_tokens': 20}, {})
    client.lookup_turns = 5
    original = loop_module.compact
    loop_module.compact = _metered_fake_compact()
    try:
        outcome = run_loop(client, system_prompt='sys', user_message='go',
                           tool_specs=[spec('lookup')],
                           execute=lambda name, args, receipt: {'ok': True, 'data': {'payload': 'x' * 2000}},
                           max_iterations=5, context_budget_tokens=1600, token_budget=budget)
    finally:
        loop_module.compact = original
    stats = outcome['stats']
    assert stats['usage_unknown_replies'] >= 1
    assert stats.get('summary_usage_unknown_replies', 0) >= 1


def test_r6_empty_summary_is_charged_once():
    # A discarded (empty) summary still costs the tokens it reported.
    client = _SummaryFake({'total_tokens': 20}, {'total_tokens': 7})
    client.lookup_turns = 5

    def empty_summary(messages, tools):
        reply = client.chat_original(messages, tools)
        if messages and messages[0].get('content') == client.instruction:
            reply = dict(reply, message={'role': 'assistant', 'content': ''})
        return reply
    client.chat_original = client.chat
    client.chat = empty_summary
    import hanni.native.loop as loop_module
    from hanni.native.loop import run_loop
    original = loop_module.compact
    loop_module.compact = _counting_compact
    try:
        outcome = run_loop(client, system_prompt='sys', user_message='go',
                           tool_specs=[spec('lookup')],
                           execute=lambda name, args, receipt: {'ok': True, 'data': {'payload': 'x' * 2000}},
                           max_iterations=5, context_budget_tokens=1600,
                           token_budget={'allowance': 500, 'spent': 0})
    finally:
        loop_module.compact = original
    summaries = [cap for kind, cap in client.calls if kind == 'summary']
    assert len(summaries) == 1
    assert outcome['stats']['usage_tokens'] == 107 and outcome['stats'].get('summary_usage_tokens') == 7





@pytest.mark.parametrize('path', ['ordinary', 'forced'])
@pytest.mark.parametrize('case', ['on-time', 'cancel-after-reply', 'second-no-usage',
                                  'cancel-after-reply-no-usage', 'interrupt-before-return'])
def test_r8_completed_replies_are_metered_once(path, case):
    # Brief R8 · H51: metering belongs to the provider call's successful
    # return, before cancellation/deadline/validation can discard the
    # answer. Raised dispatches add zero cost.
    from hanni.native.loop import run_loop
    state = {'cancel': False, 'calls': 0}

    class Client:
        max_tokens = 256

        def chat(self, messages, tools):
            state['calls'] += 1
            if state['calls'] == 1:
                return {'message': {'role': 'assistant', 'content': '',
                                    'tool_calls': [{'id': 'c1', 'type': 'function',
                                                    'function': {'name': 'lookup', 'arguments': '{}'}}]},
                        'usage': {'total_tokens': 20}}
            if case == 'interrupt-before-return':
                raise InterruptedError('dispatch interrupted')
            usage = {'total_tokens': 15} if 'no-usage' not in case else {}
            if 'cancel' in case:
                state['cancel'] = True
            return {'message': {'role': 'assistant', 'content': 'late answer'}, 'usage': usage}

    outcome = run_loop(Client(), system_prompt='sys', user_message='go',
                       tool_specs=[spec('lookup')],
                       execute=lambda name, args, receipt: {'ok': True, 'data': {'v': 1}},
                       max_iterations=1 if path == 'forced' else 4,
                       cancelled=lambda: state['cancel'],
                       token_budget={'allowance': 500, 'spent': 0})
    stats = outcome['stats']
    if case == 'on-time':
        assert stats['usage_tokens'] == 35
        assert outcome['claims'] == 'late answer'
    elif case == 'interrupt-before-return':
        assert stats['usage_tokens'] == 20
        assert stats['usage_unknown_replies'] == 0
    elif case == 'second-no-usage':
        assert stats['usage_tokens'] == 20 and stats['usage_unknown_replies'] == 1
    else:  # cancel-after-reply variants
        assert outcome['stop_reason'] == 'cancelled'
        assert 'late answer' not in outcome['claims']
        expected = 35 if case == 'cancel-after-reply' else None
        if expected is not None:
            assert stats['usage_tokens'] == 35, stats
        else:
            assert stats['usage_unknown_replies'] == 1, stats
            assert stats['usage_tokens'] == 20


def test_r8_cancelled_worker_reload_keeps_spend_one_receipt_no_draft(tmp_path, monkeypatch):
    # R8 item 2: after reloading a cancelled routed task from temporary
    # storage, the recorded spend must match what the provider completed,
    # receipts must be exactly the executed action, and no draft answer
    # may appear in claims or checkpoints.
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    import time as _time
    state = {'calls': 0}

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            state['calls'] += 1
            if state['calls'] == 1:
                return {'message': {'role': 'assistant', 'content': '',
                                    'tool_calls': [{'id': 'c1', 'type': 'function',
                                                    'function': {'name': 'session_search',
                                                                'arguments': json.dumps({'query': 'alpha'})}}]},
                        'usage': {'total_tokens': 20}}
            # Controlled clock: cross the route deadline by waiting on
            # the condition itself, never a fixed sleep window, then
            # return. The provider completed and must be charged; the
            # answer must be discarded.
            while _time.time() < deadline_at[0]:
                _time.sleep(0.01)
            return {'message': {'role': 'assistant', 'content': 'LATE-DRAFT-ANSWER'},
                    'usage': {'total_tokens': 15}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    deadline_at = [_time.time() + 0.6]
    try:
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction',
                 'attempt': 1, 'deadline_epoch': deadline_at[0]}
        child = store.submit('late-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        reopened = TaskStore(tmp_path / 'tasks.sqlite3')
        try:
            done = reopened.get(child['id'])
            assert done['state'] == 'failed', (done['state'], done.get('error'))
            result = done.get('result') or {}
            assert result.get('route_spend_tokens') == 35, (result, done.get('error'))
            assert done['usage']['tokens'] == 35 and done['usage']['unknown_replies'] == 0
            assert 'LATE-DRAFT-ANSWER' not in json.dumps(done)
            receipts = result.get('receipts') or []
            assert len(receipts) == 1, receipts
            action = reopened.action(receipts[0]['action_id'])
            assert action['state'] == 'fulfilled' and action['spec']['name'] == 'session_search'
            assert done['usage']['actions'] == [action['id']]
        finally:
            reopened.close()
    finally:
        store.close()


class _InterruptSim(BaseException):
    # Dec-20 R3 · H51: simulates control-flow interruption (worker death)
    # outside the ordinary exception handlers, between provider return
    # and ledger write.
    pass


def _dec20r3_case(tmp_path, monkeypatch, stop, cancel):
    import time as _time
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    writes = {'n': 0}

    def _faulty_record_usage(self, task_id, attempt, request, **kw):
        # The review companion interrupts the post-run refresh writes
        # (meter-time writes carry no action references).
        if 'actions' not in kw:
            return _REAL_RECORD(self, task_id, attempt, request, **kw)
        writes['n'] += 1
        if stop == 'before_first' and writes['n'] == 1:
            raise _InterruptSim('interrupted before first ledger write')
        if stop == 'before_second' and writes['n'] == 2:
            raise _InterruptSim('interrupted before second ledger write')
        return _REAL_RECORD(self, task_id, attempt, request, **kw)

    _REAL_RECORD = TaskStore.record_usage
    monkeypatch.setattr(TaskStore, 'record_usage', _faulty_record_usage)
    child_id = [None]
    calls = [0]

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            calls[0] += 1
            if calls[0] == 1:
                return {'message': {'role': 'assistant', 'content': '',
                                    'tool_calls': [{'id': 'c1', 'type': 'function',
                                                    'function': {'name': 'session_search',
                                                                'arguments': json.dumps({'query': 'alpha'})}}]},
                        'usage': {'total_tokens': 20}}
            if cancel == 'explicit':
                store_ref[0].cancel(child_id[0])
            return {'message': {'role': 'assistant', 'content': 'LATE-DRAFT-ANSWER'},
                    'usage': {'total_tokens': 15}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    store_ref = [store]
    try:
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}
        child = store.submit('r3-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        child_id[0] = child['id']
        try:
            worker.run(store.path, child['id'], {'entries': []})
        except _InterruptSim:
            pass
        reopened = TaskStore(tmp_path / 'tasks.sqlite3', recover=True)
        try:
            done = reopened.get(child['id'])
            expected_state = {'explicit': 'cancelled',
                              'ordinary': 'review_required' if stop == 'none' else 'interrupted'}[cancel]
            assert done['state'] == expected_state, (done['state'], done.get('error'))
            assert len([a for a in done['actions'] if a['state'] == 'fulfilled']) == 1
            usage = done['usage']
            if stop == 'none':
                assert usage['tokens'] == 35 and usage['incomplete'] is False, usage
                assert usage['pending_attempts'] == [], usage
            else:
                # R3 table: 'Incomplete or recovered 35'. With writes at
                # provider return the rows survive the interrupted
                # refresh; a non-recovered case must instead be visibly
                # incomplete — never silently cheap.
                assert usage['tokens'] == 35 or usage['incomplete'] is True, usage
            if cancel == 'explicit':
                assert 'LATE-DRAFT-ANSWER' not in json.dumps(done)
        finally:
            reopened.close()
    finally:
        store.close()


@pytest.mark.parametrize('cancel', ['ordinary', 'explicit'])
@pytest.mark.parametrize('stop', ['none', 'before_first', 'before_second'])
def test_dec20r3_interruption_shows_incomplete(tmp_path, monkeypatch, stop, cancel):
    _dec20r3_case(tmp_path, monkeypatch, stop, cancel)


def _dec20r2_fault_case(tmp_path, monkeypatch, faults):
    # R2 write-fault companion: injected ledger write failures must
    # reconcile or become visibly incomplete — never a silent cheap total.
    import time as _time
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    state = {'n': 0, 'failed': 0}
    _REAL_RECORD = TaskStore.record_usage

    def _faulty_record_usage(self, task_id, attempt, request, **kw):
        state['n'] += 1
        if state['n'] <= faults:
            state['failed'] += 1
            raise RuntimeError('injected ledger fault')
        return _REAL_RECORD(self, task_id, attempt, request, **kw)
    monkeypatch.setattr(TaskStore, 'record_usage', _faulty_record_usage)
    calls = [0]

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            calls[0] += 1
            if calls[0] == 1:
                return {'message': {'role': 'assistant', 'content': '',
                                    'tool_calls': [{'id': 'c1', 'type': 'function',
                                                    'function': {'name': 'session_search',
                                                                'arguments': json.dumps({'query': 'alpha'})}}]},
                        'usage': {'total_tokens': 20}}
            return {'message': {'role': 'assistant', 'content': 'final answer'},
                    'usage': {'total_tokens': 15}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}
        child = store.submit('r2f-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        reopened = TaskStore(tmp_path / 'tasks.sqlite3', recover=True)
        try:
            usage = reopened.get(child['id'])['usage']
            if usage['tokens'] == 35:
                assert usage['incomplete'] is False, (faults, usage)
            else:
                assert usage['incomplete'] is True, (faults, usage)
        finally:
            reopened.close()
    finally:
        store.close()


def test_dec20r3_replay_missing_cost_record_twice(tmp_path, monkeypatch):
    # Item 2: replay of a missing cost record is idempotent and must
    # not republish the cancelled draft or change the terminal state.
    import time as _time
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    _REAL_RECORD = TaskStore.record_usage

    def _lose_first(self, task_id, attempt, request, **kw):
        # Every write for the FIRST completed request fails: meter,
        # refresh and the bounded retry all together.
        if attempt == 0 and request == 1:
            raise RuntimeError('storage unavailable for first request')
        return _REAL_RECORD(self, task_id, attempt, request, **kw)
    monkeypatch.setattr(TaskStore, 'record_usage', _lose_first)
    calls = [0]
    child_id = [None]
    store_ref = []

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            calls[0] += 1
            if calls[0] == 1:
                return {'message': {'role': 'assistant', 'content': '',
                                    'tool_calls': [{'id': 'c1', 'type': 'function',
                                                    'function': {'name': 'session_search',
                                                                'arguments': json.dumps({'query': 'alpha'})}}]},
                        'usage': {'total_tokens': 20}}
            store_ref[0].cancel(child_id[0])
            return {'message': {'role': 'assistant', 'content': 'LATE-DRAFT-ANSWER'},
                    'usage': {'total_tokens': 15}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    store_ref.append(store)
    try:
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}
        child = store.submit('r3rp-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        child_id[0] = child['id']
        worker.run(store.path, child['id'], {'entries': []})
        reopened = TaskStore(tmp_path / 'tasks.sqlite3', recover=True)
        try:
            done = reopened.get(child['id'])
            assert done['state'] == 'cancelled', done['state']
            assert done['usage']['tokens'] == 15 and done['usage']['incomplete'] is True, done['usage']
            action_id = [a['id'] for a in done['actions'] if a['state'] == 'fulfilled']
            assert len(action_id) == 1
            # Replay the missing cost record twice (storage fault has
            # passed; replay goes through the real method).
            for _ in range(2):
                _REAL_RECORD(reopened, child['id'], 0, 1, tokens=20, actions=action_id)
            totals = reopened.usage_totals(child['id'])
            assert totals['tokens'] == 35 and totals['requests'] == 2, totals
            assert totals['actions'] == action_id
            after = reopened.get(child['id'])
            assert after['state'] == 'cancelled', after['state']
            assert 'LATE-DRAFT-ANSWER' not in json.dumps(after)
            assert 'LATE-DRAFT-ANSWER' not in json.dumps(reopened.checkpoint(child['id']))
        finally:
            reopened.close()
    finally:
        store.close()


@pytest.mark.parametrize('writer_phase', ['between', 'before', 'after'])
def test_r5_consistent_read_never_false_final(tmp_path, monkeypatch, writer_phase):
    # R5 item 1: a reader must never observe a partial subtotal marked
    # final. Writer commits on a second real connection while a reader
    # is mid-scan of usage rows and pending markers.
    db = tmp_path / 'u.sqlite3'
    reader = TaskStore(db)
    writer = TaskStore(db)
    try:
        reader.record_usage('t', 0, 1, tokens=20)
        reader.mark_usage_pending('t', 0)
        if writer_phase == 'before':
            writer.record_usage('t', 0, 2, tokens=15)
            writer.clear_usage_pending('t')
        injected = [False]
        real_records = TaskStore.usage_records

        def _inject_between(self, task_id):
            rows = real_records(self, task_id)
            if self is reader and not injected[0] and writer_phase == 'between':
                injected[0] = True
                writer.record_usage('t', 0, 2, tokens=15)
                writer.clear_usage_pending('t')
            return rows
        monkeypatch.setattr(TaskStore, 'usage_records', _inject_between)
        if writer_phase == 'after':
            seen = reader.usage_totals('t')
            writer.record_usage('t', 0, 2, tokens=15)
            writer.clear_usage_pending('t')
        else:
            seen = reader.usage_totals('t')
        # Only two coherent observations exist: the partial subtotal is
        # flagged incomplete, or the full total is final.
        if seen['tokens'] < 35:
            assert seen['incomplete'] is True, (writer_phase, seen)
        else:
            assert seen['incomplete'] is False, (writer_phase, seen)
    finally:
        reader.close()
        writer.close()


def test_r5_marker_failure_refuses_dispatch(tmp_path, monkeypatch):
    # R5 item 2: if the pending marker cannot be established, absence of
    # completion evidence must not masquerade as final: HANNI refuses
    # the first provider dispatch (zero calls) and keeps terminal state
    # without replaying tools.
    import time as _time
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    calls = [0]

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            calls[0] += 1
            return {'message': {'role': 'assistant', 'content': 'x'}, 'usage': {'total_tokens': 1}}
    monkeypatch.setattr(worker, 'NativeClient', Client)

    def _fail_marker(self, task_id, attempt):
        raise RuntimeError('storage unavailable for pending marker')
    monkeypatch.setattr(TaskStore, 'mark_usage_pending', _fail_marker)
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    try:
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}
        child = store.submit('r5m-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        worker.run(store.path, child['id'], {'entries': []})
        reopened = TaskStore(tmp_path / 'tasks.sqlite3', recover=True)
        try:
            done = reopened.get(child['id'])
            assert calls[0] == 0, f'marker failure must refuse dispatch, saw {calls[0]} calls'
            assert done['state'] in {'failed', 'interrupted'}, done['state']
            assert done['usage']['requests'] == 0 and done['usage']['pending_attempts'] == []
        finally:
            reopened.close()
    finally:
        store.close()


def test_r6_get_shares_one_snapshot_with_usage(tmp_path):
    # R6 item 1 · H54: task row, actions and usage must come from ONE
    # read snapshot. A writer on a second connection settling an
    # action, recording the final cost and clearing pending between
    # the reader's action scan and its usage scan must never yield a
    # response pairing final tokens with action references the same
    # response shows as absent.
    db = tmp_path / 'tasks.sqlite3'
    reader = TaskStore(db)
    writer = TaskStore(db)
    try:
        task = reader.submit('r6-task', {
            'origin': 'hanni', 'prompt': 'p', 'context': {}, 'windows_tools': []})
        reader.mark_usage_pending(task['id'], 0)
        reader.record_usage(task['id'], 0, 1, tokens=20)
        injected = [False]
        real_totals = TaskStore.usage_totals

        def _inject_before_usage(self, task_id):
            # Fires after get() scanned actions but before usage reads.
            if self is reader and not injected[0]:
                injected[0] = True
                action = writer.request_action(task['id'], 'call-1',
                                               {'name': 'session_search', 'target': 'local',
                                                'hash': 'h', 'remote': {}, 'schema': {}},
                                               {'query': 'x'})
                writer.settle(action['id'], 'dispatching')
                writer.settle(action['id'], 'fulfilled', {'ok': True})
                writer.record_usage(task['id'], 0, 2, tokens=15, actions=[action['id']])
                writer.clear_usage_pending(task['id'])
            return real_totals(self, task_id)
        TaskStore.usage_totals = _inject_before_usage
        try:
            seen = reader.get(task['id'])
        finally:
            TaskStore.usage_totals = real_totals
        fulfilled = {a['id'] for a in seen['actions'] if a['state'] == 'fulfilled'}
        # Coherence rule: every action reference in the ledger must
        # resolve to a fulfilled action inside the same response.
        for referenced in seen['usage']['actions']:
            assert referenced in fulfilled, (referenced, seen['actions'], seen['usage'])
        if seen['usage']['incomplete'] is False:
            assert seen['usage']['requests'] == len(
                [a for a in seen['actions']]), (seen['usage'], seen['actions'])
    finally:
        reader.close()
        writer.close()


@pytest.mark.parametrize('faults', [0, 1, 2, 3, 4, 5])
def test_dec20r2_write_faults_reconcile_or_mark_incomplete(tmp_path, monkeypatch, faults):
    _dec20r2_fault_case(tmp_path, monkeypatch, faults)


def _dec20_cancellation_case(tmp_path, monkeypatch, mode):
    import time as _time
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    monkeypatch.delenv('HANNI_DASHBOARD_URL', raising=False)
    monkeypatch.setattr(worker, 'load_soul', lambda: '')
    monkeypatch.setattr(worker, 'load_model', lambda config_path=None, model_id=None, *, output_settings=True:
                        {'context_length': 65536, 'id': model_id or 'supervisor'})
    store_ref = []

    class Client:
        max_tokens = 256

        def __init__(self, model_cfg, *args, **kwargs):
            pass

        def chat(self, messages, tools):
            calls[0] += 1
            if calls[0] == 1:
                return {'message': {'role': 'assistant', 'content': '',
                                    'tool_calls': [{'id': 'c1', 'type': 'function',
                                                    'function': {'name': 'session_search',
                                                                'arguments': json.dumps({'query': 'alpha'})}}]},
                        'usage': {'total_tokens': 20}}
            if mode == 'explicit':
                # The owner cancels while the second request is in flight.
                store_ref[0].cancel(child_id[0])
            else:
                while _time.time() < deadline_at[0]:
                    _time.sleep(0.01)
            return {'message': {'role': 'assistant', 'content': 'LATE-DRAFT-ANSWER'},
                    'usage': {'total_tokens': 15}}
    monkeypatch.setattr(worker, 'NativeClient', Client)
    calls = [0]
    deadline_at = [_time.time() + 0.6]
    child_id = [None]
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    store_ref.append(store)
    try:
        route = {**routing.resolve('short_extraction'), 'task_class': 'short_extraction', 'attempt': 1}
        if mode == 'deadline':
            route['deadline_epoch'] = deadline_at[0]
        child = store.submit('dec20-child', {
            'origin': 'hanni', 'prompt': 'summarize',
            'context': {'parent_task_id': 'parent-x', 'allowed_tools': ['session_search'], 'route': route},
            'windows_tools': []})
        child_id[0] = child['id']
        worker.run(store.path, child['id'], {'entries': []})
        reopened = TaskStore(tmp_path / 'tasks.sqlite3')
        try:
            done = reopened.get(child['id'])
            expected_state = 'cancelled' if mode == 'explicit' else 'failed'
            assert done['state'] == expected_state, (done['state'], done.get('error'))
            usage = done['usage']
            assert usage['tokens'] == 35, usage
            assert usage['unknown_replies'] == 0 and usage['requests'] == 2, usage
            actions = [a for a in done['actions'] if a['state'] == 'fulfilled']
            assert len(actions) == 1 and actions[0]['spec']['name'] == 'session_search', done['actions']
            assert usage['actions'] == [actions[0]['id']]
            assert 'LATE-DRAFT-ANSWER' not in json.dumps(done)
            checkpoint = reopened.checkpoint(child['id'])
            assert 'LATE-DRAFT-ANSWER' not in json.dumps(checkpoint)
            # Idempotence: repeating the ledger update never re-charges.
            reopened.record_usage(child['id'], 0, 1, tokens=15, actions=[actions[0]['id']])
            assert reopened.usage_totals(child['id'])['tokens'] == 35
        finally:
            reopened.close()
    finally:
        store.close()


@pytest.mark.parametrize('mode', ['explicit', 'deadline'])
def test_dec20_cancellation_paths_preserve_usage_and_receipts(tmp_path, monkeypatch, mode):
    # Dec-20 review · H51: after explicit cancellation (and the deadline
    # control), a reopened task must reconcile 35 recorded tokens, one
    # fulfilled action and one ledger reference, with no late draft in
    # the task or checkpoint.
    _dec20_cancellation_case(tmp_path, monkeypatch, mode)
