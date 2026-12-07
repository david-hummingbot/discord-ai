"""SQLite persistence: thread state, masked messages, LLM usage, memory proposals, spam flags, opt-outs.

User IDs are never stored raw, only as HMAC(user_id, HASH_SALT) via `author_hash`.

Data handling (what we tell Discord in the Message Content intent review):
- `purge()` runs at start-up and nightly: stored message text and AI summaries older than
  `retention.messages_days` (default 30) are deleted; moderation records after `retention.moderation_days`.
- `forget()` backs `/forget-me`: it deletes a person's stored messages (and the whole history of threads they
  started) and records an opt-out, after which the bot neither stores nor answers their messages.
- The database file must live on an encrypted volume (see README, "Data handling").
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads(
  thread_id INTEGER PRIMARY KEY,
  channel TEXT NOT NULL,
  author_hash TEXT NOT NULL,
  created_at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',          -- open | solved | needs_human
  problem_summary TEXT DEFAULT '',
  bot_turns INTEGER NOT NULL DEFAULT 0,
  escalate_reason TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  thread_id INTEGER NOT NULL,
  role TEXT NOT NULL,                            -- user (=op) | member | bot | staff
  content_masked TEXT NOT NULL,
  created_at REAL NOT NULL,
  author_hash TEXT NOT NULL DEFAULT ''           -- '' for the bot
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  thread_id INTEGER,
  model TEXT,
  input_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, output_tokens INTEGER,
  cost_usd REAL, latency_ms INTEGER,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_proposals(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL,
  text TEXT NOT NULL,
  source TEXT NOT NULL,                          -- remember | staff_answer | correction
  source_link TEXT DEFAULT '',
  proposed_by_hash TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',        -- pending | approved | rejected
  decided_by_hash TEXT DEFAULT '',
  created_at REAL NOT NULL,
  decided_at REAL
);
CREATE TABLE IF NOT EXISTS spam_flags(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  author_hash TEXT NOT NULL,
  score INTEGER NOT NULL,
  level TEXT NOT NULL,                           -- flag | act
  reasons TEXT NOT NULL,
  action TEXT DEFAULT '',                        -- what was done automatically, then by mods
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS opt_outs(
  author_hash TEXT PRIMARY KEY,
  created_at REAL NOT NULL
);
"""

DAY = 86400


def author_hash(user_id: int, salt: str) -> str:
    return hmac.new(salt.encode(), str(user_id).encode(), hashlib.sha256).hexdigest()[:24]


