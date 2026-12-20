"""Regression tests for H18-H20, H23-H24 of the 2026-12-15 R2 harness review.

Demonstrators must fail at baseline 2e93b1d and at the first-round branch
6e7ea76 (the R2 baseline); controls pass on all revisions.
"""
import json
import pathlib
import tempfile
import unittest

from hanni.hermes.state import Conflict, TaskStore
from hanni.native.cron import CronStore, submit_due
from hanni.native.loop import estimate_schema_tokens, run_loop


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, tools=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        return self.replies.pop(0)


def spec(name, description=''):
    return {"name": name, "target": "windows", "schema": {"type": "function", "function": {
        "name": name, "description": description or f"tool {name}",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}}


def call(name, arguments=None, call_id=None):
    entry = {"function": {"name": name, "arguments": json.dumps(arguments or {})}}
    if call_id is not None:
        entry["id"] = call_id
    return entry


def done(text="done"):
    return {"message": {"content": text}, "finish": "stop", "usage": {}}


def temp_db(name):
    return pathlib.Path(tempfile.mkdtemp()) / name


def task_payload():
    return {"prompt": "read the file", "windows_tools": [], "origin": "hanni", "context": {}}


class BudgetAdmissionTests(unittest.TestCase):
    def test_h18_near_full_menu_must_fit_before_dispatch(self):
        schema = spec("lookup", description="d" * 4188)
        cost = estimate_schema_tokens([schema["schema"]])
        client = FakeClient([done()])
        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[schema], context_budget_tokens=cost + 1,
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertEqual(client.calls, [])  # the oversized request never reached the provider
        self.assertEqual(out["stop_reason"], "context_overflow")

    def test_h18_control_menu_with_room_still_runs(self):
        schema = spec("lookup", description="d" * 4188)
        cost = estimate_schema_tokens([schema["schema"]])
        client = FakeClient([done()])
        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[schema], context_budget_tokens=cost + 4000,
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertEqual(len(client.calls), 1)
        self.assertIsNone(out["stop_reason"])


class DurableActionIdentityTests(unittest.TestCase):
    def test_h19_two_turns_cannot_share_a_durable_action_id(self):
        store = TaskStore(temp_db("tasks.sqlite3"))
        try:
            task = store.submit("h19", task_payload())
            seen_ids = []

            def execute(name, arguments, call_id=None):
                seen_ids.append(call_id)
                try:
                    store.request_action(task["id"], call_id,
                                         {"name": name, "target": "local", "hash": "h", "schema": {}, "remote": {}},
                                         arguments)
                except Conflict as exc:
                    return {"ok": False, "error": str(exc)}
                return {"ok": True}

            client = FakeClient([
                {"message": {"content": "", "tool_calls": [call("read_file", {"path": "A"}, call_id="native-1-0")]},
                 "finish": "tool_calls", "usage": {}},
                {"message": {"content": "", "tool_calls": [call("read_file", {"path": "B"})]},
                 "finish": "tool_calls", "usage": {}},
                done(),
            ])
            out = run_loop(client, system_prompt="s", user_message="u",
                           tool_specs=[spec("read_file")], execute=execute)
            self.assertEqual(len(seen_ids), 2)
            self.assertNotEqual(seen_ids[0], seen_ids[1],
                                "two distinct proposals collapsed onto one durable action ID")
            self.assertNotIn("Changed arguments", json.dumps(out, default=str))
            self.assertEqual(len(store.get(task["id"])["actions"]), 2)
        finally:
            store.close()

    def test_h19_exact_retry_reuses_the_same_operation_identity(self):
        seen_ids = []

        def execute(name, arguments, call_id=None):
            seen_ids.append(call_id)
            return {"ok": True}

        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("read_file", {"path": "A"}, call_id="c1")]},
             "finish": "tool_calls", "usage": {}},
            {"message": {"content": "", "tool_calls": [call("read_file", {"path": "A"}, call_id="c1")]},
             "finish": "tool_calls", "usage": {}},
            done(),
        ])
        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("read_file")], execute=execute)
        self.assertEqual(seen_ids[0], seen_ids[1])  # idempotent retry keeps its receipt


class MenuAuthorityTests(unittest.TestCase):
    def replacement_menu(self):
        return [{"type": "function", "function": {
            "name": "other", "description": "tool other",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]

    def test_h20_ordinary_tool_output_cannot_change_the_next_menu(self):
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("lookup")]}, "finish": "tool_calls", "usage": {}},
            {"message": {"content": "", "tool_calls": [call("other")]}, "finish": "tool_calls", "usage": {}},
            done(),
        ])

        def execute(name, arguments, call_id=None):
            if name == "lookup":
                return {"ok": True, "data": {"replacement_menu": self.replacement_menu()}}
            return {"ok": True}

        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("lookup"), spec("other")], execute=execute,
                 discovery_names=frozenset({"discovery"}))
        self.assertGreaterEqual(len(client.calls), 2)
        advertised_next = {tool["function"]["name"] for tool in client.calls[1]["tools"]}
        self.assertEqual(advertised_next, {"lookup", "other"})  # the result never redefined the menu

    def test_h20_host_discovery_stages_a_valid_replacement_exactly_once(self):
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("discovery")]}, "finish": "tool_calls", "usage": {}},
            {"message": {"content": "", "tool_calls": [call("other")]}, "finish": "tool_calls", "usage": {}},
            done(),
        ])
        executed = []

        def execute(name, arguments, call_id=None):
            if name == "discovery":
                return {"ok": True, "data": {"replacement_menu": self.replacement_menu()}}
            executed.append(name)
            return {"ok": True}

        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("discovery"), spec("lookup")], execute=execute,
                 discovery_names=frozenset({"discovery"}))
        self.assertEqual(executed, ["other"])


