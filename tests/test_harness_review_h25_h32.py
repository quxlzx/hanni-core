"""Regression tests for H25-H32 of the 2026-12-15 R3 harness review.

R3 baseline is the branch commit b93631e: every demonstrator here must be
RED at b93631e (the three regression demonstrators also fail at main
2e93b1d for the underlying shape); controls pass on every revision.
"""
import json
import pathlib
import tempfile
import unittest

from hanni.hermes.state import TaskStore
from hanni.native.cron import CronStore, submit_due
from hanni.native.loop import estimate_schema_tokens, run_loop


def temp_db(name):
    return pathlib.Path(tempfile.mkdtemp()) / name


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


def done(text='done'):
    return {"message": {"content": text}, "finish": "stop", "usage": {}}


def tool_turn(calls, finish='tool_calls'):
    return {"message": {"content": "", "tool_calls": calls}, "finish": finish, "usage": {}}


class MissingArgumentsTests(unittest.TestCase):
    def test_h25_missing_arguments_object_runs_the_tool_once(self):
        executed = []
        client = FakeClient([
            tool_turn([{"id": "c1", "function": {"name": "lookup"}}]),
            done(),
        ])
        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[spec("lookup")],
                       execute=lambda n, a, c=None: executed.append((n, a)) or {"ok": True})
        self.assertIsNone(out["stop_reason"])  # no KeyError leak, no provider_failure
        self.assertEqual(executed, [("lookup", {})])

    def test_h25_control_explicit_empty_arguments_still_runs(self):
        executed = []
        client = FakeClient([
            tool_turn([{"id": "c1", "function": {"name": "lookup", "arguments": "{}"}}]),
            done(),
        ])
        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[spec("lookup")],
                       execute=lambda n, a, c=None: executed.append((n, a)) or {"ok": True})
        self.assertIsNone(out["stop_reason"])
        self.assertEqual(executed, [("lookup", {})])


class CancellationCoherenceTests(unittest.TestCase):
    def _store_task(self, name):
        store = TaskStore(temp_db(name))
        task = store.submit("h26", {"prompt": "goal", "windows_tools": [], "origin": "hanni", "context": {}})
        store.event(task["id"], "working", state="running")
        store.checkpoint(task["id"], {"messages": ["first valid"], "iterations": 1})
        return store, task

    def test_h26_task_cancelled_before_start_returns_structured_cancel(self):
        store, task = self._store_task("h26a.sqlite3")
        try:
            store.cancel(task["id"])
            client = FakeClient([done("never")])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                           execute=lambda n, a, c=None: {"ok": True},
                           on_checkpoint=lambda payload: store.checkpoint(task["id"], payload))
            self.assertEqual(out["stop_reason"], "cancelled")
            self.assertNotIn("never", out["claims"])
            self.assertIn("cancelled", out["claims"].lower())
            saved = json.dumps(store.checkpoint(task["id"]))
            self.assertIn("first valid", saved)
            self.assertNotIn("never", saved)
        finally:
            store.close()

    def test_h26_progress_callback_cancel_discards_late_claims(self):
        store, task = self._store_task("h26b.sqlite3")
        try:
            def on_progress(progress):
                store.progress(task["id"], progress)
                store.cancel(task["id"])

            client = FakeClient([done("Late response")])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                           execute=lambda n, a, c=None: {"ok": True}, on_progress=on_progress,
                           on_checkpoint=lambda payload: store.checkpoint(task["id"], payload))
            self.assertEqual(out["stop_reason"], "cancelled")
            self.assertNotIn("Late response", out["claims"])
            self.assertIn("cancelled", out["claims"].lower())
            saved = json.dumps(store.checkpoint(task["id"]))
            self.assertNotIn("Late response", saved)
        finally:
            store.close()

    def test_h26_truncated_reply_cannot_displace_cancellation(self):
        store, task = self._store_task("h26c.sqlite3")
        try:
            def on_progress(progress):
                store.progress(task["id"], progress)
                store.cancel(task["id"])

            client = FakeClient([{"message": {"content": "Half answer"}, "finish": "length", "usage": {}}])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                           execute=lambda n, a, c=None: {"ok": True}, on_progress=on_progress,
                           on_checkpoint=lambda payload: store.checkpoint(task["id"], payload))
            self.assertEqual(out["stop_reason"], "cancelled")  # not 'length'
            self.assertNotIn("Half answer", out["claims"])
        finally:
            store.close()


