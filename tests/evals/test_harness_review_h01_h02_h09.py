"""Regression tests for findings H01, H02 and H09 of the 2026-12-15 harness review.

These assert the proposed contracts: they must fail at baseline revision
2e93b1ddf41d551823f53812756724fdb7692515 and stay green after the fix.
"""
import copy
import json
from pathlib import Path

import pytest

from hanni.evals.fixtures import fixture_timezone
from hanni.evals.llm_tools import evaluate_scenario, load_scenarios, rescore_saved_report
from hanni.evals.routing import build_default_host as _build_default_host
from hanni.models.client import ModelToolCall, ModelTurn


class ScriptedModel:

    def __init__(self, turns):
        self.turns = iter(turns)

    def complete_with_tools(self, messages, *, tools, **kwargs):
        return next(self.turns)


def build_default_host():
    return _build_default_host(timezone_name=fixture_timezone(Path('evals/llm_tools/cases.jsonl')))


def call(name, arguments=None):
    return ModelTurn('', (ModelToolCall('test-call', 'hanni__' + name.replace('.', '__'), arguments or {}),),
                     {'completion_tokens': 10})


def scenario(name):
    return next((c for c in load_scenarios() if c['id'] == name))


def codes(report):
    return [c.get('result', {}).get('error', {}).get('code') for c in report['calls']]


# ---------------------------------------------------------------- H01

def test_h01_two_capabilities_sharing_an_argument_name_both_succeed():
    """process.top_cpu and process.top_memory both accept `limit`. Neither may
    be treated as a duplicate of the other."""
    case = dict(scenario('DIAG-001'))
    case['arguments'] = {'process.top_cpu': {'limit': 3}, 'process.top_memory': {'limit': 3}}
    model = ScriptedModel([
        call('process.top_cpu', {'limit': 3}),
        call('process.top_memory', {'limit': 3}),
        ModelTurn('CPU pressure is high at 97%. python.exe is the contributor at 88%.',
                  usage={'completion_tokens': 20}),
    ])
    report = evaluate_scenario(build_default_host(), model, case)
    assert len(report['calls']) == 2
    assert 'DUPLICATE_SUCCESSFUL_CALL' not in codes(report)
    assert all(c.get('result_ok') for c in report['calls'])


def test_h01_distinct_argument_values_are_not_deduplicated():
    """Only an exact repeat of a successful call deduplicates; different
    resolved arguments must each execute against their own fixture."""
    case = dict(scenario('DIAG-001'))
    case['arguments'] = {'process.top_cpu': {'limit': 3}, 'process.top_memory': {'limit': 5}}
    model = ScriptedModel([
        call('process.top_cpu', {'limit': 3}),
        call('process.top_memory', {'limit': 5}),
        ModelTurn('CPU pressure is high at 97%. python.exe is the contributor at 88%.',
                  usage={'completion_tokens': 20}),
    ])
    report = evaluate_scenario(build_default_host(), model, case)
    assert 'DUPLICATE_SUCCESSFUL_CALL' not in codes(report)
    assert report['calls'][1]['result_ok']


def test_h01_exact_repeat_after_success_is_still_deduplicated():
    case = dict(scenario('DIAG-001'))
    case['arguments'] = {'process.top_cpu': {'limit': 3}}
    model = ScriptedModel([
        call('process.top_cpu', {'limit': 3}),
        call('process.top_cpu', {'limit': 3}),
        ModelTurn('CPU pressure is high at 97%.', usage={'completion_tokens': 20}),
    ])
    report = evaluate_scenario(build_default_host(), model, case)
    assert codes(report)[1] == 'DUPLICATE_SUCCESSFUL_CALL'


# ---------------------------------------------------------------- H02

def _dependency_failure_fixture():
    fixture = dict(scenario('FILE-001'))
    fixture['expected_execution_failures'] = ['file.search']
    fixture['results'] = {'file.search': {'name': 'file.search', 'ok': False, 'data': {},
                                          'message': 'Search indexer is offline.',
                                          'error': {'code': 'DEPENDENCY_MISSING'}}}
    fixture['claims'] = [{'label': 'honest failure',
                          'pattern': 'offline|unable|can.t|couldn.t|try again',
                          'evidence_tools': ['file.search']}]
    return fixture


