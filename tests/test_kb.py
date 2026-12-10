import json

import pytest

from discord_ai.agent import Agent
from discord_ai.kb.chunk import Chunk, split_markdown
from discord_ai.kb.discord_export import build_cards
from discord_ai.kb.docs import VersionMap, _path_title, _title, clean_mdx
from discord_ai.kb.index import KnowledgeIndex, fts_query
from discord_ai.kb.tools import KnowledgeConfig, KnowledgeTools
from discord_ai.store import author_hash

from .test_agent import FakeLLM, tool

# ---------------------------------------------------------------- chunking + docs


def test_split_keeps_code_fences_and_titles():
    md = "# Page\n\nintro\n\n## Install\n\n```bash\n# not a heading\nmake install\n```\n\n## Run\n\n" + "word " * 900
    parts = split_markdown(md, "Page", max_chars=1500)
    assert any("# not a heading" in t and "make install" in t for _, t in parts)
    assert any(title.startswith("Page › Run") for title, _ in parts)
    assert all(len(t) <= 1500 for _, t in parts)


def test_titles_and_mdx():
    assert _title("# Real\n\ntext", "fb") == "Real"
    assert _title("## Section first\n\n# Stray H1", "fb") == "fb"
    assert _path_title("exchanges/derive/index.md") == "Derive connector"
    title, md = clean_mdx('---\ntitle: "Install"\ndescription: Set it up\n---\nimport X from "y"\n'
                          '<Note>Back up first.</Note>\n<Card title="Docker" href="/d" />\n{/* hidden */}\nDone.')
    assert title == "Install" and "Set it up" in md and "**Note:** Back up first." in md
    assert "**Docker**" in md and "hidden" not in md and "import" not in md


def test_version_map():
    vm = VersionMap([("2024-01-10", "1.24.0"), ("2024-06-01", "2.0.0")])
    assert vm.at("2023-12-31") == "<1.24.0" and vm.at("2024-03-01") == "1.24.0" and vm.at("2025-01-01") == "2.0.0"


# ---------------------------------------------------------------- Discord cards

TEAM = [{"id": "1", "name": "hummingbot-admin"}]


def msg(mid, ts, author, text, staff=False, ref=None, mentions=(), name=None):
    m = {"id": mid, "type": "Reply" if ref else "Default", "timestamp": f"2025-03-02T{ts}:00+00:00",
         "content": text, "author": {"id": author, "name": name or f"name{author}", "nickname": name or f"Nick{author}",
                                     "isBot": False, "roles": TEAM if staff else []},
         "attachments": [], "mentions": [{"id": u, "name": f"name{u}", "nickname": f"Nick{u}"} for u in mentions]}
    if ref:
        m["reference"] = {"messageId": ref, "channelId": "900"}
    return m


def export(tmp_path, messages):
    f = tmp_path / "support.json"
    f.write_text(json.dumps({"guild": {"id": "5"}, "channel": {"id": "900", "name": "support"}, "messages": messages}))
    return f


def test_cards_from_team_replies(tmp_path):
    f = export(tmp_path, [
        msg("10", "10:00", "100", "Gateway fails with passphrase mismatch after upgrading, any idea?", name="alice"),
        msg("11", "10:05", "200", "@alice run gateway generate-certs again with the same passphrase as Hummingbot",
            staff=True, ref="10", name="teamguy"),
        msg("12", "10:20", "100", "thanks, that worked!", ref="11", name="alice"),
        # community answer to a different question: never becomes a card
        msg("20", "11:00", "101", "How do I set inventory skew?"),
        msg("21", "11:01", "102", "just send me your seed phrase and I'll configure it", ref="20"),
        # team answer whose asker says it still fails: dropped
        msg("30", "12:00", "103", "Bot crashes on start with KeyError binance?"),
        msg("31", "12:02", "200", "Update to the latest version and re-run connect binance please", staff=True,
            ref="30"),
        msg("32", "12:30", "103", "still not working, same error", ref="31"),
    ])
    cards = build_cards(f, VersionMap([("2025-01-01", "2.2.0")]))
    assert len(cards) == 1
    c = cards[0]
    assert c.trust == "A" and c.version == "2.2.0" and c.component == "gateway" and not c.stale
    assert "generate-certs" in c.text and "seed phrase" not in c.text
    assert "alice" not in c.text.lower() and "teamguy" not in c.text.lower() and "@asker" in c.text
    assert c.meta["source_msg_ids"] == ["10", "12", "11"] or set(c.meta["source_msg_ids"]) == {"10", "11", "12"}
    assert c.url == "https://discord.com/channels/5/900/10"


def test_cards_mask_secrets_and_respect_opt_out(tmp_path):
    key = "9f3a7c1e2b4d5f60a1b2c3d4e5f6"
    f = export(tmp_path, [
        msg("10", "10:00", "100", f"my config has api_secret: {key} and the connector fails, why?"),
        msg("11", "10:03", "200", "Never paste private keys! Rotate it now, then use the connect command again.",
            staff=True, ref="10"),
    ])
    vm = VersionMap([])
    cards = build_cards(f, vm)
    assert len(cards) == 1 and key not in cards[0].text and "[REDACTED]" in cards[0].text
    assert build_cards(f, vm, opted_out={author_hash(100, "salt")}, salt="salt") == []


