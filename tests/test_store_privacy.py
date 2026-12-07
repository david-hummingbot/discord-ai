import aiosqlite
import pytest

from discord_ai.store import DAY, Store


@pytest.fixture
async def s():
    store = await Store(":memory:").open()
    yield store
    await store.close()


async def seed(s: Store):
    await s.create_thread(1, "condor", "alice")
    await s.add_message(1, "user", "my bot won't start", "alice")
    await s.add_message(1, "bot", "try restarting gateway")
    await s.add_message(1, "member", "same here", "bob")
    await s.update_thread(1, problem_summary="bot won't start")
    await s.create_thread(2, "condor", "bob")
    await s.add_message(2, "user", "bob's question", "bob")
    await s.add_message(2, "member", "alice helps bob", "alice")


async def test_forget_removes_own_messages_and_own_threads(s):
    await seed(s)
    await s.add_proposal("condor", "pending fact", "remember", "", "alice")
    pid = await s.add_proposal("condor", "approved fact", "remember", "", "alice")
    await s.decide_proposal(pid, "approved", "staff")

    counts = await s.forget("alice")

    assert await s.history(1) == []                       # whole history of the thread she started
    assert await s.history(2) == [("user", "bob's question")]  # her reply in bob's thread is gone, his stays
    assert (await s.get_thread(1)).problem_summary == ""
    assert counts == {"messages": 4, "threads": 1, "proposals": 1}
    p = await s.get_proposal(pid)
    assert p["status"] == "approved" and p["proposed_by_hash"] == ""


async def test_opt_out_roundtrip(s):
    await s.set_opt_out("alice", True)
    await s.set_opt_out("alice", True)  # idempotent
    assert await s.opted_out() == {"alice"}
    await s.set_opt_out("alice", False)
    assert await s.opted_out() == set()


async def test_purge_respects_retention_windows(s):
    await seed(s)
    await s.add_spam_flag(9, 99, "eve", 7, "act", ["invite link"], "warned")
    now = (await (await s.db.execute("SELECT MAX(created_at) FROM messages")).fetchone())[0]

    assert (await s.purge(30, 90, now=now))["messages"] == 0        # nothing is old yet
    counts = await s.purge(30, 90, now=now + 31 * DAY)
    assert counts["messages"] == 5 and counts["threads"] == 1 and counts["spam_flags"] == 0
    assert (await s.get_thread(1)).problem_summary == ""
    assert (await s.purge(30, 90, now=now + 91 * DAY))["spam_flags"] == 1


async def test_migrates_old_messages_table(tmp_path):
    db = tmp_path / "old.sqlite"
    async with aiosqlite.connect(db) as c:
        await c.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id INTEGER NOT NULL,"
                        " role TEXT NOT NULL, content_masked TEXT NOT NULL, created_at REAL NOT NULL)")
        await c.execute("INSERT INTO messages(thread_id, role, content_masked, created_at) VALUES (1,'user','old',0)")
        await c.commit()
    s = await Store(db).open()
    await s.add_message(1, "user", "new", "alice")
    assert await s.history(1) == [("user", "old"), ("user", "new")]
    await s.forget("alice")
    assert await s.history(1) == [("user", "old")]
    await s.close()