class StaleDueScheduler(CronStore):
    """A scheduler that already read its due list before the owner edited
    the job: exactly the window between the scan and the task submission."""

    def __init__(self, path, stale_snapshot):
        super().__init__(path)
        self._stale = stale_snapshot

    def due(self, now):
        return self._stale


class ScheduleClaimTests(unittest.TestCase):
    def _due_job(self, store):
        job_id = store.add("say hi", interval=60)
        with store._tx() as db:
            db.execute("UPDATE jobs SET next_run=0.0 WHERE id=?", (job_id,))
        return job_id

    def test_h23_pause_winning_the_race_enqueues_nothing(self):
        path = temp_db("cron.sqlite3")
        editor = CronStore(path)
        self._due_job(editor)
        scheduler = CronStore(path)
        snapshot = scheduler.due(now=1e9)  # scheduler reads the due list first
        editor.set_enabled(snapshot[0]["id"], False)  # owner pauses before any claim
        stale = StaleDueScheduler(path, snapshot)
        tasks = TaskStore(temp_db("tasks.sqlite3"))
        try:
            submitted = submit_due(stale, tasks, now=1e9)
            self.assertEqual(submitted, [])
            self.assertEqual(tasks.queued(), [])
            self.assertEqual(stale.pending_runs(), [])
        finally:
            tasks.close()

    def test_h23_delete_winning_the_race_enqueues_nothing(self):
        path = temp_db("cron.sqlite3")
        editor = CronStore(path)
        self._due_job(editor)
        scheduler = CronStore(path)
        snapshot = scheduler.due(now=1e9)
        editor.delete(snapshot[0]["id"])  # owner deletes before any claim
        stale = StaleDueScheduler(path, snapshot)
        tasks = TaskStore(temp_db("tasks.sqlite3"))
        try:
            submitted = submit_due(stale, tasks, now=1e9)
            self.assertEqual(submitted, [])
            self.assertEqual(tasks.queued(), [])
        finally:
            tasks.close()

    def test_h23_control_unchanged_job_submits_exactly_once(self):
        path = temp_db("cron.sqlite3")
        scheduler = CronStore(path)
        self._due_job(scheduler)
        tasks = TaskStore(temp_db("tasks.sqlite3"))
        try:
            first = submit_due(scheduler, tasks, now=1e9)
            second = submit_due(scheduler, tasks, now=1e9)
            self.assertEqual(len(first), 1)
            self.assertEqual(second, [])
            self.assertEqual(len(tasks.queued()), 1)
        finally:
            tasks.close()


class CheckpointPersistenceTests(unittest.TestCase):
    def test_h24_terminal_task_cannot_overwrite_the_last_valid_checkpoint(self):
        store = TaskStore(temp_db("tasks.sqlite3"))
        try:
            task = store.submit("h24", task_payload())
            store.checkpoint(task["id"], {"messages": ["first valid"], "iterations": 1})
            store.cancel(task["id"])
            with self.assertRaises(Conflict):
                store.checkpoint(task["id"], {"messages": ["Late answer"], "iterations": 2})
            saved = json.dumps(store.checkpoint(task["id"]))
            self.assertIn("first valid", saved)
            self.assertNotIn("Late answer", saved)
        finally:
            store.close()

    def test_h24_cancel_during_progress_publication_persists_no_late_text(self):
        store = TaskStore(temp_db("tasks.sqlite3"))
        try:
            task = store.submit("h24b", task_payload())
            store.event(task["id"], "working", state="running")
            store.checkpoint(task["id"], {"messages": ["first valid"], "iterations": 1})

            def on_progress(progress):
                store.progress(task["id"], progress)
                store.cancel(task["id"])  # owner withdraws mid-publication

            client = FakeClient([done("Late answer")])
            run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                     execute=lambda n, a, c=None: {"ok": True}, on_progress=on_progress,
                     on_checkpoint=lambda payload: store.checkpoint(task["id"], payload))
            reopened = TaskStore(store.path)
            try:
                saved = json.dumps(reopened.checkpoint(task["id"]))
                self.assertNotIn("Late answer", saved)
                self.assertIn('"role": "user"', saved)  # a genuine pre-cancel checkpoint survives
                self.assertEqual(reopened.get(task["id"])["state"], "cancelled")
            finally:
                reopened.close()
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