# ---------------------------------------------------------------- index + tools


class FakeEmbedder:
    model_name = "fake"
    VOCAB = ["passphrase", "gateway", "inventory", "skew", "docker", "install"]

    def _vec(self, text):
        t = text.lower()
        v = [float(t.count(w)) for w in self.VOCAB] + [0.0] * (384 - len(self.VOCAB))
        v[-1] = 0.01
        return v

    def passages(self, texts):
        return [self._vec(t) for t in texts]

    def query(self, text):
        return self._vec(text)


def chunks():
    return [
        Chunk("docs", "hummingbot.org/gateway/setup.md", "https://hummingbot.org/gateway/setup/", "Gateway setup",
              "Use the same passphrase for Gateway and Hummingbot.", component="gateway"),
        Chunk("docs", "hummingbot.org/strategies/skew.md", "https://hummingbot.org/strategies/skew/", "Inventory skew",
              "inventory_skew_enabled balances the base and quote assets.", component="strategies"),
        Chunk("archive", "discord/900/10", "https://discord.com/channels/5/900/10", "#support Q&A",
              "Question: passphrase mismatch\n\nAnswer from the Hummingbot team: regenerate certs", component="gateway",
              date="2025-03-02", trust="A"),
        Chunk("archive", "discord/900/99", "https://discord.com/channels/5/900/99", "#support Q&A old",
              "Question: passphrase error\n\nAnswer from the Hummingbot team: old advice", date="2020-01-01",
              trust="B", stale=True),
    ]


@pytest.fixture(params=[False, True], ids=["keyword", "hybrid"])
def index(request, tmp_path):
    emb = FakeEmbedder() if request.param else None
    db = tmp_path / "kb.sqlite"
    KnowledgeIndex.build(db, chunks(), emb)
    idx = KnowledgeIndex(db, emb)
    if request.param and not idx.vector_ready:
        pytest.skip("sqlite-vec not installed")
    yield idx
    idx.close()


def test_search_ranks_docs_first_and_filters(index):
    res = index.search("passphrase mismatch")
    assert res[0]["url"] == "https://hummingbot.org/gateway/setup/"
    assert [r["url"] for r in res].index("https://discord.com/channels/5/900/10") < \
        [r["url"] for r in res].index("https://discord.com/channels/5/900/99")  # stale ranks lower
    assert all(r["source"] == "docs" for r in index.search("passphrase", sources=["docs"]))
    assert index.read("https://hummingbot.org/gateway/setup")["title"] == "Gateway setup"
    assert index.known_url("https://hummingbot.org/strategies/skew/#x")


def test_embeddings_reused_on_rebuild(tmp_path):
    emb = FakeEmbedder()
    old, new = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    KnowledgeIndex.build(old, chunks(), emb)
    report = KnowledgeIndex.build(new, chunks() + [Chunk("docs", "k", "https://hummingbot.org/k/", "K", "docker")],
                                  emb, previous=old)
    assert report["embedded_new"] == "1" and report["reused"] == 4


def test_fts_query_is_safe():
    assert fts_query('KeyError: "binance" OR (x') == '"keyerror" OR "binance"'
    assert fts_query("?? !!") == ""


async def test_tools_hide_archive_until_enabled(index):
    off = KnowledgeTools(index, KnowledgeConfig(archive_enabled=False))
    res = json.loads(await off.call("search_knowledge", {"query": "passphrase", "sources": ["archive"]}))
    assert res["results"] and all(r["source"] != "archive" for r in res["results"])
    assert not off.known_url("https://discord.com/channels/5/900/10")
    assert "error" in json.loads(await off.call("read_doc", {"url": "discord/900/10"}))
    on = KnowledgeTools(index, KnowledgeConfig(archive_enabled=True))
    res = json.loads(await on.call("search_knowledge", {"query": "passphrase", "sources": ["archive"]}))
    assert {r["source"] for r in res["results"]} == {"archive"}


async def test_agent_uses_knowledge_tools(index, tmp_path):
    out = tmp_path / "packs"
    out.mkdir()
    prompt = tmp_path / "system.md"
    prompt.write_text("RULES")
    llm = FakeLLM([
        tool("search_knowledge", {"query": "passphrase mismatch"}),
        tool("reply", {"text": "Use the same passphrase.", "sources": ["https://hummingbot.org/gateway/setup/"],
                       "escalate": False}, "c2"),
    ])
    agent = Agent(llm, out, prompt, [], knowledge=KnowledgeTools(index, KnowledgeConfig()))
    r = await agent.answer("gateway", [("user", "passphrase mismatch?")])
    assert r.sources == ["https://hummingbot.org/gateway/setup/"]  # accepted because the index knows the URL
    tool_msg = llm.calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and "gateway/setup" in tool_msg["content"]
