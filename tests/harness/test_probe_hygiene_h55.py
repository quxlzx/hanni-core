"""Dec-20 R6 item 2/3 · H55: probe infrastructure must be valid and
isolated. A sabotaged writer must be rejected (no vacuous zero-
violation pass), and the reader's artificial delay must never leak
into the test process."""
import importlib.util
import tempfile
import time
from pathlib import Path

from hanni.hermes.state import TaskStore

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'dec20r5_torn_read_probe.py'


def _load():
    # The module name must be re-importable: multiprocessing pickles
    # the writer function by module + qualname, and spawn children
    # re-import it from sys.path.
    scripts_dir = str(SCRIPT.parent)
    if scripts_dir not in __import__('sys').path:
        __import__('sys').path.insert(0, scripts_dir)
    import dec20r5_torn_read_probe as module
    return module


def test_broken_writer_is_rejected():
    module = _load()
    assert module.self_test() == 0


def test_repeated_runs_leave_class_methods_pristine():
    module = _load()
    before = TaskStore.pending_attempts
    for _ in range(2):
        with tempfile.TemporaryDirectory() as tmp:
            module.run_once(Path(tmp), 0.002)
    assert TaskStore.pending_attempts is before
    # Deadline/index controls rerun in the same process afterwards:
    # lookups must still be fast and coherent.
    with tempfile.TemporaryDirectory() as tmp:
        store = TaskStore(Path(tmp) / 'x.sqlite3')
        try:
            store.record_usage('t', 0, 1, tokens=5)
            store.mark_usage_pending('t', 0)
            started = time.perf_counter()
            for i in range(200):
                totals = store.usage_totals('t')
            elapsed = time.perf_counter() - started
            assert totals['tokens'] == 5 and totals['incomplete'] is True
            assert elapsed < 2.0, f'usage_totals degraded: {elapsed:.3f}s/200 reads'
        finally:
            store.close()
