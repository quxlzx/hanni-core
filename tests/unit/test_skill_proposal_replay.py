"""HANNI-04 step 1: skill proposals must prove themselves before the
owner can accept them. Red-first acceptance suite for the replay gate,
evidence binding, staleness, sources and rollback."""
from copy import deepcopy

import pytest

from hanni.native.skill_store import SkillStore
from hanni.native.skills import match_skills
from hanni.native.skill_replay import replay_proposal

REQUESTS = [
    {'request': 'Show my work diary', 'expect': 'hit'},
    {'request': 'Read my meeting schedule', 'expect': 'hit'},
    {'request': 'Rewrite my meeting notes', 'expect': 'miss'},
]


def procedure(name='work-diary', triggers=('work diary',), **values):
    base = dict(name=name, description='Inspect calendar appointments and availability',
                instructions='Use `google.calendar.events` with the current requested date and account. Check its receipt.',
                triggers=list(triggers), expected_revision='',
                verification='Fixture read receipt returned ok.',
                correction='Use the existing connected calendar.')
    base.update(values)
    return base


def select_names(store, text):
    rendered = match_skills(store.catalog(), text)
    return {line.split('### skill: ', 1)[1].split('\n')[0]
            for line in rendered.split('\n') if line.startswith('### skill: ')}


def decisions(store):
    # The work-diary demonstration table (correct-decision column): expected
    # hits selected AND the negative control left out.
    out = []
    for case in REQUESTS:
        hit = select_names(store, case['request']) >= {'work-diary'}
        out.append(hit if case['expect'] == 'hit' else not hit)
    return out


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    store = SkillStore(tmp_path)
    store.save(**procedure())
    return store


def stage_edit(store, triggers, *, fixtures=None, name='work-diary'):
    payload = procedure(triggers=triggers)
    payload['expected_revision'] = store.detail(name)['revision']
    evidence = {'task': 'task-a', 'actions': [], 'fixtures': deepcopy(fixtures or REQUESTS)}
    return store.stage(payload, source='task:task-a', evidence=evidence)


def test_baseline_selects_two_of_three(store):
    # hit kept, targeted miss, negative control kept out
    assert decisions(store) == [True, False, True]


def test_broad_edit_ties_the_score_but_breaks_a_negative_control(store, tmp_path, monkeypatch):
    staged = stage_edit(store, ['work diary', 'meeting schedule', 'meeting'])
    result = replay_proposal(store, staged['id'])
    assert result['verdict'] == 'blocked'
    broken = [c for c in result['cases'] if c['status'] == 'regressed_negative']
    assert [c['request'] for c in broken] == ['Rewrite my meeting notes']
    # Acceptance is refused even though the totals tie the baseline.
    before = store.detail('work-diary')['revision']
    with pytest.raises(ValueError, match='not eligible'):
        store.review(staged['id'], staged['revision'], 'accept')
    assert store.detail('work-diary')['revision'] == before  # live matcher stays 2/3


def test_narrow_edit_replays_to_three_of_three_and_may_be_accepted(store):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    result = replay_proposal(store, staged['id'])
    assert result['verdict'] == 'routing_verified_eligible'
    assert result['candidate_decisions'] == [True, True, True]
    assert result['baseline_decisions'] == [True, False, True]
    accepted = store.review(staged['id'], staged['revision'], 'accept')
    assert accepted['status'] == 'accepted'
    assert decisions(store) == [True, True, True]


def test_live_matcher_untouched_until_owner_accepts(store):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    replay_proposal(store, staged['id'])
    assert decisions(store) == [True, False, True]  # preview only
    store.review(staged['id'], staged['revision'], 'accept')
    assert decisions(store) == [True, True, True]


def test_acceptance_without_a_replay_is_refused(store):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    before = store.detail('work-diary')
    with pytest.raises(ValueError, match='replay'):
        store.review(staged['id'], staged['revision'], 'accept')
    assert store.detail('work-diary')['revision'] == before['revision']


