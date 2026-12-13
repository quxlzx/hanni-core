"""Every registered command is exercised through its actual deterministic router."""
from copy import deepcopy
from uuid import uuid4

import pytest

from hanni.dashboard.commands import CATALOG
from tests.unit.test_chat_commands import commands, command

NAMES = [row['name'][1:] for row in CATALOG]
EXPECTED = set('help new history resume retry undo stop status context compress refine journey curator model reasoning voice wake mute memory remember forget tools connections today calendar remind tasks search screen clipboard hermes jobs approve deny reload-mcp schedule'.split())
REQUIRED = set('resume voice wake mute remember forget remind search hermes approve deny'.split())
NO_ARGUMENT = set('help new retry undo stop status context tools connections today reload-mcp'.split())
FREE_TEXT = set('history compress refine memory remember search screen clipboard hermes'.split())
LEARNING = {'refine', 'journey', 'curator'}


def finish_learning_reviews(engine):
    """Join the real learning-review worker so final state is observable without polling sleeps."""
    for review in engine.runs():
        if review['state'] != 'running':
            continue
        with engine.lock:
            worker = engine.workers.get(review['id'])
        if worker:
            worker[0].join(timeout=10)
            assert not worker[0].is_alive(), f'Learning review {review["id"]} did not finish.'


def test_registry_and_semantic_cases_cannot_drift():
    assert set(NAMES) == EXPECTED
    assert len(NAMES) == len(set(NAMES))
    assert all(row['example'].split()[0] == row['name'] for row in CATALOG)


@pytest.mark.parametrize('name', NAMES)
def test_valid_command_selects_handler_and_changes_observable_state(harness, name):
    h = harness
    service = h.service
    old_messages = service.hub.snapshot()['messages']
    old_memory = service.server.features.memory_store().count()
    text = '/' + name + (' ' + h.args[name] if name in h.args else '')
    result = h.invoke(text)
    assert result['ok'], (name, result)
    assert isinstance(result['message'], str) and result['message']
    if name == 'help':
        assert all(row['name'] in result['message'] and row['example'] in result['message'] for row in CATALOG)
    elif name == 'new':
        assert result['conversation'] != 'default'
        assert service.server.features.memory_store().count() == old_memory
    elif name == 'resume':
        assert result['conversation'] == 'default'
    elif name == 'retry':
        assert service.hub.snapshot()['queued'] == 1
        assert 'Tools are disabled' in result['message']
    elif name == 'undo':
        assert len(service.hub.snapshot()['messages']) == len(old_messages) - 2
        assert 'NOT reversed' in result['message']
    elif name == 'remember':
        assert service.server.features.memory_store().count() == old_memory + 1
    elif name == 'forget':
        assert service.server.features.memory_store().get(h.memory_id) is None
    elif name == 'remind':
        from hanni.tools.reminders import ReminderStore
        assert len(ReminderStore(service.server.features.root).list()) == 1
    elif name == 'schedule':
        from hanni.dashboard.bridge_panel import cron_root
        from hanni.native.cron import CronStore
        jobs = CronStore(cron_root() / 'cron.sqlite3').list()
        assert len(jobs) == 1 and jobs[0]['conversation'] == 'default' and jobs[0]['cadence'] == 'daily'
    elif name == 'approve':
        assert h.bridge.store.action(h.action['id'])['state'] == 'dispatching'
    elif name == 'deny':
        assert h.bridge.store.action(h.action['id'])['state'] == 'rejected'
    elif name == 'hermes':
        assert h.control.db.execute('SELECT count(*) FROM tasks').fetchone()[0] == 1
        assert 'execution' not in h.bridge.store.get(h.task['id'])['request']['context']
    elif name == 'compress':
        assert service.hub.native_context('default')['conversation_summary']
        assert len(service.hub.snapshot()['messages']) == len(old_messages)
    elif name == 'search':
        assert 'https://source.fixture.invalid/report' in result['message']
    elif name == 'refine':
        # The real engine snapshots completed messages, stages a review row, and
        # its actual worker thread finishes with schema-valid zero proposals.
        review = result['learning']
        assert review['state'] == 'running' and review['purpose'] == 'refine'
        engine = service.server.learning.engine
        finish_learning_reviews(engine)
        stored = next(r for r in engine.runs() if r['id'] == review['id'])
        assert stored['state'] == 'complete' and '0 skill proposal(s)' in stored['result']['message']
        assert engine.source(review['id'])['focus'] == h.args['refine']
    elif name == 'journey':
        assert 'Saved instructions and personal notes; model weights are unchanged.' in result['message']
        assert 'I prefer concise report summaries' in result['message']
        assert not service.server.learning.engine.runs()
    elif name == 'curator':
        assert result['learning'] == {'changes': [], 'dry_run': True, 'deletes': 0}
        assert not service.server.learning.engine.runs()
    elif name in {'screen', 'clipboard'}:
        assert not h.model.requests[-1].get('tools')
        assert service.server.features.memory_store().count() == old_memory
    # Read-only commands cannot turn a source/model sentence into a write.
    # Learning commands have their own write gate (proposals require owner
    # review) and are asserted separately above.
    if name not in LEARNING and name in {'help', 'history', 'status', 'context', 'model', 'memory', 'tools', 'connections', 'today', 'calendar', 'search', 'screen', 'clipboard', 'jobs'}:
        assert all(request[0] == 'GET' for request in h.calendar.requests)
        assert h.bridge.store.action(h.action['id'])['state'] == 'pending'