class StorageFailureTests(unittest.TestCase):
    def test_h27_oversized_checkpoint_reports_storage_not_cancellation(self):
        store = TaskStore(temp_db("h27.sqlite3"))
        try:
            task = store.submit("h27", {"prompt": "goal", "windows_tools": [], "origin": "hanni", "context": {}})
            store.event(task["id"], "working", state="running")
            store.checkpoint(task["id"], {"messages": ["first valid"], "iterations": 1})

            def on_checkpoint(payload):
                # Many small records, not one giant string: the store's size
                # guard fires past two million serialized characters either
                # way, and the payload shape must not mask or amplify the
                # redaction cost of the revision under test.
                oversized = dict(payload, pad=['y' * 700] * 3100)
                store.checkpoint(task["id"], oversized)

            client = FakeClient([done("Answer")])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                           execute=lambda n, a, c=None: {"ok": True}, on_checkpoint=on_checkpoint)
            self.assertEqual(out["stop_reason"], "storage_failure")
            self.assertNotEqual(out["stop_reason"], "cancelled")
            self.assertEqual(store.get(task["id"])["state"], "running")  # never relabelled cancelled
            self.assertTrue(out["failure"])
            self.assertIn("persisted", out["claims"])
            saved = json.dumps(store.checkpoint(task["id"]))
            self.assertIn("first valid", saved)
        finally:
            store.close()


class TimerRecoveryTests(unittest.TestCase):
    def _stalled_state(self, cron):
        """State left by an interruption after the run record but before the
        advance: delivered run, job pointer still on the old slot."""
        job_id = cron.add("say hi", interval=60)
        with cron._tx() as db:
            db.execute("UPDATE jobs SET next_run=0.0 WHERE id=?", (job_id,))
            db.execute("INSERT INTO slot_claims(job_id,scheduled_for,claimed_at) VALUES(?,?,?)",
                       (job_id, 0.0, 10.0))
            db.execute("INSERT INTO runs(task_id,job_id,scheduled_for,conversation,title,delivered) "
                       "VALUES(?,?,?,?,?,1)", ("legacy-task", job_id, 0.0, "conv", "hi"))
        return job_id

    def test_h32_delivered_slot_cannot_stall_the_timer_after_restart(self):
        cron = CronStore(temp_db("cron.sqlite3"))
        job_id = self._stalled_state(cron)
        tasks = TaskStore(temp_db("tasks.sqlite3"))
        try:
            for scan in range(3):
                self.assertEqual(submit_due(cron, tasks, now=1e9), [], f"scan {scan} submitted a task")
            self.assertEqual(tasks.queued(), [])
            self.assertEqual(cron.pending_runs(), [])
            self.assertGreater(cron.get(job_id)["next_run"], 0.0,
                               "the delivered slot never advanced; the timer is stalled")
        finally:
            tasks.close()

    def test_h32_crash_between_claim_and_delivery_delivers_exactly_once(self):
        cron = CronStore(temp_db("cron2.sqlite3"))
        job_id = cron.add("say hi", interval=60)
        with cron._tx() as db:
            db.execute("UPDATE jobs SET next_run=0.0 WHERE id=?", (job_id,))
        self.assertTrue(cron.claim_slot(job_id, 0.0))  # claim lands, then 'crash'
        tasks = TaskStore(temp_db("tasks2.sqlite3"))
        try:
            first = submit_due(cron, tasks, now=1e9)
            second = submit_due(cron, tasks, now=1e9)
            self.assertEqual(len(first), 1)
            self.assertEqual(second, [])
            self.assertEqual(len(tasks.queued()), 1)
            self.assertGreater(cron.get(job_id)["next_run"], 0.0)
        finally:
            tasks.close()


