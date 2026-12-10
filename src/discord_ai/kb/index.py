"""The knowledge index: one SQLite file with FTS5 (keyword) + sqlite-vec (embedding) search, merged by rank fusion.

Keyword search finds exact error strings and config keys; embeddings find paraphrases ("bot won't start" ~
"strategy stuck on init"). Results from both lists are merged with reciprocal rank fusion, then weighted by source
(docs first), a small boost for the asker's component, and a penalty for stale archive cards.

If fastembed / sqlite-vec aren't installed or the model can't load, search falls back to keyword-only.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import sqlite3
import struct
from collections.abc import Iterable
from pathlib import Path

from .chunk import Chunk

log = logging.getLogger(__name__)

EMBED_MODEL = "BAAI/bge-small-en-v1.5"
DIM = 384
RRF_K = 60
SOURCE_WEIGHT = {"docs": 1.0, "condor": 1.0, "release_notes": 0.85, "archive": 0.75, "blog": 0.6, "news": 0.7}
DEFAULT_SOURCES = ("docs", "condor", "release_notes", "archive", "blog")
STALE_PENALTY = 0.5
COMPONENT_BOOST = 1.15
VERSION_BOOST = 1.6          # release notes of a version the query names ("what changed in 2.18")
_VERSION = re.compile(r"\bv?(\d+\.\d+)(?:\.\d+)?\b")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY, source TEXT NOT NULL, doc_key TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
  text TEXT NOT NULL, component TEXT, date TEXT, version TEXT, trust TEXT, stale INTEGER NOT NULL DEFAULT 0,
  meta TEXT, text_hash TEXT NOT NULL, embedding BLOB
);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_key);
CREATE INDEX IF NOT EXISTS chunks_source ON chunks(source);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(title, text, content='chunks', content_rowid='id',
  tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS kb_meta(key TEXT PRIMARY KEY, value TEXT);
"""


def _pack(v) -> bytes:
    return struct.pack(f"{DIM}f", *v)


class Embedder:
    """fastembed wrapper. bge models want a query instruction prefix; `query_embed` adds it."""

    def __init__(self, model: str = EMBED_MODEL):
        from fastembed import TextEmbedding  # optional dependency (extra "kb")

        self.model_name = model
        self.model = TextEmbedding(model)

    def passages(self, texts: list[str], batch: int = 64) -> list[list[float]]:
        return [list(map(float, v)) for v in self.model.embed(texts, batch_size=batch)]

    def query(self, text: str) -> list[float]:
        return list(map(float, next(iter(self.model.query_embed(text)))))


def try_embedder(model: str = EMBED_MODEL) -> Embedder | None:
    try:
        return Embedder(model)
    except Exception as e:  # missing extra, no network for the first model download, ...
        log.warning("embeddings unavailable (%s); keyword search only", e)
        return None


def _connect(path: Path | str) -> tuple[sqlite3.Connection, bool]:
    con = sqlite3.connect(str(path), check_same_thread=False)
    con.row_factory = sqlite3.Row
    vec = False
    try:
        import sqlite_vec

        con.enable_load_extension(True)
        sqlite_vec.load(con)
        con.enable_load_extension(False)
        vec = True
    except Exception as e:
        log.warning("sqlite-vec unavailable (%s); keyword search only", e)
    return con, vec


_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
_STOP = set("a an and are as at be but by can do does for from how i if in is it its me my of on or so that the "
            "this to was what when where which who why will with you your hi hello please thanks any there get "
            "getting got have has im".split())


def fts_query(text: str) -> str:
    """Free text -> FTS5 OR-query of quoted terms (quoting makes punctuation in error strings safe)."""
    terms = []
    for w in _WORD.findall(text):
        w = w.strip(".-").lower()
        if len(w) > 1 and w not in _STOP:
            terms.append('"' + w.replace('"', "") + '"')
    return " OR ".join(dict.fromkeys(terms[:40]))


