"""Dec-20 R5 item 1: torn-read frequency probe.

The parent creates the store, sets the pending marker and writes the
first cost row synchronously — from then on the task has provably
started. A writer process appends the remaining rows one at a time on
its own connection, then clears the marker and touches the done file.
A reader thread polls usage_totals in a tight loop. Invariant: once
started, any observation with incomplete=False must show the complete
total; a partial subtotal seen as final (with the done file absent) is
a torn read. Exit nonzero if any violations occurred.
"""
import multiprocessing as mp
import sys
import tempfile
import threading
import time
from pathlib import Path

ROWS = 20
TOKENS = 10  # per row; complete total = 200


def writer(db: Path, done: Path, pace: float, broken: bool = False):
    import hanni.hermes.state as st
    if broken:
        # Self-test leg: die before writing so the parent must reject
        # the run instead of accepting a vacuous zero-violation pass.
        # An argument, not an env var: forkserver children inherit the
        # environment frozen at forkserver start-up.
        raise SystemExit(23)
    store = st.TaskStore(db)
    try:
        for i in range(2, ROWS + 1):
            store.record_usage('load-task', 0, i, tokens=TOKENS)
            time.sleep(pace)
        store.clear_usage_pending('load-task')
        done.write_text('done', encoding='utf-8')
    except Exception as exc:
        print(f'WRITER-FAILED: {exc}', flush=True)
        raise SystemExit(23)  # distinct nonzero: the parent must reject
    finally:
        store.close()


def reader(db: Path, done: Path, stop, box):
    import hanni.hermes.state as st
    # Reviewer's reproduction widens the read window deliberately: a
    # pause between the row SELECT and the marker SELECT. Without an
    # atomic snapshot, a writer committing in that pause yields a torn
    # (partial, final) pair; with a snapshot the pause changes nothing.
    # 5ms deliberately exceeds the writer's 2ms inter-row pace so a
    # read can straddle the final-row→clear commits. On unfixed code
    # this reproduces the torn pair (measured 27 tears in 30 cycles at
    # 2d1190e); on the snapshot implementation the pause is inert.
    window_ms = float(__import__('os').environ.get('TEAR_WINDOW_MS', '5'))
    patch_applied = False
    if window_ms:
        # H55: the artificial delay must be isolated — restore the
        # class method when the reader finishes so repeated in-process
        # runs never accumulate delays onto other tests.
        real_pending = st.TaskStore.pending_attempts

        def slow_pending(self, task_id):
            time.sleep(window_ms / 1000.0)
            return real_pending(self, task_id)
        st.TaskStore.pending_attempts = slow_pending
        patch_applied = True
    store = st.TaskStore(db)
    violations = 0
    observations = 0
    try:
        while not stop.is_set():
            seen = store.usage_totals('load-task')
            observations += 1
            started = seen['requests'] > 0 or seen['pending_attempts']
            # Given the task provably started, a final-marked read can
            # only be coherent if every row landed: the writer clears
            # the marker strictly after committing all rows. So a
            # subtotal marked final is torn, whatever the done file says.
            if started and seen['incomplete'] is False and seen['tokens'] != ROWS * TOKENS:
                violations += 1
                print(f'TORN-READ: {seen}', flush=True)
    finally:
        store.close()
        if patch_applied:
            st.TaskStore.pending_attempts = real_pending
        box.put((observations, violations))


def run_once(tmp: Path, pace: float, broken: bool = False) -> tuple:
    db = tmp / 'load.sqlite3'
    done = tmp / 'done'
    import hanni.hermes.state as st
    seed = st.TaskStore(db)
    seed.mark_usage_pending('load-task', 0)
    seed.record_usage('load-task', 0, 1, tokens=TOKENS)
    seed.close()

    stop = mp.Event()
    box = mp.Queue()
    w = mp.Process(target=writer, args=(db, done, pace, broken))
    r = threading.Thread(target=reader, args=(db, done, stop, box))
    w.start()
    r.start()
    w.join(timeout=120)
    stop.set()
    r.join(timeout=30)
    # H55: a run only counts if every participant behaved. A failed,
    # stalled or silent writer/reader must fail the probe even when the
    # reader caught no inconsistency — vacuous passes are the failure
    # mode this guards.
    if w.is_alive():
        w.kill()
        raise ProbeInvalid('writer stalled past 120s')
    if w.exitcode != 0:
        raise ProbeInvalid(f'writer exited {w.exitcode}')
    if not done.exists():
        raise ProbeInvalid('writer completion marker missing')
    if r.is_alive():
        raise ProbeInvalid('reader thread stalled past 30s')
    try:
        observations, violations = box.get(timeout=10)
    except Exception:
        raise ProbeInvalid('reader produced no result')
    if observations < 1:
        raise ProbeInvalid('reader made zero observations')
    verify = st.TaskStore(db)
    try:
        final = verify.usage_totals('load-task')
    finally:
        verify.close()
    if final['tokens'] != ROWS * TOKENS or final['pending_attempts']:
        raise ProbeInvalid(f'final independent read incoherent: {final}')
    return observations, violations


class ProbeInvalid(RuntimeError):
    pass


def self_test():
    # One sabotaged cycle must be rejected; one healthy cycle must pass.
    with tempfile.TemporaryDirectory() as tmp:
        try:
            result = run_once(Path(tmp), 0.002, broken=True)
            print(f'SELFTEST-FAILED: broken writer accepted ({result})')
            return 1
        except ProbeInvalid as exc:
            print(f'SELFTEST: broken writer rejected ({exc})')
    with tempfile.TemporaryDirectory() as tmp:
        run_once(Path(tmp), 0.002)
    print('TORN-SELFTEST: OK')
    return 0


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--self-test':
        sys.exit(self_test())
    iterations = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    total_obs = total_violations = invalid = 0
    for _ in range(iterations):
        for pace in (0.0, 0.002):
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    obs, viol = run_once(Path(tmp), pace)
                except ProbeInvalid as exc:
                    invalid += 1
                    print(f'PROBE-INVALID: {exc}', flush=True)
                    continue
                total_obs += obs
                total_violations += viol
    print(f'TORN-READ-PROBE: observations={total_obs} violations={total_violations} invalid={invalid}')
    sys.exit(1 if (total_violations or invalid) else 0)


if __name__ == '__main__':
    mp.set_start_method('spawn', force=True)
    main()
