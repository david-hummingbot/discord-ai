"""CLI for the knowledge index.

  python -m discord_ai.kb sync                      clone / update the docs repos into data/kb-sources
  python -m discord_ai.kb discord --export DIR      DiscordChatExporter JSON -> data/kb/cards.jsonl
  python -m discord_ai.kb build                     docs + cards -> data/kb.sqlite (embeddings reused when unchanged)
  python -m discord_ai.kb search "query" [--sources docs,condor] [--component gateway] [-k 6]
  python -m discord_ai.kb stats
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx

from .chunk import Chunk
from .discord_export import DEFAULT_STAFF_ROLES, Stats, build_cards
from .docs import CONDOR_LLMS_FULL, VersionMap, load_condor_docs, load_hummingbot_site, release_dates
from .index import DEFAULT_SOURCES, EMBED_MODEL, KnowledgeIndex, try_embedder

REPOS = {"hummingbot-site": "https://github.com/hummingbot/hummingbot-site",
         "condor-docs": "https://github.com/hummingbot/condor-docs"}


def sync(sources: Path) -> None:
    sources.mkdir(parents=True, exist_ok=True)
    for name, url in REPOS.items():
        dest = sources / name
        cmd = ["git", "-C", str(dest), "pull", "-q", "--ff-only"] if dest.exists() else \
            ["git", "clone", "-q", "--depth", "1", url, str(dest)]
        subprocess.run(cmd, check=True)
        head = subprocess.run(["git", "-C", str(dest), "log", "-1", "--format=%h %cs"], capture_output=True, text=True)
        print(f"{name}: {head.stdout.strip()}", file=sys.stderr)


def opted_out_hashes(bot_db: Path | None) -> set[str]:
    if not bot_db or not bot_db.exists():
        return set()
    con = sqlite3.connect(str(bot_db))
    try:
        return {r[0] for r in con.execute("SELECT author_hash FROM opt_outs")}
    except sqlite3.Error:
        return set()
    finally:
        con.close()


def cmd_discord(a) -> None:
    files = sorted(Path(a.export).rglob("*.json"))
    if not files:
        raise SystemExit(f"no .json files under {a.export}")
    versions = VersionMap(release_dates(a.sources / "hummingbot-site"))
    salt = os.environ.get("HASH_SALT", "")
    opted = opted_out_hashes(a.bot_db)
    if opted and not salt:
        raise SystemExit("the bot database has opt-outs: set HASH_SALT so they can be excluded")
    a.out.parent.mkdir(parents=True, exist_ok=True)
    total = Stats()
    with a.out.open("w") as fh:
        for f in files:
            st = Stats()
            cards = build_cards(f, versions, a.staff_roles.split(","), a.stale_before, opted, salt, st)
            for c in cards:
                fh.write(c.to_json() + "\n")
            print(f"{f.stem:28} messages={st.messages:6} cards={st.cards:5} confirmed={st.trust_a:4} "
                  f"dropped={st.dropped}", file=sys.stderr)
            total.messages += st.messages
            total.cards += st.cards
            total.trust_a += st.trust_a
    print(f"wrote {total.cards} cards ({total.trust_a} confirmed) from {total.messages} messages -> {a.out}",
          file=sys.stderr)


def cmd_build(a) -> None:
    chunks: list[Chunk] = load_hummingbot_site(a.sources / "hummingbot-site")
    llms = None
    if a.condor_llms_full:
        src = a.condor_llms_full
        llms = Path(src).read_text() if Path(src).exists() else httpx.get(src, timeout=60, follow_redirects=True).text
    chunks += load_condor_docs(a.sources / "condor-docs", llms)
    if a.cards.exists():
        chunks += [Chunk.from_json(line) for line in a.cards.read_text().split("\n") if line.strip()]
    else:
        print(f"no cards file at {a.cards}: building docs only", file=sys.stderr)
    embedder = None if a.no_embed else try_embedder(a.model)
    tmp = a.db.with_suffix(".building")
    a.db.parent.mkdir(parents=True, exist_ok=True)

    def progress(done, total):
        print(f"\r  embedding {done}/{total}", end="", file=sys.stderr, flush=True)

    report = KnowledgeIndex.build(tmp, chunks, embedder, previous=a.db, progress=progress)
    print(file=sys.stderr)
    tmp.replace(a.db)
    print(json.dumps(report, indent=1), file=sys.stderr)


def cmd_search(a) -> None:
    idx = KnowledgeIndex(a.db, try_embedder(a.model))
    sources = a.sources_filter.split(",") if a.sources_filter else DEFAULT_SOURCES
    for r in idx.search(a.query, sources, a.component, a.k):
        meta = " ".join(f"{k}={r[k]}" for k in ("component", "date", "version", "trust", "stale") if k in r)
        print(f"[{r['score']:6.2f}] {r['source']:13} {r['title'][:90]}\n         {r['url']}  {meta}")
        if a.show:
            print("         " + r["text"][:400].replace("\n", "\n         "))


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "WARNING"))
    ap = argparse.ArgumentParser(prog="python -m discord_ai.kb", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", type=Path, default=Path("data/kb-sources"))
    ap.add_argument("--db", type=Path, default=Path("data/kb.sqlite"))
    ap.add_argument("--model", default=EMBED_MODEL)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync")
    d = sub.add_parser("discord")
    d.add_argument("--export", required=True, help="dir with DiscordChatExporter JSON files (searched recursively)")
    d.add_argument("--out", type=Path, default=Path("data/kb/cards.jsonl"))
    d.add_argument("--staff-roles", default=",".join(DEFAULT_STAFF_ROLES), help="role names that count as the team")
    d.add_argument("--stale-before", default="2024-01-01")
    d.add_argument("--bot-db", type=Path, default=Path("data/discord-ai.sqlite"), help="for /forget-me opt-outs")
    b = sub.add_parser("build")
    b.add_argument("--cards", type=Path, default=Path("data/kb/cards.jsonl"))
    b.add_argument("--condor-llms-full", default=CONDOR_LLMS_FULL, help="URL or file; '' to skip API reference pages")
    b.add_argument("--no-embed", action="store_true", help="keyword index only")
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--sources", dest="sources_filter", default="")
    s.add_argument("--component")
    s.add_argument("-k", type=int, default=6)
    s.add_argument("--show", action="store_true", help="print text excerpts")
    sub.add_parser("stats")
    a = ap.parse_args(argv)
    if a.cmd == "sync":
        sync(a.sources)
    elif a.cmd == "discord":
        cmd_discord(a)
    elif a.cmd == "build":
        cmd_build(a)
    elif a.cmd == "search":
        cmd_search(a)
    else:
        print(json.dumps(KnowledgeIndex(a.db).stats(), indent=1))


if __name__ == "__main__":
    main()
