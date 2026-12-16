"""Regression tests for findings H03-H08 of the 2026-12-15 harness review.

The demonstrator tests must fail at baseline revision
2e93b1ddf41d551823f53812756724fdb7692515; the controls pass on both
revisions and stay as contract checks.
"""
import json
import unittest

from hanni.hermes.state import TaskStore
from hanni.native.loop import run_loop


class FakeClient:
    """Scripted replies: each chat() call returns the next canned message."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, tools=None):
        self.calls.append({"messages": list(messages), "tools": tools})
        return self.replies.pop(0)


def spec(name):
    return {"name": name, "target": "windows", "schema": {"type": "function", "function": {
        "name": name, "description": f"tool {name}",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}}


def call(name, arguments=None, call_id=None):
    entry = {"function": {"name": name, "arguments": json.dumps(arguments or {})}}
    if call_id is not None:
        entry["id"] = call_id
    return entry


def done():
    return {"message": {"content": "done"}, "finish": "stop", "usage": {}}


class IdCollisionTests(unittest.TestCase):
    def test_h03_generated_call_id_cannot_collide_with_supplied_id(self):
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [
                call("lookup"),                                   # no ID -> generated
                call("other", call_id="native-0-0")]},            # collides with the generated one
             "finish": "tool_calls", "usage": {}},
            done(),
        ])
        seen = []
        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[spec("lookup"), spec("other")],
                       execute=lambda n, a, c=None: seen.append((n, c)) or {"ok": True})
        self.assertEqual([n for n, _ in seen], ["lookup", "other"])
        ids = [c for _, c in seen]
        self.assertEqual(len(ids), len(set(ids)), f"callbacks shared call IDs: {ids}")
        self.assertEqual(out["claims"], "done")

    def test_h03_distinct_supplied_ids_stay_distinct_actions(self):
        import pathlib
        import tempfile
        store = TaskStore(pathlib.Path(tempfile.mkdtemp()) / "tasks.sqlite3")
        try:
            task = store.submit("ids", {"origin": "hanni", "prompt": "x", "windows_tools": [], "context": {}})
            for call_id, name in (("call-1", "one"), ("call-2", "two")):
                store.request_action(task["id"], call_id,
                                     {"name": name, "target": "local", "hash": "h", "schema": {}, "remote": {}},
                                     {"a": 1})
            actions = store.get(task["id"])["actions"]
            self.assertEqual(len(actions), 2)
            self.assertNotEqual(actions[0]["id"], actions[1]["id"])
        finally:
            store.close()


class FinishReasonTests(unittest.TestCase):
    def test_h04_length_final_is_partial_not_complete(self):
        client = FakeClient([{"message": {"content": "half an answ"}, "finish": "length", "usage": {}}])
        out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertEqual(out["stop_reason"], "length")
        self.assertTrue(out["interrupted"])
        self.assertEqual(out["claims"], "half an answ")  # the partial text is still delivered

    def test_h04_content_filter_is_its_own_reason_not_a_capacity_failure(self):
        client = FakeClient([{"message": {"content": "withheld"}, "finish": "content_filter", "usage": {}}])
        out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertEqual(out["stop_reason"], "content_filter")
        self.assertEqual(client.calls.__len__(), 1)  # never retried as a transient failure

    def test_h04_control_clean_stop_still_completes(self):
        client = FakeClient([done()])
        out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertIsNone(out["stop_reason"])
        self.assertFalse(out["interrupted"])


class ForcedFinalLifecycleTests(unittest.TestCase):
    def test_h05_forced_final_cannot_checkpoint_after_cancel(self):
        flag = [False]
        checkpoints = []

        class LateClient:
            def __init__(self):
                self.requests = 0

            def chat(self, messages, tools=None):
                self.requests += 1
                if self.requests == 1:
                    return {"message": {"content": "", "tool_calls": [call("lookup")]},
                            "finish": "tool_calls", "usage": {}}
                flag[0] = True  # owner cancels while the forced final streams
                return {"message": {"content": "late forced answer"}, "finish": "stop", "usage": {}}

        out = run_loop(LateClient(), system_prompt="s", user_message="u",
                       tool_specs=[spec("lookup")], max_iterations=1,
                       execute=lambda n, a, c=None: {"ok": True},
                       cancelled=lambda: flag[0],
                       on_checkpoint=lambda payload: checkpoints.append(payload))
        self.assertEqual(out["stop_reason"], "cancelled")
        self.assertNotIn("late forced answer", out["claims"])
        for payload in checkpoints:
            self.assertNotIn("late forced answer", json.dumps(payload))

    def test_h05_deadline_expiring_during_the_forced_final_callback(self):
        import time as _time

        class SlowClient:
            def chat(self, messages, tools=None):
                _time.sleep(0.05)
                return {"message": {"content": "late answer"}, "finish": "stop", "usage": {}}

        checkpoints = []
        out = run_loop(SlowClient(), system_prompt="s", user_message="u",
                       tool_specs=[spec("lookup")], max_iterations=0, budget_seconds=0.01,
                       context_budget_tokens=None, execute=lambda n, a, c=None: {"ok": True},
                       on_checkpoint=lambda payload: checkpoints.append(payload))
        self.assertEqual(out["stop_reason"], "time_budget")
        self.assertNotIn("late answer", out["claims"])
        for payload in checkpoints:
            self.assertNotIn("late answer", json.dumps(payload))


class DiscoveryMenuTests(unittest.TestCase):
    def replacement_menu(self, description_length=100):
        return [{"type": "function", "function": {
            "name": "other", "description": "d" * description_length,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]

    def test_h06_replacement_menu_applies_only_to_the_next_turn(self):
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("discovery"), call("lookup")]},
             "finish": "tool_calls", "usage": {}},
            {"message": {"content": "", "tool_calls": [call("other")]},
             "finish": "tool_calls", "usage": {}},
            done(),
        ])
        seen = []

        def execute(name, arguments, call_id=None):
            seen.append(name)
            if name == "discovery":
                return {"ok": True, "message": "Replacement menu issued.",
                        "data": {"replacement_menu": self.replacement_menu(),
                                 "execution_authority_granted": False}}
            return {"ok": True}

        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[spec("discovery"), spec("lookup")], execute=execute,
                       discovery_names=frozenset({"discovery"}))
        self.assertEqual(seen[:2], ["discovery", "lookup"])  # same batch, original menu
        self.assertIn("other", seen)                          # staged menu applies next turn
        self.assertEqual(out["claims"], "done")

    def test_h06_failed_discovery_receipt_cannot_change_the_next_menu(self):
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("discovery")]},
             "finish": "tool_calls", "usage": {}},
            {"message": {"content": "", "tool_calls": [call("other")]},
             "finish": "tool_calls", "usage": {}},
            done(),
        ])
        receipts = []

        def execute(name, arguments, call_id=None):
            if name == "discovery":
                return {"ok": False, "error": "Rediscovery is bounded to one short request.",
                        "data": {"replacement_menu": self.replacement_menu()}}
            receipts.append(name)
            return {"ok": True}

        run_loop(client, system_prompt="s", user_message="u",
                 tool_specs=[spec("discovery"), spec("lookup")], execute=execute,
                 discovery_names=frozenset({"discovery"}))
        self.assertEqual(receipts, [])  # 'other' stays outside the unchanged menu

    def test_h07_replacement_menu_fits_before_inference_starts(self):
        huge = self.replacement_menu(description_length=4800)
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("discovery")]},
             "finish": "tool_calls", "usage": {}},
            done(),
        ])

        def execute(name, arguments, call_id=None):
            return {"ok": True, "data": {"replacement_menu": huge}}

        out = run_loop(client, system_prompt="s", user_message="u",
                       tool_specs=[spec("discovery")], context_budget_tokens=1024,
                       execute=execute, discovery_names=frozenset({"discovery"}))
        self.assertEqual(len(client.calls), 1)  # the oversized menu never reached the provider
        self.assertEqual(out["stop_reason"], "context_overflow")


class ProviderMetricsTests(unittest.TestCase):
    def test_h08_attempts_are_separate_from_recorded_replies(self):
        class FlakyClient(FakeClient):
            def __init__(self, replies, failures):
                super().__init__(replies)
                self.remaining_failures = failures

            def chat(self, messages, tools=None):
                if self.remaining_failures:
                    self.remaining_failures -= 1
                    raise ConnectionError("provider dropped the connection")
                return super().chat(messages, tools)

        client = FlakyClient([done()], failures=1)
        out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[],
                       execute=lambda n, a, c=None: {"ok": True})
        stats = out["stats"]
        self.assertEqual(stats["model_requests"], 1)      # recorded replies
        self.assertEqual(stats["provider_attempts"], 2)   # network attempts
        self.assertEqual(stats["provider_failures"], 1)
        self.assertGreaterEqual(stats["backoff_seconds"], 0.2)

    def test_h08_tool_time_is_measured(self):
        client = FakeClient([
            {"message": {"content": "", "tool_calls": [call("lookup")]}, "finish": "tool_calls", "usage": {}},
            done(),
        ])
        out = run_loop(client, system_prompt="s", user_message="u", tool_specs=[spec("lookup")],
                       execute=lambda n, a, c=None: {"ok": True})
        self.assertGreaterEqual(out["stats"]["tool_seconds"], 0.0)
        self.assertIn("forced_final_replies", out["stats"])


if __name__ == "__main__":
    unittest.main()
