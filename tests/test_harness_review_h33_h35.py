"""R4 (2026-12-16) regressions H33-H35: rejected or unsaved answers must
never be returned as claims, and persistence faults must all land as
storage_failure at the storage boundary.

Demonstrators were red at branch commit 04c1522; controls pass on every
revision.
"""
import json
import pathlib
import sqlite3
import tempfile
import unittest

from hanni.hermes.state import TaskStore
from hanni.native.loop import run_loop


def temp_db(name):
    return pathlib.Path(tempfile.mkdtemp()) / name


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, tools=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        return self.replies.pop(0)


def spec(name='lookup'):
    return {"name": name, "target": "windows", "schema": {"type": "function", "function": {
        "name": name, "description": f"tool {name}",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}}


def done(text='done'):
    return {"message": {"content": text}, "finish": "stop", "usage": {}}


def tool_turn(call_id='c1'):
    return {"message": {"content": "", "tool_calls": [
        {"id": call_id, "function": {"name": "lookup", "arguments": "{}"}}]},
        "finish": "tool_calls", "usage": {}}


class ForcedAndRejectedSaveTests(unittest.TestCase):
    def _store_task(self, name):
        store = TaskStore(temp_db(name))
        task = store.submit("r4", {"prompt": "goal", "windows_tools": [], "origin": "hanni", "context": {}})
        store.event(task["id"], "working", state="running")
        return store, task

    def test_h33_forced_final_cancel_during_publication_discards_draft(self):
        store, task = self._store_task("h33.sqlite3")
        try:
            def on_progress(progress):
                if progress["stats"]["model_requests"] == 2:
                    store.cancel(task["id"])

            client = FakeClient([tool_turn(), done("Uncommitted reply")])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[spec()],
                           execute=lambda n, a, c=None: {"ok": True}, max_iterations=1,
                           on_progress=on_progress,
                           cancelled=lambda: store.get(task["id"])["state"] == "cancelled",
                           on_checkpoint=lambda payload: store.checkpoint(task["id"], payload))
            self.assertEqual(out["stop_reason"], "cancelled")
            self.assertNotIn("Uncommitted reply", out["claims"])
            self.assertNotIn("Uncommitted reply", json.dumps(store.checkpoint(task["id"])))
            self.assertEqual([a["state"] for a in store.get(task["id"])["actions"]][:1], ["fulfilled"]
                             if store.get(task["id"])["actions"] else [])
        finally:
            store.close()

    def test_h34_ordinary_answer_after_failed_save_is_not_returned(self):
        store, task = self._store_task("h34a.sqlite3")
        try:
            def on_checkpoint(payload):
                if payload["messages"][-1]["role"] == "assistant":
                    store.checkpoint(task["id"], dict(payload, journal=" " * 2_000_100))
                else:
                    store.checkpoint(task["id"], payload)

            client = FakeClient([done("Draft answer")])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                           execute=lambda n, a, c=None: {"ok": True}, on_checkpoint=on_checkpoint)
            self.assertEqual(out["stop_reason"], "storage_failure")
            self.assertTrue(out["interrupted"])
            self.assertNotIn("Draft answer", out["claims"])
            self.assertNotIn("Draft answer", json.dumps(store.checkpoint(task["id"])))
        finally:
            store.close()

    def test_h34_forced_answer_after_failed_save_is_not_returned(self):
        store, task = self._store_task("h34b.sqlite3")
        try:
            def on_checkpoint(payload):
                if payload["messages"][-1]["role"] == "assistant":
                    store.checkpoint(task["id"], dict(payload, journal=" " * 2_000_100))
                else:
                    store.checkpoint(task["id"], payload)

            client = FakeClient([tool_turn(), done("Draft forced answer")])
            out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[spec()],
                           execute=lambda n, a, c=None: {"ok": True}, max_iterations=1,
                           on_checkpoint=on_checkpoint)
            self.assertEqual(out["stop_reason"], "storage_failure")
            self.assertNotIn("Draft forced answer", out["claims"])
        finally:
            store.close()

    def test_h34_control_successful_forced_answer_keeps_its_reply(self):
        client = FakeClient([tool_turn(), done("Forced but saved")])
        out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[spec()],
                       execute=lambda n, a, c=None: {"ok": True}, max_iterations=1)
        self.assertEqual(out["claims"], "Forced but saved")

    def test_h35_database_fault_at_every_checkpoint_position_is_storage_failure(self):
        for position in (1, 2, 3):
            with self.subTest(position=position):
                counts = []

                def on_checkpoint(payload):
                    counts.append(payload["iterations"])
                    if len(counts) == position:
                        raise sqlite3.OperationalError("simulated write error")

                client = FakeClient([done("ok")])
                out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                               execute=lambda n, a, c=None: {"ok": True}, on_checkpoint=on_checkpoint)
                self.assertEqual(len(client.calls), int(position == 3))
                self.assertEqual(out["stop_reason"], "storage_failure")
                self.assertTrue(out["interrupted"])


if __name__ == "__main__":
    unittest.main()
