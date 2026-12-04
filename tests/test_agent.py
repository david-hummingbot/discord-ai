import json

import pytest

from discord_ai.agent import Agent
from discord_ai.bot import format_reply, split_message
from discord_ai.llm import ChatResult, ToolCall, Usage, build_system


class FakeLLM:
    """Replays scripted ChatResults and records what it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def chat(self, system_blocks, messages, tools=None, tool_choice=None, model=None, json_mode=False):
        self.calls.append({"system": system_blocks, "messages": list(messages), "tool_choice": tool_choice, "json": json_mode})
        return self.script.pop(0)


def tool(name, args, id_="c1"):
    call = ToolCall(id_, name, json.dumps(args))
    raw = {"role": "assistant", "content": "", "tool_calls": [
        {"id": id_, "type": "function", "function": {"name": name, "arguments": call.arguments}}]}
    return ChatResult("", [call], Usage(model="m", cost_usd=0.01), raw)


@pytest.fixture
def packs(tmp_path):
    out = tmp_path / "packs"
    (out / "corpus/hummingbot-site/docs").mkdir(parents=True)
    (out / "corpus/hummingbot-site/docs/faq.md").write_text("Run make doctor to check the install.\n")
    (out / "index.json").write_text(json.dumps({"hummingbot-site/docs/faq.md": "https://hummingbot.org/faq/"}))
    (out / "condor.md").write_text('<doc path="x" url="https://hummingbot.org/faq/">pack body</doc>')
    prompt = tmp_path / "system.md"
    prompt.write_text("RULES")
    return out, prompt


async def test_tool_loop_then_reply(packs):
    out, prompt = packs
    llm = FakeLLM([
        tool("search_docs", {"query": "make doctor"}),
        tool("reply", {
            "text": "Run `make doctor`.",
            "sources": ["https://hummingbot.org/faq/", "https://made-up.example/x"],
            "escalate": False, "problem_summary": "install check",
        }, "c2"),
    ])
    agent = Agent(llm, out, prompt, ["hummingbot.org"])
    r = await agent.answer("condor", [("user", "how to check?")], memory_text="- [M-0001] note")
    assert r.text == "Run `make doctor`."
    assert r.sources == ["https://hummingbot.org/faq/"]  # invented URL dropped
    assert len(r.usage) == 2 and r.tools_used[0].startswith("search_docs")
    sys = llm.calls[0]["system"]
    assert sys[0] == "RULES" and "pack body" in sys[1] and "M-0001" in sys[2]
    tool_msg = llm.calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and "faq.md" in tool_msg["content"]


async def test_last_round_forces_reply(packs):
    out, prompt = packs
    script = [tool("search_docs", {"query": "x"}, f"c{i}") for i in range(2)]
    script.append(tool("reply", {"text": "ok", "sources": [], "escalate": True, "problem_summary": "s"}, "cz"))
    llm = FakeLLM(script)
    r = await Agent(llm, out, prompt, [], max_tool_rounds=2).answer("condor", [("user", "q")])
    assert r.escalate and llm.calls[-1]["tool_choice"]["function"]["name"] == "reply"


async def test_json_fallback_when_empty(packs):
    out, prompt = packs
    llm = FakeLLM([
        ChatResult("", [], Usage()),
        ChatResult('{"text": "fallback answer", "sources": [], "escalate": false, "problem_summary": "p"}', [], Usage()),
    ])
    r = await Agent(llm, out, prompt, []).answer("condor", [("user", "q")])
    assert r.text == "fallback answer" and llm.calls[-1]["json"]


async def test_staff_and_bot_roles_mapped(packs):
    out, prompt = packs
    llm = FakeLLM([tool("reply", {"text": "t", "sources": [], "escalate": False, "problem_summary": ""})])
    await Agent(llm, out, prompt, []).answer("condor", [("user", "q"), ("bot", "a"), ("staff", "fix is X")])
    msgs = llm.calls[0]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[2]["content"].startswith("[Hummingbot staff member]")


def test_build_system_cache_breakpoints():
    a = build_system(["rules", "pack", "memory"], "anthropic/claude-x")
    assert [("cache_control" in b) for b in a["content"]] == [False, True, True]
    d = build_system(["rules", "pack", ""], "deepseek/deepseek-chat")
    assert d["content"] == "rules\n\npack"


def test_split_message():
    text = "\n\n".join(["p" * 900] * 5)
    parts = split_message(text)
    assert all(len(p) <= 2000 for p in parts) and "".join(parts).count("p") == 4500
    code = "intro\n\n```bash\n" + "\n".join(["echo hi"] * 400) + "\n```"
    parts = split_message(code)
    assert len(parts) > 1 and all(p.count("```") % 2 == 0 for p in parts)


def test_format_reply_sources():
    from discord_ai.agent import Reply
    assert format_reply(Reply(text="hi", sources=["https://hummingbot.org/faq/"])).endswith(
        "**Sources:** <https://hummingbot.org/faq/>"
    )