def test_stale_baseline_invalidates_the_replay(store):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    replay_proposal(store, staged['id'])
    # Another session changes the baseline between replay and acceptance.
    changed = procedure(triggers=['work diary', 'agenda'])
    changed['expected_revision'] = store.detail('work-diary')['revision']
    SkillStore(store.root).save(**changed)
    with pytest.raises(ValueError, match='Stale|stale'):
        store.review(staged['id'], staged['revision'], 'accept')


def test_instruction_body_changes_stay_behavior_unverified(store):
    payload = procedure(triggers=['work diary'])
    payload['expected_revision'] = store.detail('work-diary')['revision']
    payload['instructions'] = payload['instructions'] + ' Always confirm the timezone first.'
    staged = store.stage(payload, source='task:task-a',
                         evidence={'task': 'task-a', 'actions': [], 'fixtures': deepcopy(REQUESTS)})
    result = replay_proposal(store, staged['id'])
    assert result['verdict'] == 'behavior_unverified'
    with pytest.raises(ValueError, match='not eligible|Behavior'):
        store.review(staged['id'], staged['revision'], 'accept')


def test_identical_content_from_two_tasks_keeps_both_sources(store):
    first = stage_edit(store, ['work diary', 'meeting schedule'])
    payload = procedure(triggers=['work diary', 'meeting schedule'])
    payload['expected_revision'] = store.detail('work-diary')['revision']
    second = store.stage(payload, source='task:task-b',
                         evidence={'task': 'task-b', 'actions': [], 'fixtures': deepcopy(REQUESTS)})
    assert second['id'] == first['id']
    sources = store.proposal_sources(first['id'])
    assert sorted(s['task'] for s in sources) == ['task-a', 'task-b']
    # Retrying the same submission creates no duplicate source.
    store.stage(payload, source='task:task-b',
                evidence={'task': 'task-b', 'actions': [], 'fixtures': deepcopy(REQUESTS)})
    assert len(store.proposal_sources(first['id'])) == 2


def test_replay_is_deterministic_and_makes_no_external_requests(store, monkeypatch):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])

    def _no_network(*args, **kwargs):
        raise AssertionError('replay attempted a network request')
    import socket
    monkeypatch.setattr(socket, 'socket', _no_network)
    monkeypatch.setattr(socket, 'create_connection', _no_network)
    first = replay_proposal(store, staged['id'])
    second = replay_proposal(store, staged['id'])
    assert first['verdict'] == second['verdict'] == 'routing_verified_eligible'
    assert first['case_hash'] == second['case_hash']


def test_exception_in_the_matcher_yields_unverified(store, monkeypatch):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    import hanni.native.skill_replay as sr

    def boom(*args, **kwargs):
        raise RuntimeError('matcher exploded')
    monkeypatch.setattr(sr, 'selected_names', boom)
    assert replay_proposal(store, staged['id'])['verdict'] == 'unverified'


def test_fabricated_pass_flag_cannot_stage_a_self_verifying_proposal(store):
    payload = procedure(triggers=['work diary', 'meeting schedule'])
    payload['expected_revision'] = store.detail('work-diary')['revision']
    payload['verified'] = True  # model-supplied assertion must be rejected
    with pytest.raises(ValueError):
        store.stage(payload, source='task:task-a',
                    evidence={'task': 'task-a', 'actions': [], 'fixtures': deepcopy(REQUESTS)})


def test_rejected_proposal_cannot_be_smuggled_through_direct_save(store):
    staged = stage_edit(store, ['work diary', 'meeting schedule', 'meeting'])
    replay_proposal(store, staged['id'])
    store.review(staged['id'], staged['revision'], 'reject')
    smuggled = procedure(triggers=['work diary', 'meeting schedule', 'meeting'])
    smuggled['expected_revision'] = store.detail('work-diary')['revision']
    with pytest.raises(ValueError, match='rejected'):
        SkillStore(store.root).save(source='task:task-a', **smuggled)
    # Owner edits remain allowed.
    SkillStore(store.root).save(source='owner_edit:x', **smuggled)


