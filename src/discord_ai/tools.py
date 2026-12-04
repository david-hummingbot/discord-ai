"""Local docs tools the agent can call: search_docs and read_doc, over the built corpus."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path

_TOKEN = re.compile(r"[a-z0-9_][a-z0-9_.\-]*", re.I)
MAX_DOC_CHARS = 30000

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "search_docs",
            "description": (
                "Keyword search over all Hummingbot docs and READMEs (hummingbot.org, condor, deploy, "
                "hummingbot-api). Use for anything not covered by the docs already in your context, or to find "
                "exact config keys, commands and error messages. Returns up to 10 hits with path, url and snippet."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "keywords or an exact error string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_doc",
            "description": "Read the full text of one doc by the `path` a search hit or <doc> tag gave.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
]


def _tokens(text: str) -> list[str]:
    return [t.lower().strip(".-") for t in _TOKEN.findall(text) if len(t) > 1]


class DocsIndex:
    def __init__(self, packs_dir: Path):
        self.root = packs_dir / "corpus"
        idx = packs_dir / "index.json"
        self.urls: dict[str, str] = json.loads(idx.read_text()) if idx.exists() else {}
        self.docs: dict[str, str] = {}
        self.tf: dict[str, Counter] = {}
        df: Counter = Counter()
        if self.root.exists():
            for f in sorted(self.root.rglob("*.md")):
                rel = f.relative_to(self.root).as_posix()
                text = f.read_text(errors="replace")
                self.docs[rel] = text
                c = Counter(_tokens(rel.replace("/", " ") + " " + text))
                self.tf[rel] = c
                df.update(c.keys())
        n = max(1, len(self.docs))
        self.idf = {t: math.log(1 + n / d) for t, d in df.items()}

    def known_url(self, url: str) -> bool:
        base = url.split("#", 1)[0].rstrip("/")
        return any(u.rstrip("/") == base for u in self.urls.values())

    def search(self, query: str, limit: int = 10) -> list[dict]:
        terms = _tokens(query)
        phrase = query.strip().lower()
        scored = []
        for rel, tf in self.tf.items():
            total = sum(tf.values()) or 1
            score = sum((tf[t] / total) * self.idf.get(t, 0) * 100 for t in terms if t in tf)
            matched = sum(1 for t in terms if t in tf)
            if not matched:
                continue
            score *= matched / len(terms)
            if len(phrase) > 8 and phrase in self.docs[rel].lower():
                score += 5
            scored.append((score, rel))
        scored.sort(reverse=True)
        return [
            {"path": rel, "url": self.urls.get(rel, ""), "snippet": self._snippet(rel, terms, phrase)}
            for _, rel in scored[:limit]
        ]

    def _snippet(self, rel: str, terms: list[str], phrase: str, width: int = 300) -> str:
        text = self.docs[rel]
        low = text.lower()
        pos = low.find(phrase) if len(phrase) > 8 else -1
        if pos < 0:
            hits = [low.find(t) for t in terms if low.find(t) >= 0]
            pos = min(hits) if hits else 0
        start = max(0, pos - width // 3)
        return re.sub(r"\s+", " ", text[start : start + width]).strip()

    def read(self, path: str) -> dict:
        path = path.strip().lstrip("/")
        if path not in self.docs:
            # tolerate a URL or a path without the repo prefix
            matches = [r for r, u in self.urls.items() if u.rstrip("/") == path.rstrip("/")] or [
                r for r in self.docs if r.endswith("/" + path) or r.endswith(path)
            ]
            if len(matches) != 1:
                return {"error": f"no unique doc for '{path}'", "candidates": matches[:5]}
            path = matches[0]
        text = self.docs[path]
        truncated = len(text) > MAX_DOC_CHARS
        return {"path": path, "url": self.urls.get(path, ""), "text": text[:MAX_DOC_CHARS], "truncated": truncated}

    def call(self, name: str, args: dict) -> str:
        if name == "search_docs":
            return json.dumps(self.search(str(args.get("query", ""))))
        if name == "read_doc":
            return json.dumps(self.read(str(args.get("path", ""))))
        return json.dumps({"error": f"unknown tool {name}"})
