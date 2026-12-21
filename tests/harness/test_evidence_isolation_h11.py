"""H11: a failed harness launch must not inherit an earlier attempt's evidence.

Demonstrates finding H11 of the 2026-12-15 harness review: the summary
published JUnit counts and coverage from stale files when the test process
never produced new ones. Must fail at baseline 2e93b1ddf41d551823f53812756724fdb7692515.
"""
import importlib.util
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

STALE_JUNIT = ('<testsuites><testsuite name="stale" tests="1" errors="0" failures="0" skipped="0">'
               '<testcase classname="old" name="old_passed"/></testsuite></testsuites>')


def _load_harness_module():
    spec = importlib.util.spec_from_file_location('assistant_harness_under_test',
                                                  ROOT / 'scripts' / 'test_assistant_harness.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_h11_failed_launch_reports_evidence_unavailable_and_keeps_exit_code(tmp_path, monkeypatch, capsys):
    harness = _load_harness_module()
    output = tmp_path / 'harness-output'
    # Seed the output folder with a prior green run's evidence, exactly as the
    # review reproduction did.
    output.mkdir(parents=True)
    (output / 'pytest.xml').write_text(STALE_JUNIT, encoding='utf-8')
    (output / 'coverage.json').write_text(json.dumps({'totals': {'percent_covered': 99.0}}), encoding='utf-8')

    class DeadProcess:
        returncode = 4  # pytest usage error: dies before writing any evidence

    monkeypatch.setattr(harness.subprocess, 'run', lambda *args, **kwargs: DeadProcess())

    code = harness.main(['--layer', 'smoke', '--output', str(output)])
    capsys.readouterr()

    summary = json.loads((output / 'summary.json').read_text(encoding='utf-8'))

    # The launch failed before producing evidence...
    assert code == 1
    assert any(row['exit_code'] == 4 for row in summary['commands'])
    # ...so this attempt must not claim the stale run's results.
    assert summary['tests'] is None, summary['tests']
    assert summary['coverage_measured'] is False
    assert summary['artifacts'] == []
    # Older evidence survives untouched but separate, in the original folder.
    assert STALE_JUNIT in (output / 'pytest.xml').read_text(encoding='utf-8')


def test_h11_each_attempt_gets_its_own_directory(tmp_path, monkeypatch, capsys):
    harness = _load_harness_module()
    output = tmp_path / 'out'

    class GreenProcess:
        returncode = 0

    monkeypatch.setattr(harness.subprocess, 'run', lambda *args, **kwargs: GreenProcess())
    capsys.readouterr()
    harness.main(['--layer', 'smoke', '--output', str(output)])
    harness.main(['--layer', 'smoke', '--output', str(output)])
    capsys.readouterr()
    attempts = sorted(p.name for p in output.glob('attempt-*'))
    assert len(attempts) >= 2
    for name in attempts:
        assert (output / name / 'summary.json').exists()
        assert (output / name / 'commands.json').exists()
