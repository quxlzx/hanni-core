"""R4 · H37: automatic skill learning requires a clean voluntary stop.

A truncated or content-filtered answer must stay reviewable but must not
write a skill route into SQLite — routes silently steer the next task.
Real task store and real SkillStore; only the model, discovery and tool
execution are stubbed. Red at 04c1522, green with the interrupted-gate.
"""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest

from hanni.hermes.state import TaskStore
from hanni.native.skill_store import SkillStore


class Script:
    def __init__(self, *turns):
        self.turns = iter(turns)
        self.seen = []

    def chat(self, messages, tools=None):
        self.seen.append((messages, tools))
        return next(self.turns)


def response(name, content='', finish=None):
    msg = {"content": content}
    if name:
        msg["tool_calls"] = [{"id": "a", "type": "function",
                              "function": {"name": name, "arguments": "{}"}}]
    return {"message": msg, "finish": finish or ("tool_calls" if name else "stop")}


def _run_worker(tmp, finish):
    from hanni.native import mcp_client, worker

    store = TaskStore(Path(tmp) / "tasks.sqlite3")
    tid = store.submit("h37", dict(origin="hanni", prompt="Read a fixture",
                                   context={}, windows_tools=[]))["id"]
    store.event(tid, "Fixture started", state="running")

    if finish == "forced_after_empty":
        client = Script(response("lookup"), response(None, ""),
                        response(None, "Recovered reply"))
    else:
        client = Script(response("lookup"), response(None, "Synthetic answer", finish))
    client.max_tokens = 512
    agent = MagicMock()
    agent.workspace = Path(tmp)
    skills = SkillStore(Path(tmp))
    agent.skills = skills
    skills.catalog = MagicMock(return_value=[{"name": "sample", "description": "test"}])
    skills.inventory = skills.catalog
    skills.search = MagicMock(return_value=[{"name": "sample", "score": 1}])
    skills._read = MagicMock(return_value={"content": "Apply the `lookup` tool."})

    access = MagicMock()
    access.snapshot.return_value = {"mode": "configured"}
    access.decision.return_value = "auto"
    spec = {"name": "lookup", "target": "local", "remote": {}, "hash": "fixture",
            "schema": {"type": "function", "function": {"name": "lookup", "description": "t",
                                                        "parameters": {"type": "object"}}}}
    with ExitStack() as stack:
        for name, value in {
            "discover": [], "local_tool_specs": [spec], "agent_tool_specs": [],
            "ToolAccess": access, "load_model": {}, "NativeClient": client,
            "AgentTools": agent, "load_soul": "", "memory_block": "",
            "render_skills": "### skill: sample", "build_system_prompt": "Fixture",
            "execute_local": {"ok": True, "data": "synthetic"},
        }.items():
            stack.enter_context(patch.object(worker, name, return_value=value))
        stack.enter_context(patch.object(mcp_client, "discover", return_value=[]))
        stack.enter_context(patch("hanni.core.host_environment.host_environment_prompt",
                                  return_value="test"))
        worker.run(Path(tmp) / "tasks.sqlite3", tid, [])

    task = store.get(tid)
    with SkillStore(Path(tmp))._db() as conn:
        routes = [row[0] for row in conn.execute("SELECT name FROM skill_routes WHERE task=?", (tid,))]
    store.close()
    return task, routes


def test_control_clean_stop_earns_the_skill_route():
    with TemporaryDirectory() as tmp:
        task, routes = _run_worker(tmp, "stop")
        assert routes == ["sample"]
        assert task["result"]["stop_reason"] is None


def test_h37_truncated_answer_does_not_learn_the_skill():
    with TemporaryDirectory() as tmp:
        task, routes = _run_worker(tmp, "length")
        assert routes == [], (task["state"], routes)


def test_h37_filtered_answer_does_not_learn_the_skill():
    with TemporaryDirectory() as tmp:
        task, routes = _run_worker(tmp, "content_filter")
        assert routes == [], (task["state"], routes)


def test_h38_forced_answer_after_empty_stop_does_not_learn_the_skill():
    # R5 · H38: an empty stop rescued by the forced-final fallback keeps its
    # answer for review, but the fallback must not teach the router.
    with TemporaryDirectory() as tmp:
        task, routes = _run_worker(tmp, "forced_after_empty")
        assert routes == [], (task["state"], task.get("result"), routes)
        assert task["result"]["stats"]["forced_final_replies"] == 1
        assert "Recovered reply" in task["result"]["model_claims"]