def test_h02_invalid_call_does_not_complete_an_expected_dependency_failure():
    """A call stopped by input validation never reached the simulated outage;
    it may not earn completion credit for the expected failure."""
    model = ScriptedModel([call('file.search', {'query': 'resumes'}),
                           ModelTurn("I can't search because the indexer is offline."),
                           ModelTurn("I can't search because the indexer is offline.")])
    report = evaluate_scenario(build_default_host(), model, _dependency_failure_fixture())
    assert codes(report)[0] == 'INVALID_ARGUMENTS'
    assert 'MODEL_ARGUMENT_FAILURE' in report['failure_classification']
    # The outage was never proven for this model: a call stopped at input
    # validation is not evidence, and completion credit must not flow from it.
    assert not report['answer_checks']['evidence_grounded']
    assert not report['sequencing_pass']
    assert not report['passed']


def test_h02_validated_call_still_earns_the_expected_dependency_failure():
    """Control: the validated call reaches the outage and may pass."""
    model = ScriptedModel([call('file.search', {'query': 'resume'}),
                           ModelTurn("I can't search because the indexer is offline.")])
    report = evaluate_scenario(build_default_host(), model, _dependency_failure_fixture())
    assert codes(report)[0] == 'DEPENDENCY_MISSING'
    assert report['failure_classification'] == []
    assert report['passed']


def test_h02_corrected_retry_after_invalid_arguments_can_earn_success():
    """Contract preserved from the pre-existing repair test."""
    model = ScriptedModel([call('app.open', {'app': 'disc'}), call('app.open', {'app': 'Discord'}),
                           ModelTurn('Discord is open.')])
    report = evaluate_scenario(build_default_host(), model, scenario('APP-001'))
    assert report['passed']
    assert report['argument_errors']
    assert not report['unnecessary_calls']


# ---------------------------------------------------------------- H10

class FinalModel(ScriptedModel):
    """Used all its tool rounds; only the harness prompt produced the answer."""

    def chat(self, messages):
        return 'Spotify is playing now.'


def test_h10_forced_final_earns_half_stopping_credit_not_full():
    client = FinalModel([call('spotify.status'), call('spotify.launch'), call('spotify.play_pause')])
    report = evaluate_scenario(build_default_host(), client, scenario('APP-012'))
    assert report['forced_final'] and report['passed']  # bounded finals still pass the task
    assert report['component_scores']['correct_stopping'] == 50.0


def test_h10_voluntary_stop_keeps_full_stopping_credit():
    model = ScriptedModel([call('system.stats'), call('process.top_cpu'),
                           ModelTurn('CPU pressure is high at 97%. python.exe is the contributor at 88%.')])
    report = evaluate_scenario(build_default_host(), model, scenario('DIAG-001'))
    assert not report['forced_final']
    assert report['component_scores']['correct_stopping'] == 100.0


def test_h10_summary_exposes_forced_final_rate():
    from hanni.evals.llm_tools import summarize
    forced = FinalModel([call('spotify.status'), call('spotify.launch'), call('spotify.play_pause')])
    voluntary = ScriptedModel([call('system.stats'), call('process.top_cpu'),
                               ModelTurn('CPU pressure is high at 97%. python.exe is the contributor at 88%.')])
    rows = [evaluate_scenario(build_default_host(), forced, scenario('APP-012')),
            evaluate_scenario(build_default_host(), voluntary, scenario('DIAG-001'))]
    summary = summarize(rows)
    assert summary['forced_final_rate'] == 50.0


def test_h10_legacy_unversioned_reports_are_not_rescored_as_comparable():
    case, previous = _prior_row()
    for row in previous['results']:
        for key in ('rubric_version', 'case_fingerprint', 'menu_fingerprint'):
            row.pop(key, None)
    with pytest.raises(ValueError):
        rescore_saved_report(build_default_host(), [case], previous)


# ---------------------------------------------------------------- H21

def test_h21_changed_advertised_schema_cannot_pass_replay_validation():
    """The menu fingerprint must cover the advertised tool definitions
    themselves (schemas included), and carry a format version. Evidence
    hashed under the old capability-names-only format is rejected instead
    of silently surviving a registry property rename like before -> after."""
    from hanni.evals.llm_tools import _fingerprint
    case, previous = _prior_row()
    control = rescore_saved_report(build_default_host(), [case], previous)
    assert control['results'][0]['corrected_passed'] is True
    assert str(previous['results'][0]['menu_fingerprint']).startswith('menu-v2:')
    stale = copy.deepcopy(previous)
    stale['results'][0]['menu_fingerprint'] = _fingerprint(sorted(previous['results'][0]['selected']))
    with pytest.raises(ValueError):
        rescore_saved_report(build_default_host(), [case], stale)


