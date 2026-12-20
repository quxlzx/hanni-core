"""Dec-20 review item 3: the CI failure-summary step must never copy
arbitrary assertion text. This drives the repo script with synthetic
pytest.xml files and asserts zero marker occurrences."""
import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'ci_first_failure.py'
MARKER = 'DEMO_M' + 'ARKER_87'


def run(root, tmp_summary):
    env = {**os.environ, 'GITHUB_STEP_SUMMARY': str(tmp_summary)}
    done = subprocess.run([sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True, env=env)
    return done.stdout + done.stderr, tmp_summary.read_text() if tmp_summary.exists() else ''


def test_marker_in_name_and_message_never_reaches_output(tmp_path):
    evidence = tmp_path / 'attempt-1'
    evidence.mkdir()
    (evidence / 'pytest.xml').write_text(
        f'''<testsuites><testsuite tests="3" failures="2">
<testcase classname="tests.unit.test_demo" name="test_clean_pass"/>
<testcase classname="tests.unit.test_demo_{MARKER}" name="test_{MARKER}[param-{MARKER}]" file="tests/unit/test_demo.py">
<failure message="unexpected input {MARKER}" type="AssertionError">first line mentions {MARKER}
second line repeats {MARKER}</failure>
</testcase>
<testcase classname="tests.unit.test_demo" name="test_second_failure">
<failure message="another" type="AssertionError">also {MARKER}</failure>
</testcase>
</testsuite></testsuites>''', encoding='utf-8')
    summary = tmp_path / 'summary.md'
    summary.write_text('')
    stdout, summary_text = run(tmp_path, summary)
    for label, text in (('stdout', stdout), ('summary', summary_text)):
        assert MARKER not in text, (label, text)
    assert stdout.count('FIRST-FAILURE') == 1, stdout
    assert 'failure' in stdout and 'AssertionError' in stdout
    assert f'test{MARKER}'.lower() not in stdout.lower().replace('_', '')


def test_two_line_failure_emits_only_identifiers(tmp_path):
    evidence = tmp_path / 'attempt-1'
    evidence.mkdir()
    (evidence / 'pytest.xml').write_text(
        '<testsuites><testsuite tests="1">'
        '<testcase classname="tests.unit.test_two" name="test_stages" file="tests/unit/test_two.py">'
        '<failure message="line one\\nline two" type="RuntimeError">line one\nline two</failure>'
        '</testcase></testsuite></testsuites>', encoding='utf-8')
    summary = tmp_path / 'summary.md'
    summary.write_text('')
    stdout, summary_text = run(tmp_path, summary)
    assert 'line one' not in stdout and 'line two' not in stdout
    assert 'line one' not in summary_text
    assert 'FIRST-FAILURE: testtwo.teststages | failure | RuntimeError' in stdout


def test_error_category_and_missing_files(tmp_path):
    empty_summary = tmp_path / 'summary.md'
    empty_summary.write_text('')
    stdout, _ = run(tmp_path, empty_summary)
    assert stdout == ''
    evidence = tmp_path / 'attempt-1'
    evidence.mkdir()
    (evidence / 'pytest.xml').write_text(
        '<testsuites><testsuite tests="1"><testcase classname="tests.unit.test_err" name="test_boom">'
        '<error message="nope" type="CollectError">boom</error></testcase></testsuite></testsuites>',
        encoding='utf-8')
    summary = tmp_path / 'summary.md'
    summary.write_text('')
    stdout, _ = run(tmp_path, summary)
    assert '| error | CollectError' in stdout
