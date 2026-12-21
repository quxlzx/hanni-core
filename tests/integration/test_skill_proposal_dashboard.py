"""HANNI-04 definition-of-done: the review flow over the real DashboardServer,
the shipped static bundle and a restart, with the acceptance gate enforced
end-to-end. Browser clicks themselves stay untested; the endpoints and the
served bundle are exercised exactly as the UI drives them."""
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
from uuid import uuid4
import pytest
from hanni.config.loader import load_config
from hanni.dashboard.chat import ChatHub
from hanni.dashboard.features import DesktopFeatures
from hanni.dashboard.server import DashboardServer
from hanni.native.skill_store import SkillStore
from hanni.models.adaptive import AdaptiveModelEngine, install, uninstall
from hanni.reliability.execution import close_service
from hanni.tools.registry import build_default_registry
ROOT = Path(__file__).resolve().parents[2]

REQUESTS = [
    {'request': 'Show my work diary', 'expect': 'hit'},
    {'request': 'Read my meeting schedule', 'expect': 'hit'},
    {'request': 'Rewrite my meeting notes', 'expect': 'miss'},
]


def procedure(triggers=('work diary',), **values):
    base = dict(name='work-diary', description='Inspect calendar appointments and availability',
                instructions='Use `google.calendar.events` with the current requested date and account. Check its receipt.',
                triggers=list(triggers), expected_revision='',
                verification='Fixture read receipt returned ok.',
                correction='Use the existing connected calendar.')
    base.update(values)
    return base


class Instance:
    """One full DashboardServer over a shared data root, as the UI would meet it."""

    def __init__(self, config, *, own_engine=True):
        self.config = config
        registry = build_default_registry(config)
        self.owns_engine = own_engine
        self.engine = None
        if own_engine:
            self.engine = AdaptiveModelEngine(config, local_probe=lambda row: {'status': 'unhealthy', 'model_id': None, 'last_heartbeat': time.time()})
            install(self.engine)
            self.engine.refresh()
        self.hub = ChatHub()
        self.shutdown = threading.Event()
        cluster = SimpleNamespace(start=lambda: None, close=lambda: None, snapshot=lambda: {'nodes': []})
        power = SimpleNamespace(start=lambda: None, close=lambda: None, project=lambda result: result)
        terminal = SimpleNamespace(project=lambda result: result)
        self.server = DashboardServer(0, SimpleNamespace(config=config, snapshot=lambda: {'sampled_at': time.time()}), self.hub,
                                      features=DesktopFeatures(config, registry=registry), shutdown_event=self.shutdown,
                                      cluster=cluster, cluster_power=power, cluster_terminal=terminal)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        self.token = self.hub.token

    def close(self):
        self.shutdown.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        if self.owns_engine:
            self.engine.close()
            uninstall(self.engine)
        self.hub.close()
        self.hub.db.close()


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled-skills'))
    config = load_config(ROOT / 'config', data_dir=tmp_path / 'state', env={})
    instance = Instance(config)
    yield (instance, config)
    instance.close()
    close_service(config.paths.data_dir)