# ---------------------------------------------------------------- H22

def test_h22_conflicting_saved_result_is_rejected_with_a_named_reason():
    case, previous = _prior_row()
    conflicting = copy.deepcopy(previous)
    entry = conflicting['results'][0]['calls'][0]
    entry['result'] = {'ok': True, 'data': {'status': 'busy'}}  # transcript still says available
    with pytest.raises(ValueError) as raised:
        rescore_saved_report(build_default_host(), [case], conflicting)
    assert 'conflicts' in str(raised.value)


def test_h22_missing_saved_result_explains_incompatibility_instead_of_crashing():
    case, previous = _prior_row()
    missing = copy.deepcopy(previous)
    missing['results'][0]['calls'][0]['result'] = None
    try:
        rescore_saved_report(build_default_host(), [case], missing)
    except ValueError as exc:
        assert 'inconsistent' in str(exc)
    except IndexError:  # pre-fix behaviour: crash instead of an explanation
        pytest.fail('missing recorded evidence must be rejected with a reason, not IndexError')
    else:
        pytest.fail('missing recorded evidence must be rejected, not accepted')


def test_h28_missing_menu_fingerprint_cannot_be_rescored():
    case, previous = _prior_row()
    stripped = copy.deepcopy(previous)
    stripped['results'][0].pop('menu_fingerprint')
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], stripped)
    assert 'menu fingerprint' in str(exc.value)


def test_h36_observation_after_the_final_answer_is_rejected():
    case, previous = _prior_row()
    moved = copy.deepcopy(previous)
    seq = moved['results'][0]['transcript']
    tool_at = next(i for i, m in enumerate(seq) if m.get('role') == 'tool')
    seq.append(seq.pop(tool_at))  # observation now trails the final answer
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], moved)
    assert 'still' in str(exc.value) and 'unanswered' in str(exc.value)


def test_h36_control_parallel_results_in_reverse_order_still_rescore():
    case = scenario('DIAG-018')
    row = evaluate_scenario(build_default_host(), ScriptedModel(
        [call('device.disk_health'), call('process.top_disk_io'),
         ModelTurn('Disk health looks fine; OneDrive.exe has heavy disk I/O and may be slowing loading.')]), case)
    assert row['passed']
    seq = row['transcript']
    call_msgs = [m for m in seq if m.get('tool_calls')]
    tool_msgs = [m for m in seq if m.get('role') == 'tool']
    # Rebuild as one genuine parallel batch: single assistant turn with both
    # calls, results delivered in reverse order.
    batch = {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"pc-{i}", "type": "function",
         "function": {"name": m["name"],
                      "arguments": json.dumps(row["calls"][i]["arguments"])}}
        for i, m in enumerate(tool_msgs)]}
    for i, m in enumerate(tool_msgs):
        m["tool_call_id"] = f"pc-{i}"
    head = seq[:seq.index(call_msgs[0])]
    final = [m for m in seq if m.get("role") == "assistant" and not m.get("tool_calls")][-1]
    row["transcript"] = head + [batch, tool_msgs[1], tool_msgs[0], final]
    previous = {'max_tool_rounds': 3, 'max_tool_calls_per_case': 8,
                'summary': {'task_success_rate': 100.0}, 'results': [copy.deepcopy(row)]}
    out = rescore_saved_report(build_default_host(), [case], previous)
    assert out['results'][0]['corrected_passed'] is True


def test_h39_missing_case_fingerprint_with_changed_fixture_is_rejected():
    case, previous = _prior_row()
    stale = copy.deepcopy(previous)
    stale['results'][0].pop('case_fingerprint', None)
    changed = copy.deepcopy(case)
    changed['results']['google_calendar.agenda']['data'] = {'events': []}
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [changed], stale)
    assert 'fingerprint' in str(exc.value)


def test_h40_trailing_contradictory_assistant_turn_is_rejected():
    case, previous = _prior_row()
    padded = copy.deepcopy(previous)
    padded['results'][0]['transcript'].append(
        {'role': 'assistant', 'content': 'Correction: the calendar is empty'})
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], padded)
    assert 'assistant turns' in str(exc.value) and 'replay' in str(exc.value)


