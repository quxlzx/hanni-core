"""Dec-20 review · H53: the usage ledger must be indexed by task.

A 50,000-row ledger across 25,000 tasks turned every lookup into a
full scan (median ~3 ms, p95 ~7.5 ms in review). Startup must create
CREATE INDEX IF NOT EXISTS usage_task ON usage(task) — including for
databases created by older versions — and lookups must be an order of
magnitude faster than the unindexed control on identical data."""
import json
import sqlite3
import statistics
import time

from hanni.hermes.state import TaskStore


def _seed(path, rows=50000, tasks=25000):
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE IF NOT EXISTS usage(id TEXT PRIMARY KEY, task TEXT, payload TEXT)')
    conn.executemany('INSERT INTO usage VALUES(?,?,?)',
                     [(f'id{i}', f'task{i % tasks}',
                       json.dumps({'tokens': 1, 'unknown': False, 'actions': []}))
                      for i in range(rows)])
    conn.commit()
    conn.close()


def _bench(store, tasks=25000, reads=101):
    lat = []
    for i in range(reads):
        started = time.perf_counter()
        totals = store.usage_totals(f'task{i % tasks}')
        lat.append(time.perf_counter() - started)
        assert totals['tokens'] == 2, totals  # identical totals indexed and not
    lat.sort()
    return statistics.median(lat), lat[int(0.95 * len(lat))]


def test_h53_task_index_used_and_fast(tmp_path):
    fresh = tmp_path / 'fresh.sqlite3'
    _seed(fresh)
    store = TaskStore(fresh)
    plan = [row[3] or '' for row in store.db.execute(
        'EXPLAIN QUERY PLAN SELECT payload FROM usage WHERE task=?', ('task7',))]
    assert any('usage_task' in step for step in plan), plan
    indexed = _bench(store)
    # Same data, index dropped: the control.
    store.db.execute('DROP INDEX usage_task')
    unindexed = _bench(store)
    assert indexed[1] < unindexed[1] * 0.1, (indexed, unindexed)
    store.close()


def test_h53_index_added_on_startup_for_existing_db(tmp_path):
    legacy = tmp_path / 'legacy.sqlite3'
    conn = sqlite3.connect(legacy)
    conn.execute('CREATE TABLE usage(id TEXT PRIMARY KEY, task TEXT, payload TEXT)')
    conn.execute("INSERT INTO usage VALUES('a','t1','{\"tokens\": 5}')")
    conn.commit()
    conn.close()
    store = TaskStore(legacy)  # startup must create the index in place
    plan = [row[3] or '' for row in store.db.execute(
        'EXPLAIN QUERY PLAN SELECT payload FROM usage WHERE task=?', ('t1',))]
    assert any('usage_task' in step for step in plan), plan
    assert store.usage_totals('t1')['tokens'] == 5
    store.close()
