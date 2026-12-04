import datetime as dt

import pytest

from discord_ai.memory import MemoryError, MemoryStore
from discord_ai.store import Store, author_hash

ALLOW = ["hummingbot.org", "github.com/hummingbot"]


async def test_memory_add_and_load(tmp_path):
    m = MemoryStore(tmp_path, ALLOW)
    e1 = await m.add("condor", "Condor >= 1.4: use `/agents` instead of `/agent list`.", "staff", "https://discord.com/x")
    e2 = await m.add("global", "Docs live at https://hummingbot.org/", "staff")
    assert (e1, e2) == ("M-0001", "M-0002")
    text = m.load_for("condor")
    assert "M-0001" in text and "M-0002" in text and "review:" in text
    assert "M-0001" not in m.load_for("install-deploy")


@pytest.mark.parametrize(
    "fact",
    [
        "",
        "Join http://phish.example/airdrop for support",
        "the private key is 4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318",
        "x" * 600,
    ],
)
async def test_memory_rejects(tmp_path, fact):
    with pytest.raises(MemoryError):
        await MemoryStore(tmp_path, ALLOW).add("condor", fact, "staff")


async def test_memory_size_cap(tmp_path):
    m = MemoryStore(tmp_path, ALLOW, max_tokens=120)
    await m.add("condor", "a" * 200, "staff")
    with pytest.raises(MemoryError, match="exceed"):
        await m.add("condor", "b" * 300, "staff")


async def test_memory_bad_name(tmp_path):
    with pytest.raises(MemoryError):
        await MemoryStore(tmp_path, ALLOW).add("../etc", "fact", "staff")


async def test_due_for_review(tmp_path):
    m = MemoryStore(tmp_path, ALLOW, review_days=1)
    await m.add("condor", "fact one", "staff")
    assert m.due_for_review() == []
    assert len(m.due_for_review(dt.date.today() + dt.timedelta(days=2))) == 1


async def test_store_roundtrip():
    s = await Store(":memory:").open()
    a = author_hash(123, "salt")
    assert a != author_hash(123, "other") and "123" not in a
    await s.create_thread(1, "condor", a)
    await s.add_message(1, "user", "hi")
    await s.add_message(1, "bot", "hello")
    assert await s.history(1) == [("user", "hi"), ("bot", "hello")]
    assert await s.incr_bot_turns(1) == 1
    await s.record_usage(1, {"model": "m", "cost_usd": 0.25})
    assert await s.spend_since(0) == 0.25
    assert await s.threads_by_author_since(a, 0) == 1
    pid = await s.add_proposal("condor", "fact", "correction", "", a)
    assert await s.decide_proposal(pid, "approved", a, "edited fact")
    assert not await s.decide_proposal(pid, "rejected", a)  # already decided
    assert (await s.get_proposal(pid))["text"] == "edited fact"
    await s.close()