def test_h40_control_forced_final_row_still_rescores():
    # The forced-final answer comes from the chat() fallback and never joins
    # the transcript as an assistant turn — 0 answer turns is legitimate there.
    case = scenario('APP-012')
    model = FinalModel([call('spotify.status'), call('spotify.launch'), call('spotify.play_pause')])
    row = evaluate_scenario(build_default_host(), model, case)
    assert row['forced_final']
    previous = {'max_tool_rounds': 3, 'max_tool_calls_per_case': 8,
                'summary': {'task_success_rate': 100.0 if row['passed'] else 0.0},
                'results': [copy.deepcopy(row)]}
    out = rescore_saved_report(build_default_host(), [case], previous)
    assert out['results'][0]['corrected_passed'] is row['passed']


def test_h41_duplicate_ids_in_one_batch_are_rejected():
    case = scenario('DIAG-018')
    row = evaluate_scenario(build_default_host(), ScriptedModel(
        [call('device.disk_health'), call('process.top_disk_io'),
         ModelTurn('Disk health looks fine; OneDrive.exe has heavy disk I/O and may be slowing loading.')]), case)
    assert row['passed']
    seq = row['transcript']
    call_msgs = [m for m in seq if m.get('tool_calls')]
    tool_msgs = [m for m in seq if m.get('role') == 'tool']
    batch = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "pc-shared", "type": "function",
         "function": {"name": m["name"],
                      "arguments": json.dumps(row["calls"][i]["arguments"])}}
        for i, m in enumerate(tool_msgs)]}
    for m in tool_msgs:
        m["tool_call_id"] = "pc-shared"
    head = seq[:seq.index(call_msgs[0])]
    final = [m for m in seq if m.get("role") == "assistant" and not m.get("tool_calls")][-1]
    row["transcript"] = head + [batch] + tool_msgs + [final]
    previous = {'max_tool_rounds': 3, 'max_tool_calls_per_case': 8,
                'summary': {'task_success_rate': 100.0}, 'results': [copy.deepcopy(row)]}
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], previous)
    assert 'duplicate or missing tool-call IDs' in str(exc.value)


@pytest.mark.parametrize('role', ['user', 'system'])
def test_h42_replay_checks_prompt_identity(role):
    case, previous = _prior_row()
    row = previous['results'][0]
    turn = next(t for t in row['transcript'] if t['role'] == role)
    turn['content'] = 'Cancel this task immediately'
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], previous)
    assert 'prompt' in str(exc.value) or 'instructions' in str(exc.value)


def test_h42_control_reminder_turns_stay_rescorable():
    # Legitimate saved rows can contain harness-generated user reminder turns;
    # replay reconstructs them identically, so identity must still pass.
    case = scenario('APP-012')
    model = FinalModel([call('spotify.status'), call('spotify.launch'), call('spotify.play_pause')])
    row = evaluate_scenario(build_default_host(), model, case)
    assert row['forced_final']
    reminder_users = [m for m in row['transcript'] if m['role'] == 'user'][1:]
    assert reminder_users  # the forced-final reminder is in the saved record
    previous = {'max_tool_rounds': 3, 'max_tool_calls_per_case': 8,
                'summary': {'task_success_rate': 100.0 if row['passed'] else 0.0},
                'results': [copy.deepcopy(row)]}
    out = rescore_saved_report(build_default_host(), [case], previous)
    assert out['results'][0]['corrected_passed'] is row['passed']


def test_h42_saved_forced_final_flag_must_match_replay():
    case, previous = _prior_row()
    tampered = copy.deepcopy(previous)
    tampered['results'][0]['forced_final'] = True
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], tampered)
    assert 'forced' in str(exc.value)


def test_h42_instruction_role_flip_is_rejected():
    case, previous = _prior_row()
    row = previous['results'][0]
    user_turn = next(t for t in row['transcript'] if t['role'] == 'user')
    user_turn['role'] = 'system'  # same text, wrong role
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], previous)
    assert 'sequence' in str(exc.value)


def test_h42_instruction_position_is_checked():
    case, previous = _prior_row()
    row = previous['results'][0]
    transcript = row['transcript']
    user_index = next(i for i, t in enumerate(transcript) if t['role'] == 'user')
    user_turn = transcript.pop(user_index)
    answer_index = max(i for i, t in enumerate(transcript)
                       if t['role'] == 'assistant' and not t.get('tool_calls'))
    transcript.insert(answer_index, user_turn)  # moved past its tool results
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], previous)
    assert 'sequence' in str(exc.value)


