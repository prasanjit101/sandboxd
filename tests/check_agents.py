#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["langchain==1.7.1", "langgraph==1.3.6", "deepagents==0.7.58", "openai-agents"]
# ///
"""Checks the client with the real agent libraries, in about 10 seconds. A script plays the model, so no API key is needed.

uv installs the libraries by itself, into its cache (about 150 MB). To try newer ones, change the versions above.
"""
import asyncio, json, os, re, sys, time
from pathlib import Path

root = Path(__file__).resolve().parents[1]
os.environ["SANDBOXD_TOKEN"] = re.search("^SANDBOXD_TOKEN=(.*)", (root / ".env").read_text(), re.M)[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(root / "python"))

from agents import function_tool
from agents.tool_context import ToolContext
from deepagents import create_deep_agent
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from sandboxd import Sandbox, tools
from sandboxd_deepagents import sandboxd_backend


class Script(BaseChatModel):
    """Calls the given tools: one list per turn, with (name, arguments) for each call."""

    turns: list

    @property
    def _llm_type(self):
        return "script"

    def bind_tools(self, tools, **_):
        return self

    def _generate(self, messages, *_, **__):
        n = sum(isinstance(m, AIMessage) for m in messages)
        calls = [{"name": name, "args": args, "id": f"{n}-{i}"} for i, (name, args) in enumerate((self.turns[n:] or [[]])[0])]
        return ChatResult(generations=[ChatGeneration(message=AIMessage("" if calls else "done", tool_calls=calls))])


GO = {"messages": [("user", "go")]}


def answers(result):
    return [str(m.content) for m in result["messages"] if isinstance(m, ToolMessage)]


start = time.time()
turns = [
    [("bash", {"command": "echo hi >f; ls; echo oops >&2; exit 3"})],
    [("python", {"code": "print(open('f').read())"}), ("bash", {"command": "sleep 1; echo b"}), ("bash", {"command": "sleep 1; echo c"})],
    [("bash", {"command": "sleep 9", "timeout_s": 1})],
]
a = answers(create_agent(Script(turns=turns), tools=tools()).invoke(GO))
assert a[0] == "f\noops\n\n[exit code 3]" and a[1].startswith("hi") and a[2:4] == ["b\n\n[exit code 0]", "c\n\n[exit code 0]"], a
assert "timeout" in a[4], a
a = answers(asyncio.run(create_agent(Script(turns=turns[:1]), tools=tools()).ainvoke(GO)))
assert a == ["f\noops\n\n[exit code 3]"], a
print("LangGraph ok")

F = "/home/user/w/a.py"
turns = [
    [("write_file", {"file_path": F, "content": "def f():\n    return 'héllo $X `y`'\nprint(f())\n"})],
    [("read_file", {"file_path": F})],
    [("edit_file", {"file_path": F, "old_string": "héllo", "new_string": "bye"})],
    [("execute", {"command": f"python3 {F}; exit 3"})],
    [("ls", {"path": "/home/user/w"}), ("glob", {"pattern": "**/*.py", "path": "/home/user"}), ("grep", {"pattern": "return", "path": "/home/user/w"})],
    [("read_file", {"file_path": "/home/user/nope"})],
    [("execute", {"command": "seq 200000"})],
]
with Sandbox() as box:
    a = answers(create_deep_agent(model=Script(turns=turns), backend=sandboxd_backend(box)).invoke(GO))
    assert "héllo $X `y`" in a[1] and a[3].startswith("bye $X `y`") and "exit code 3" in a[3], a
    assert all(F in x for x in a[4:7]) and "not" in a[7], a
    assert "/home/user/.deepagents/" in a[8] and box.run("grep -rq 200000 ~/.deepagents/large_tool_results").exit_code == 0, a[8]
print("Deep Agents ok")


async def openai():
    for f, args, expected in zip(tools(), ({"command": "echo 1"}, {"code": "print(2)"}), ("1", "2")):
        t, args = function_tool(f), json.dumps(args)
        context = ToolContext(context=None, tool_name=t.name, tool_call_id="1", tool_arguments=args)
        assert (await t.on_invoke_tool(context, args)).startswith(expected)


asyncio.run(openai())
print(f"OpenAI Agents SDK ok\nall checks passed in {time.time() - start:.1f} s")