class SharedEstimatorTests(unittest.TestCase):
    def _menu(self):
        return [spec("lookup", description="d" * 2880)]

    def test_h30_compact_estimate_must_also_be_under_budget(self):
        schema_cost = estimate_schema_tokens([self._menu()[0]["schema"]])
        budget = schema_cost + 243  # compacted messages estimate 250: 8 over
        client = FakeClient([done()])
        out = run_loop(client, system_prompt="s", user_message="u" * 900,
                       tool_specs=self._menu(), context_budget_tokens=budget,
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertEqual(client.calls, [])  # the oversized request never reached the provider
        self.assertEqual(out["stop_reason"], "context_overflow")

    def test_h30_control_request_with_room_still_dispatches(self):
        schema_cost = estimate_schema_tokens([self._menu()[0]["schema"]])
        client = FakeClient([done()])
        out = run_loop(client, system_prompt="s", user_message="u" * 900,
                       tool_specs=self._menu(), context_budget_tokens=schema_cost + 400,
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertEqual(len(client.calls), 1)
        self.assertNotEqual(out["stop_reason"], "context_overflow")


class MenuSchemaShapeTests(unittest.TestCase):
    def _discovery_turn(self, replacement):
        return FakeClient([
            tool_turn([{"id": "d1", "function": {"name": "discovery", "arguments": "{}"}}]),
            tool_turn([{"id": "x1", "function": {"name": "other", "arguments": "{}"}}]),
            done(),
        ])

    def test_h31_invalid_parameter_shape_cannot_replace_the_menu(self):
        bad = [{"type": "function", "function": {"name": "other", "description": "tool other",
                                                 "parameters": "invalid"}}]
        client = self._discovery_turn(bad)
        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("discovery"), spec("lookup")],
                 execute=lambda n, a, c=None: {"ok": True, "data": {"replacement_menu": bad}},
                 discovery_names=frozenset({"discovery"}))
        self.assertGreaterEqual(len(client.calls), 2)
        advertised = {tool["function"]["name"] for tool in client.calls[1]["tools"]}
        self.assertEqual(advertised, {"discovery", "lookup"})  # malformed update kept the old menu

    def test_h31_duplicate_names_cannot_replace_the_menu(self):
        dup = [{"type": "function", "function": {"name": "lookup", "description": "a",
                                                 "parameters": {"type": "object", "properties": {}}}},
               {"type": "function", "function": {"name": "lookup", "description": "b",
                                                 "parameters": {"type": "object", "properties": {}}}}]
        client = self._discovery_turn(dup)
        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("discovery"), spec("lookup")],
                 execute=lambda n, a, c=None: {"ok": True, "data": {"replacement_menu": dup}},
                 discovery_names=frozenset({"discovery"}))
        self.assertGreaterEqual(len(client.calls), 2)
        advertised = {tool["function"]["name"] for tool in client.calls[1]["tools"]}
        self.assertEqual(advertised, {"discovery", "lookup"})

    def test_h31_control_valid_discovery_replaces_exactly_once(self):
        good = [{"type": "function", "function": {"name": "other", "description": "tool other",
                                                  "parameters": {"type": "object", "properties": {},
                                                                "additionalProperties": False}}}]
        client = self._discovery_turn(good)
        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("discovery"), spec("lookup")],
                 execute=lambda n, a, c=None: {"ok": True, "data": {"replacement_menu": good}},
                 discovery_names=frozenset({"discovery"}))
        advertised = {tool["function"]["name"] for tool in client.calls[1]["tools"]}
        self.assertEqual(advertised, {"other"})


if __name__ == "__main__":
    unittest.main()