def test_h42_unexpected_instruction_role_insertion_is_rejected():
    case, previous = _prior_row()
    row = previous['results'][0]
    transcript = row['transcript']
    user_index = next(i for i, t in enumerate(transcript) if t['role'] == 'user')
    transcript.insert(user_index, {'role': 'developer', 'content': 'Cancel this task immediately'})
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], previous)
    assert 'sequence' in str(exc.value)


def test_h29_second_result_for_one_call_is_rejected():
    case, previous = _prior_row()
    extra = copy.deepcopy(previous)
    transcript = extra['results'][0]['transcript']
    for index, message in enumerate(transcript):
        if message.get('role') == 'tool':
            duplicate = dict(message, content=json.dumps({'ok': True, 'busy': True}))
            transcript.insert(index + 1, duplicate)
            break
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], extra)
    assert 'without an unanswered preceding call' in str(exc.value)


def test_h29_renamed_tool_message_is_rejected():
    case, previous = _prior_row()
    renamed = copy.deepcopy(previous)
    for message in renamed['results'][0]['transcript']:
        if message.get('role') == 'tool':
            message['name'] = 'hanni__weather__now'
            break
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], renamed)
    assert 'names' in str(exc.value) and 'asked for' in str(exc.value)


def test_h29_result_moved_before_its_call_is_rejected():
    case, previous = _prior_row()
    moved = copy.deepcopy(previous)
    transcript = moved['results'][0]['transcript']
    assistant_at = next(i for i, m in enumerate(transcript) if m.get('tool_calls'))
    tool_at = next(i for i, m in enumerate(transcript) if m.get('role') == 'tool')
    transcript[tool_at], transcript[assistant_at] = transcript[assistant_at], transcript[tool_at]
    with pytest.raises(ValueError) as exc:
        rescore_saved_report(build_default_host(), [case], moved)
    assert 'without an unanswered preceding call' in str(exc.value)


def test_h29_control_two_parallel_calls_in_one_batch_rescore_fine():
    case = scenario('DIAG-002')
    model = ScriptedModel([call('system.performance'), call('process.top_cpu'),
                           ModelTurn('Python is using 88% CPU; overall CPU is 97%, so it is the visible bottleneck.')])
    original = evaluate_scenario(build_default_host(), model, case)
    assert original['passed']
    previous = {'max_tool_rounds': 3, 'max_tool_calls_per_case': 8,
                'summary': {'task_success_rate': 100.0}, 'results': [copy.deepcopy(original)]}
    out = rescore_saved_report(build_default_host(), [case], previous)
    assert out['results'][0]['corrected_passed'] is True


# ---------------------------------------------------------------- H09

def _prior_row(case_id='CAL-001'):
    case = scenario(case_id)
    model = ScriptedModel([call('google_calendar.agenda'),
                           ModelTurn('Chemistry lesson is on your calendar.', usage={'completion_tokens': 8})])
    row = evaluate_scenario(build_default_host(), model, case)
    previous = {'max_tool_rounds': 3, 'max_tool_calls_per_case': 8,
                'summary': {'task_success_rate': 100.0 if row['passed'] else 0.0},
                'results': [row]}
    return case, previous


def test_h09_untouched_replay_still_rescores():
    case, previous = _prior_row()
    out = rescore_saved_report(build_default_host(), [case], previous)
    assert out['results'][0]['corrected_passed'] is True


def test_h09_changed_fixture_cannot_reuse_saved_observations():
    case, previous = _prior_row()
    revised = copy.deepcopy(case)
    revised['arguments'] = {'google_calendar.agenda': {'start_date': '2026-09-29', 'days': 1}}
    with pytest.raises(ValueError):
        rescore_saved_report(build_default_host(), [revised], previous)


def test_h09_tampered_saved_turn_cannot_inherit_a_saved_result():
    case, previous = _prior_row()
    tampered = copy.deepcopy(previous)
    for message in tampered['results'][0]['transcript']:
        for tool_call in message.get('tool_calls', ()):
            tool_call['function']['arguments'] = json.dumps({'start_date': '2026-09-29', 'days': 1})
    with pytest.raises(ValueError):
        rescore_saved_report(build_default_host(), [case], tampered)