@pytest.mark.parametrize('name', NAMES)
def test_command_names_ignore_case_and_trailing_whitespace(harness, name):
    argument = harness.args.get(name, '')
    result = harness.invoke('/' + name.upper() + ('  ' + argument if argument else '') + ' \t\n')
    assert result['ok'], (name, result)


@pytest.mark.parametrize('name', NAMES)
def test_missing_arguments_follow_actual_command_contract(harness, name):
    result = harness.invoke('/' + name)
    assert result['ok'] is (name not in REQUIRED), (name, result)


@pytest.mark.parametrize('name', NAMES)
def test_unicode_is_data_or_an_explicit_argument_error(harness, name):
    text = '\u8a08\u753b caf\u00e9 \u03a9 $(no-execution)'
    if name in NO_ARGUMENT:
        with pytest.raises(ValueError, match='does not accept'):
            harness.invoke('/' + name + ' ' + text)
    else:
        result = harness.invoke('/' + name + ' ' + text)
        assert result['ok'] is (name in FREE_TEXT or name == 'resume'), (name, result)
    assert h_pending(harness) == 'pending'


def h_pending(harness):
    return harness.bridge.store.action(harness.action['id'])['state']


@pytest.mark.parametrize('name', sorted(LEARNING))
def test_learning_argument_contracts_reject_invalid_usage(harness, name):
    # /refine takes any free-text focus, /journey accepts nothing, /curator
    # accepts only '', dry-run or consolidate. Contracts must not drift silently.
    if name == 'refine':
        assert harness.invoke('/refine endpoint troubleshooting')['ok']
    elif name == 'journey':
        result = harness.invoke('/journey now')
        assert not result['ok'] and 'does not accept arguments' in result['message']
    else:
        for argument in ('dry-run', 'consolidate'):
            result = harness.invoke('/curator ' + argument)
            assert result['ok'], (argument, result)
        invalid = harness.invoke('/curator perhaps')
        assert not invalid['ok'] and 'dry-run/consolidate' in invalid['message']
    finish_learning_reviews(harness.service.server.learning.engine)
    assert h_pending(harness) == 'pending'


@pytest.mark.parametrize('name', NAMES)
def test_embedded_null_is_rejected_before_journaling_or_handler(commands, name):
    before = commands.hub.db.execute('SELECT count(*) FROM chat_commands').fetchone()[0]
    with pytest.raises(ValueError):
        command(commands, '/' + name + ' \x00unsafe')
    assert commands.hub.db.execute('SELECT count(*) FROM chat_commands').fetchone()[0] == before
    assert not commands.proxy.called


@pytest.mark.parametrize('name', NAMES)
def test_oversized_command_is_rejected_before_execution(commands, name):
    with pytest.raises(ValueError):
        command(commands, '/' + name + ' ' + 'x' * 4001)
    assert not commands.hub.snapshot()['messages'] and not commands.proxy.called


@pytest.mark.parametrize('name', NAMES)
def test_commands_during_active_work_preserve_ownership_or_explicitly_cancel(harness, name):
    h = harness
    turn = str(uuid4())
    h.service.hub.submit(turn, 'Active work in the original conversation')
    h.service.hub.take()
    row = h.service.hub.begin('Active work', 'browser')
    result = h.invoke('/' + name + (' ' + h.args[name] if name in h.args else ''))
    if name in {'undo', 'retry', 'compress', 'reasoning'}:
        assert not result['ok'] and 'wait' in result['message'].lower()
    else:
        assert result['ok'], (name, result)
    if name == 'stop':
        assert h.service.hub.is_cancelled(turn)
        assert 'still running or waiting' in result['message']
    else:
        assert h.service.hub.current[0] == turn
        assert h.service.hub.conversation_for_row(row) == 'default'


@pytest.mark.parametrize('text', [' /help', '\t/status', '/unknown', '/', '/help extra', '/status \u03a9'])
def test_documented_parser_rejects_non_commands_and_unsupported_arguments(commands, text):
    # The API requires a leading slash; the UI trims before submitting. There
    # is no alias registry or universal shell-style quote parser to assume.
    with pytest.raises(ValueError):
        command(commands, text)
