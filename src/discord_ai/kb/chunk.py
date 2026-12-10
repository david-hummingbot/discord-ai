"""Chunk records and a heading-aware markdown splitter."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field

MAX_CHARS = 3200   # ~800 tokens: big enough to keep a procedure together, small enough to rank precisely
MIN_CHARS = 400    # merge tiny sections into the next one


@dataclass
class Chunk:
    source: str              # docs | condor | release_notes | blog | archive
    doc_key: str             # page id (for read_doc) or card id
    url: str
    title: str               # "Page title › Section"
    text: str
    component: str = ""      # install | client | gateway | condor | hummingbot-api | ...
    date: str = ""           # ISO date (release notes, archive cards)
    version: str = ""        # Hummingbot version current at `date`
    trust: str = ""          # archive only: A | B
    stale: bool = False
    meta: dict = field(default_factory=dict)

    @property
    def text_hash(self) -> str:
        return hashlib.sha1(f"{self.title}\n{self.text}".encode()).hexdigest()

    def embed_text(self) -> str:
        return f"{self.title}\n{self.text}"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, line: str) -> "Chunk":
        return cls(**json.loads(line))


_HEADING = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def _sections(md: str) -> list[tuple[list[str], str]]:
    """Split on headings (outside code fences). Returns [(heading path, body)]."""
    path: list[str] = []
    out: list[tuple[list[str], str]] = []
    buf: list[str] = []
    in_fence = False

    def flush():
        body = "\n".join(buf).strip()
        if body:
            out.append((list(path), body))
        buf.clear()

    for line in md.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        m = None if in_fence else _HEADING.match(line)
        if m:
            flush()
            level = len(m.group(1))
            path[:] = path[: level - 1] + [m.group(2).strip()]
            continue
        buf.append(line)
    flush()
    return out


def _split_long(body: str, limit: int) -> list[str]:
    """Split an oversized section on blank lines (never inside a code fence)."""
    parts, cur, size, in_fence = [], [], 0, False
    for para in re.split(r"(\n\s*\n)", body):
        fences = sum(1 for ln in para.splitlines() if _FENCE.match(ln))
        if size + len(para) > limit and cur and not in_fence:
            parts.append("".join(cur).strip())
            cur, size = [], 0
        cur.append(para)
        size += len(para)
        if fences % 2:
            in_fence = not in_fence
    if cur and "".join(cur).strip():
        parts.append("".join(cur).strip())
    # a single paragraph can still be huge (e.g. a long code block): hard-cut it
    return [p[i:i + limit] for p in parts for i in range(0, len(p), limit)]


def split_markdown(md: str, page_title: str, max_chars: int = MAX_CHARS) -> list[tuple[str, str]]:
    """Markdown page -> [(title, text)]. Small neighbouring sections are merged; big ones split on paragraphs."""
    pieces: list[tuple[str, str]] = []
    pending_title, pending = "", ""
    for path, body in _sections(md):
        heads = [h for h in path if h.strip() and h.strip() != page_title]
        title = " › ".join([page_title, *heads[-2:]]) if heads else page_title
        if pending and len(pending) + len(body) > max_chars:
            pieces.append((pending_title, pending))
            pending_title, pending = "", ""
        if not pending:
            pending_title = title
        heading_line = f"## {heads[-1]}\n" if heads and pending else ""
        pending = f"{pending}\n\n{heading_line}{body}".strip()
        if len(pending) >= MIN_CHARS and len(pending) > max_chars * 0.6:
            pieces.append((pending_title, pending))
            pending_title, pending = "", ""
    if pending:
        pieces.append((pending_title or page_title, pending))
    out = []
    for title, text in pieces:
        for part in _split_long(text, max_chars) if len(text) > max_chars else [text]:
            out.append((title, part))
    return out