def test_rollback_restores_previous_triggers_and_keeps_evidence(store):
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    replay_proposal(store, staged['id'])
    store.review(staged['id'], staged['revision'], 'accept')
    assert decisions(store) == [True, True, True]
    head = store.detail('work-diary')
    # history[0] is the current head; the original triggers live in history[1].
    previous = head['history'][1]['revision']
    store.rollback('work-diary', head['revision'], previous, source='owner_edit:rollback')
    assert decisions(store) == [True, False, True]
    actions = [event['action'] for event in store.journey() if event['name'] == 'work-diary']
    assert 'rolled_back' in actions
    with store._db() as db:
        assert db.execute('SELECT count(*) FROM skill_replays').fetchone()[0] >= 1
        assert db.execute('SELECT count(*) FROM proposal_sources').fetchone()[0] >= 1


def test_competing_skill_identity_is_checked(store, tmp_path, monkeypatch):
    other = procedure(name='agenda-planner', triggers=['meeting schedule'],
                      description='Plan meetings into free slots')
    other['instructions'] = 'Use the calendar write tools and confirm the receipt.'
    SkillStore(store.root).save(**other)
    staged = stage_edit(store, ['work diary', 'meeting schedule'])
    result = replay_proposal(store, staged['id'])
    # Selection identity, not rendered text: the target must be among the
    # named competitors that win the slot for the contested request.
    contested = [c for c in result['cases'] if c['request'] == 'Read my meeting schedule'][0]
    assert contested['status'] == 'fixed'
    assert 'work-diary' in contested['candidate_selected']
    assert 'agenda-planner' in contested['candidate_selected']
    assert result['verdict'] == 'routing_verified_eligible'


def test_skill_propose_binds_receipts_and_refuses_foreign_ones(tmp_path, monkeypatch):
    monkeypatch.setenv('HANNI_SKILLS_DIR', str(tmp_path / 'bundled'))
    from hanni.hermes.state import TaskStore
    from hanni.native.agent_tools import AgentTools, agent_tool_specs
    store = TaskStore(tmp_path / 'tasks.sqlite3')
    skills = SkillStore(tmp_path)
    skills.save(**procedure())
    task = store.submit('Read my meeting schedule',
                        {'origin': 'hanni', 'prompt': 'Read my meeting schedule', 'context': {}, 'windows_tools': []})
    tool_spec = {'name': 'local_search_files', 'target': 'local', 'hash': 'x',
                 'schema': {'type': 'function', 'function': {'name': 'local_search_files', 'description': 'd',
                  'parameters': {'type': 'object', 'properties': {}, 'required': []}}}, 'remote': {}}
    action = store.request_action(task['id'], 'c1', tool_spec, {'query': 'calendar'})
    store.settle(action['id'], 'dispatching')
    store.settle(action['id'], 'fulfilled', {'ok': True, 'data': 'found'})
    agent = AgentTools(store, store.get(task['id']), agent_tool_specs(), cancelled=lambda: False)
    payload = procedure(triggers=['work diary', 'meeting schedule'])
    payload['expected_revision'] = skills.detail('work-diary')['revision']
    fixtures = [{'request': case['request'], 'expect': case['expect']} for case in REQUESTS]
    bad = agent.execute('skill_propose', {**payload, 'evidence': {
        'actions': ['f' * 64], 'fixtures': fixtures}}, 'c9')
    assert bad['ok'] is False and 'fulfilled' in bad['message']
    good = agent.execute('skill_propose', {**payload, 'evidence': {
        'actions': [action['id']], 'fixtures': fixtures}}, 'c10')
    assert good['ok'] is True
    sources = skills.proposal_sources(good['data']['proposal_id'])
    assert sources[0]['task'] == task['id']
    assert sources[0]['actions'] == [action['id']]
    assert 'meeting schedule' in (sources[0]['request_excerpt'] or '')