def call(instance, path, body=None):
    headers = {'Accept': 'application/json', 'X-Hanni-Token': instance.token}
    if body is not None:
        headers.update({'Content-Type': 'application/json', 'Origin': instance.origin})
    req = urllib.request.Request(instance.origin + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.load(error)
        except Exception:
            return error.code, {}


def operate(instance, operation, data):
    return call(instance, '/api/learning', {'id': uuid4().hex, 'operation': operation, 'data': data})


def stage(config, triggers):
    skills = SkillStore(config.paths.data_dir)
    payload = procedure(triggers=triggers)
    payload['expected_revision'] = skills.detail('work-diary')['revision']
    return skills.stage(payload, source='task:task-e2e',
                        evidence={'task': 'task-e2e', 'actions': [], 'fixtures': list(REQUESTS)})


def proposals(instance):
    _, body = call(instance, '/api/learning')
    assert body.get('available') is True, body
    return {p['id']: p for p in body['proposals']}


def test_full_review_flow_gates_acceptance_and_rollback(app):
    instance, config = app
    skills = SkillStore(config.paths.data_dir)
    skills.save(**procedure())
    original_revision = skills.detail('work-diary')['revision']

    # The shipped static bundle carries the review-screen controls.
    assert call(instance, '/api/state')[0] == 200
    req = urllib.request.Request(instance.origin + '/app.js', headers={'X-Hanni-Token': instance.token})
    with urllib.request.urlopen(req, timeout=8) as response:
        bundle = response.read().decode()
    assert 'Run checks' in bundle and 'skill.rollback' in bundle

    # Stage the broad edit through the trusted tools path.
    broad = stage(config, ['work diary', 'meeting schedule', 'meeting'])
    seen = proposals(instance)[broad['id']]
    assert seen['checks']['status'] == 'checks_required' and seen['checks']['bound'] is True

    # Acceptance without checks is refused over HTTP; the live skill is untouched.
    code, body = operate(instance, 'skill.review', {'proposal_id': broad['id'], 'revision': broad['revision'], 'action': 'accept'})
    assert code >= 400 and 'replay' in json.dumps(body)
    assert skills.detail('work-diary')['triggers'] == ['work diary']

    # Run checks: the broad edit is blocked even though its totals tie.
    code, body = operate(instance, 'skill.replay', {'proposal_id': broad['id']})
    assert code == 200 and body['verdict'] == 'blocked', body
    assert proposals(instance)[broad['id']]['checks']['status'] == 'blocked'
    code, body = operate(instance, 'skill.review', {'proposal_id': broad['id'], 'revision': broad['revision'], 'action': 'accept'})
    assert code >= 400 and 'not eligible' in json.dumps(body)

    # Reject stays available.
    code, _ = operate(instance, 'skill.review', {'proposal_id': broad['id'], 'revision': broad['revision'], 'action': 'reject'})
    assert code == 200

    # The narrow edit earns eligibility and the owner accepts it.
    narrow = stage(config, ['work diary', 'meeting schedule'])
    code, body = operate(instance, 'skill.replay', {'proposal_id': narrow['id']})
    assert code == 200 and body['verdict'] == 'routing_verified_eligible', body
    code, body = operate(instance, 'skill.review', {'proposal_id': narrow['id'], 'revision': narrow['revision'], 'action': 'accept'})
    assert code == 200, body
    assert sorted(skills.detail('work-diary')['triggers']) == ['meeting schedule', 'work diary']

    # A stale replay cannot activate a draft: change the baseline, then try.
    later = stage(config, ['work diary', 'meeting schedule', 'diary'])
    code, _ = operate(instance, 'skill.replay', {'proposal_id': later['id']})
    assert code == 200
    changed = procedure(triggers=['work diary', 'agenda'])
    changed['expected_revision'] = skills.detail('work-diary')['revision']
    SkillStore(config.paths.data_dir).save(source='owner_edit:e2e', **changed)
    code, body = operate(instance, 'skill.review', {'proposal_id': later['id'], 'revision': later['revision'], 'action': 'accept'})
    assert code >= 400 and 'Stale' in json.dumps(body)

    # Roll back the accepted narrow edit through the dashboard op.
    head = skills.detail('work-diary')
    code, body = operate(instance, 'skill.rollback', {'name': 'work-diary', 'revision': head['revision'],
                                                      'target_revision': original_revision})
    assert code == 200, body
    assert skills.detail('work-diary')['triggers'] == ['work diary']
    with skills._db() as db:
        assert db.execute('SELECT count(*) FROM skill_replays').fetchone()[0] >= 2
        assert db.execute('SELECT count(*) FROM proposal_sources').fetchone()[0] >= 3


def test_restart_verifies_accepted_state_then_rollback_restores_baseline(app):
    instance, config = app
    skills = SkillStore(config.paths.data_dir)
    skills.save(**procedure())
    original_revision = skills.detail('work-diary')['revision']
    narrow = stage(config, ['work diary', 'meeting schedule'])
    code, body = operate(instance, 'skill.replay', {'proposal_id': narrow['id']})
    assert code == 200 and body['verdict'] == 'routing_verified_eligible', body
    code, _ = operate(instance, 'skill.review', {'proposal_id': narrow['id'], 'revision': narrow['revision'], 'action': 'accept'})
    assert code == 200
    assert sorted(skills.detail('work-diary')['triggers']) == ['meeting schedule', 'work diary']

    # Restart: a second full app instance over the same data root re-verifies 3/3.
    second = Instance(config, own_engine=False)
    try:
        fresh = SkillStore(config.paths.data_dir)
        assert sorted(fresh.detail('work-diary')['triggers']) == ['meeting schedule', 'work diary']
        # Roll back through the restarted app; a fresh read reproduces the original triggers.
        head = fresh.detail('work-diary')
        code, body = operate(second, 'skill.rollback', {'name': 'work-diary', 'revision': head['revision'],
                                                        'target_revision': original_revision})
        assert code == 200, body
        assert SkillStore(config.paths.data_dir).detail('work-diary')['triggers'] == ['work diary']
        with SkillStore(config.paths.data_dir)._db() as db:
            assert db.execute("SELECT count(*) FROM skill_events WHERE action='rolled_back'").fetchone()[0] >= 1
            assert db.execute('SELECT count(*) FROM skill_replays').fetchone()[0] >= 1
            assert db.execute('SELECT count(*) FROM proposal_sources').fetchone()[0] >= 1
    finally:
        second.close()