class KnowledgeIndex:
    def __init__(self, path: Path | str, embedder: Embedder | None = None):
        self.path = Path(path)
        self.con, self.vec = _connect(self.path)
        self.embedder = embedder
        row = self.con.execute("SELECT value FROM kb_meta WHERE key='embed_model'").fetchone() \
            if self._has_table("kb_meta") else None
        self.model_name = row[0] if row else ""

    def _has_table(self, name: str) -> bool:
        return self.con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None

    @property
    def vector_ready(self) -> bool:
        return self.vec and self.embedder is not None and self._has_table("chunks_vec")

    # ------------------------------------------------------------------ build
    @classmethod
    def build(cls, path: Path, chunks: Iterable[Chunk], embedder: Embedder | None, previous: Path | None = None,
              progress=None) -> dict:
        """Write a fresh index to `path` (callers build to a temp file and rename). Embeddings for unchanged text
        are reused from `previous`, so nightly rebuilds only embed what changed."""
        chunks = list(chunks)
        path.unlink(missing_ok=True)
        con, vec = _connect(path)
        con.executescript(SCHEMA)
        cache: dict[str, bytes] = {}
        if previous and previous.exists():
            old = sqlite3.connect(str(previous))
            try:
                model = old.execute("SELECT value FROM kb_meta WHERE key='embed_model'").fetchone()
                if model and embedder and model[0] == embedder.model_name:
                    cache = {h: e for h, e in old.execute("SELECT text_hash, embedding FROM chunks WHERE embedding IS NOT NULL")}
            except sqlite3.Error:
                pass
            old.close()
        hashes = [c.text_hash for c in chunks]
        embeddings: list[bytes | None] = [cache.get(h) for h in hashes]
        todo = [i for i, e in enumerate(embeddings) if e is None]
        if embedder and todo:
            step = 512
            for s in range(0, len(todo), step):
                part = todo[s:s + step]
                for i, v in zip(part, embedder.passages([chunks[i].embed_text() for i in part]), strict=True):
                    embeddings[i] = _pack(v)
                if progress:
                    progress(min(s + step, len(todo)), len(todo))
        rows = [(i + 1, c.source, c.doc_key, c.url, c.title, c.text, c.component, c.date, c.version, c.trust,
                 int(c.stale), json.dumps(c.meta), hashes[i], embeddings[i]) for i, c in enumerate(chunks)]
        con.executemany("INSERT INTO chunks(id, source, doc_key, url, title, text, component, date, version, trust,"
                        " stale, meta, text_hash, embedding) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")
        if vec and embedder:
            con.execute(f"CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[{DIM}] distance_metric=cosine)")
            con.executemany("INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)",
                            [(r[0], r[13]) for r in rows if r[13] is not None])
        counts: dict[str, int] = {}
        for c in chunks:
            counts[c.source] = counts.get(c.source, 0) + 1
        meta = {"embed_model": embedder.model_name if embedder else "", "built_at": dt.datetime.now(dt.UTC).isoformat(),
                "counts": json.dumps(counts), "embedded_new": str(len(todo) if embedder else 0)}
        con.executemany("INSERT OR REPLACE INTO kb_meta(key, value) VALUES (?, ?)", meta.items())
        con.commit()
        con.execute("VACUUM")
        con.close()
        return {"chunks": len(chunks), "by_source": counts, "embedded_new": meta["embedded_new"],
                "reused": len(chunks) - len(todo) if embedder else 0}

    # ------------------------------------------------------------------ search
    def _filter_sql(self, sources: Iterable[str]) -> tuple[str, list]:
        sources = list(sources)
        return f"c.source IN ({','.join('?' * len(sources))})", sources

    def keyword(self, query: str, sources: Iterable[str], limit: int = 50) -> list[int]:
        q = fts_query(query)
        if not q:
            return []
        where, args = self._filter_sql(sources)
        sql = (f"SELECT c.id FROM chunks_fts f JOIN chunks c ON c.id = f.rowid WHERE chunks_fts MATCH ? AND {where}"
               f" ORDER BY bm25(chunks_fts, 2.0, 1.0) LIMIT ?")
        try:
            return [r[0] for r in self.con.execute(sql, [q, *args, limit])]
        except sqlite3.OperationalError as e:
            log.warning("fts query failed (%s): %r", e, q)
            return []

    def vector(self, query: str, sources: Iterable[str], limit: int = 50) -> list[int]:
        if not self.vector_ready:
            return []
        sources = set(sources)
        qv = _pack(self.embedder.query(query))
        # KNN must run on the vec0 table alone; filter by source afterwards
        ids = [r[0] for r in self.con.execute(
            "SELECT rowid FROM chunks_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance", (qv, limit * 4))]
        if not ids:
            return []
        src = dict(self.con.execute(f"SELECT id, source FROM chunks WHERE id IN ({','.join('?' * len(ids))})", ids))
        return [i for i in ids if src.get(i) in sources][:limit]

    def search(self, query: str, sources: Iterable[str] = DEFAULT_SOURCES, component: str | None = None, k: int = 6,
               per_doc: int = 2) -> list[dict]:
        sources = [s for s in sources if s in SOURCE_WEIGHT] or list(DEFAULT_SOURCES)
        versions = {m.group(1) for m in _VERSION.finditer(query)}
        scores: dict[int, float] = {}
        if versions and "release_notes" in sources:
            # make sure the named releases are candidates even if their wording differs from the query
            for v in versions:
                for (cid,) in self.con.execute(
                        "SELECT id FROM chunks WHERE source='release_notes' AND (version = ? OR version LIKE ?)",
                        (v + ".0", v + ".%")):
                    scores.setdefault(cid, 1.0 / (RRF_K + 30))
        for ranked in (self.keyword(query, sources), self.vector(query, sources)):
            for rank, cid in enumerate(ranked):
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
        if not scores:
            return []
        rows = {r["id"]: r for r in self.con.execute(
            f"SELECT * FROM chunks WHERE id IN ({','.join('?' * len(scores))})", list(scores))}
        weighted = []
        for cid, s in scores.items():
            r = rows[cid]
            w = SOURCE_WEIGHT.get(r["source"], 0.5)
            if r["stale"]:
                w *= STALE_PENALTY
            if component and r["component"] == component:
                w *= COMPONENT_BOOST
            if versions and r["source"] == "release_notes" and any(
                    (r["version"] or "").startswith(v + ".") for v in versions):
                w *= VERSION_BOOST
            weighted.append((s * w, cid))
        weighted.sort(reverse=True)
        out, per = [], {}
        for score, cid in weighted:
            r = rows[cid]
            if per.get(r["doc_key"], 0) >= per_doc:
                continue
            per[r["doc_key"]] = per.get(r["doc_key"], 0) + 1
            out.append(self._result(r, score))
            if len(out) >= k:
                break
        return out

    @staticmethod
    def _result(r: sqlite3.Row, score: float, max_chars: int = 1400) -> dict:
        d = {"source": r["source"], "title": r["title"], "url": r["url"], "text": r["text"][:max_chars],
             "score": round(score * 1000, 2)}
        for key in ("component", "date", "version", "trust"):
            if r[key]:
                d[key] = r[key]
        if r["stale"]:
            d["stale"] = True
        return d

    def read(self, ref: str, max_chars: int = 30000) -> dict:
        """Whole page (all its chunks, in order) by URL or doc key."""
        ref = ref.strip()
        rows = self.con.execute("SELECT * FROM chunks WHERE doc_key = ? OR url = ? OR url = ? ORDER BY id",
                                (ref, ref, ref.rstrip("/") + "/")).fetchall()
        if not rows:
            rows = self.con.execute("SELECT * FROM chunks WHERE url = ? ORDER BY id", (ref.rstrip("/"),)).fetchall()
        if not rows:
            return {"error": f"no page for '{ref}'"}
        first = rows[0]
        text = "\n\n".join(r["text"] for r in rows)
        return {"source": first["source"], "title": first["title"].split(" › ")[0], "url": first["url"],
                "text": text[:max_chars], "truncated": len(text) > max_chars}

    def known_url(self, url: str) -> bool:
        base = url.split("#", 1)[0].rstrip("/")
        return self.con.execute("SELECT 1 FROM chunks WHERE url IN (?, ?) LIMIT 1", (base, base + "/")).fetchone() \
            is not None

    def stats(self) -> dict:
        meta = dict(self.con.execute("SELECT key, value FROM kb_meta").fetchall())
        return {"path": str(self.path), "vector": self.vector_ready, **meta}

    def reopen(self) -> None:
        """Pick up a rebuilt file (the build replaces it atomically, so the old connection still sees the old one)."""
        self.con.close()
        self.con, self.vec = _connect(self.path)

    def close(self) -> None:
        self.con.close()