@dataclass
class ThreadRow:
    thread_id: int
    channel: str
    author_hash: str
    created_at: float
    status: str
    problem_summary: str
    bot_turns: int
    escalate_reason: str


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.db: aiosqlite.Connection | None = None

    async def open(self) -> "Store":
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript(SCHEMA)
        await self._migrate()
        await self.db.commit()
        return self

    async def _migrate(self) -> None:
        """Databases created before messages.author_hash existed get the column (old rows stay '')."""
        async with self.db.execute("PRAGMA table_info(messages)") as cur:
            cols = {r["name"] for r in await cur.fetchall()}
        if "author_hash" not in cols:
            await self.db.execute("ALTER TABLE messages ADD COLUMN author_hash TEXT NOT NULL DEFAULT ''")
        await self.db.execute("CREATE INDEX IF NOT EXISTS messages_author ON messages(author_hash)")

    async def close(self) -> None:
        if self.db:
            await self.db.close()

    # threads -------------------------------------------------------------
    async def create_thread(self, thread_id: int, channel: str, author: str) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO threads(thread_id, channel, author_hash, created_at) VALUES (?,?,?,?)",
            (thread_id, channel, author, time.time()),
        )
        await self.db.commit()

    async def get_thread(self, thread_id: int) -> ThreadRow | None:
        async with self.db.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)) as cur:
            row = await cur.fetchone()
        return ThreadRow(**dict(row)) if row else None

    async def update_thread(self, thread_id: int, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE threads SET {cols} WHERE thread_id=?", (*fields.values(), thread_id))
        await self.db.commit()

    async def incr_bot_turns(self, thread_id: int) -> int:
        await self.db.execute("UPDATE threads SET bot_turns = bot_turns + 1 WHERE thread_id=?", (thread_id,))
        await self.db.commit()
        row = await self.get_thread(thread_id)
        return row.bot_turns if row else 0

    async def threads_by_author_since(self, author: str, since: float) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) FROM threads WHERE author_hash=? AND created_at>=?", (author, since)
        ) as cur:
            return (await cur.fetchone())[0]

    # messages ------------------------------------------------------------
    async def add_message(self, thread_id: int, role: str, content_masked: str, author: str = "") -> None:
        await self.db.execute(
            "INSERT INTO messages(thread_id, role, content_masked, created_at, author_hash) VALUES (?,?,?,?,?)",
            (thread_id, role, content_masked, time.time(), author),
        )
        await self.db.commit()

    async def history(self, thread_id: int) -> list[tuple[str, str]]:
        async with self.db.execute(
            "SELECT role, content_masked FROM messages WHERE thread_id=? ORDER BY id", (thread_id,)
        ) as cur:
            return [(r["role"], r["content_masked"]) for r in await cur.fetchall()]

    # usage ---------------------------------------------------------------
    async def record_usage(self, thread_id: int | None, u: dict) -> None:
        await self.db.execute(
            "INSERT INTO usage(thread_id, model, input_tokens, cache_read_tokens, cache_write_tokens,"
            " output_tokens, cost_usd, latency_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                thread_id,
                u.get("model"),
                u.get("input_tokens", 0),
                u.get("cache_read_tokens", 0),
                u.get("cache_write_tokens", 0),
                u.get("output_tokens", 0),
                u.get("cost_usd", 0.0),
                u.get("latency_ms", 0),
                time.time(),
            ),
        )
        await self.db.commit()

    async def spend_since(self, since: float) -> float:
        async with self.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM usage WHERE created_at>=?", (since,)) as cur:
            return float((await cur.fetchone())[0])

    # memory proposals ----------------------------------------------------
    async def add_proposal(self, channel: str, text: str, source: str, source_link: str, proposed_by: str) -> int:
        cur = await self.db.execute(
            "INSERT INTO memory_proposals(channel, text, source, source_link, proposed_by_hash, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (channel, text, source, source_link, proposed_by, time.time()),
        )
        await self.db.commit()
        return cur.lastrowid

    async def get_proposal(self, pid: int) -> dict | None:
        async with self.db.execute("SELECT * FROM memory_proposals WHERE id=?", (pid,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def decide_proposal(self, pid: int, status: str, decided_by: str, text: str | None = None) -> bool:
        """Set a pending proposal to approved/rejected. False if it was already decided."""
        sets = "status=?, decided_by_hash=?, decided_at=?" + (", text=?" if text is not None else "")
        args = [status, decided_by, time.time()] + ([text] if text is not None else [])
        cur = await self.db.execute(
            f"UPDATE memory_proposals SET {sets} WHERE id=? AND status='pending'", (*args, pid)
        )
        await self.db.commit()
        return cur.rowcount == 1

    # spam ----------------------------------------------------------------
    async def add_spam_flag(self, channel_id: int, message_id: int, author: str, score: int, level: str,
                            reasons: list[str], action: str) -> int:
        cur = await self.db.execute(
            "INSERT INTO spam_flags(channel_id, message_id, author_hash, score, level, reasons, action, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (channel_id, message_id, author, score, level, "\n".join(reasons), action, time.time()),
        )
        await self.db.commit()
        return cur.lastrowid

    async def note_spam_action(self, message_id: int, action: str) -> None:
        await self.db.execute(
            "UPDATE spam_flags SET action = trim(action || ' ' || ?) WHERE message_id=?", (action, message_id)
        )
        await self.db.commit()

    # privacy: opt-out, deletion, retention ---------------------------------
    async def opted_out(self) -> set[str]:
        async with self.db.execute("SELECT author_hash FROM opt_outs") as cur:
            return {r[0] for r in await cur.fetchall()}

    async def set_opt_out(self, author: str, opted_out: bool) -> None:
        if opted_out:
            await self.db.execute("INSERT OR IGNORE INTO opt_outs(author_hash, created_at) VALUES (?,?)",
                                  (author, time.time()))
        else:
            await self.db.execute("DELETE FROM opt_outs WHERE author_hash=?", (author,))
        await self.db.commit()

    async def forget(self, author: str) -> dict[str, int]:
        """Delete what we hold about one person (by hash). Threads they started lose their whole stored history,
        because the bot's replies there restate their question. Moderation records (score + reasons, no message
        text) are kept until the moderation retention window, like any other spam flag."""
        db = self.db
        started = "SELECT thread_id FROM threads WHERE author_hash=?"
        cur = await db.execute(f"DELETE FROM messages WHERE author_hash=? OR thread_id IN ({started})", (author, author))
        messages = cur.rowcount
        cur = await db.execute(
            "UPDATE threads SET problem_summary='', escalate_reason='' WHERE author_hash=?", (author,))
        threads = cur.rowcount
        cur = await db.execute(
            "DELETE FROM memory_proposals WHERE proposed_by_hash=? AND status!='approved'", (author,))
        proposals = cur.rowcount
        # approved entries are staff-reviewed facts that live in memory/*.md; only drop the link to the person
        await db.execute("UPDATE memory_proposals SET proposed_by_hash='' WHERE proposed_by_hash=?", (author,))
        await db.commit()
        return {"messages": messages, "threads": threads, "proposals": proposals}

    async def purge(self, messages_days: int, moderation_days: int, now: float | None = None) -> dict[str, int]:
        """Retention: drop stored message text and AI summaries after `messages_days`, spam flags after
        `moderation_days`. Usage rows hold no content and are kept for cost tracking."""
        now = now or time.time()
        msg_cut, mod_cut = now - messages_days * DAY, now - moderation_days * DAY
        db = self.db
        cur = await db.execute("DELETE FROM messages WHERE created_at<?", (msg_cut,))
        messages = cur.rowcount
        cur = await db.execute(
            "UPDATE threads SET problem_summary='', escalate_reason='' WHERE created_at<? "
            "AND (problem_summary!='' OR escalate_reason!='')", (msg_cut,))
        threads = cur.rowcount
        cur = await db.execute(
            "DELETE FROM memory_proposals WHERE status!='approved' AND created_at<?", (msg_cut,))
        proposals = cur.rowcount
        cur = await db.execute("DELETE FROM spam_flags WHERE created_at<?", (mod_cut,))
        flags = cur.rowcount
        await db.commit()
        return {"messages": messages, "threads": threads, "proposals": proposals, "spam_flags": flags}
