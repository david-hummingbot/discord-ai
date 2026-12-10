"""Docs sources: hummingbot.org (repo hummingbot-site, mkdocs) and condor.hummingbot.org (repo condor-docs, Mintlify).

Each page becomes heading-sized chunks that keep the page's public URL, so the bot can cite it.
"""

from __future__ import annotations

import bisect
import datetime as dt
import json
import logging
import re
from pathlib import Path

from ..packs import clean_markdown
from .chunk import Chunk, split_markdown

log = logging.getLogger(__name__)

HB_SITE = "https://hummingbot.org"
CONDOR_SITE = "https://condor.hummingbot.org"
CONDOR_LLMS_FULL = f"{CONDOR_SITE}/llms-full.txt"

# first path segment on hummingbot.org -> component
HB_COMPONENTS = {
    "installation": "install", "client": "client", "strategies": "strategies", "connectors": "connectors",
    "exchanges": "connectors", "gateway": "gateway", "dashboard": "dashboard", "hummingbot-api": "hummingbot-api",
    "mcp": "hummingbot-api", "condor": "condor", "troubleshooting": "troubleshooting", "faq": "troubleshooting",
    "academy": "trading", "glossary": "trading", "quants-lab": "quants-lab", "release-notes": "release_notes",
    "blog": "blog",
}
SKIP_DIRS = {"includes", "assets"}


def _title(md: str, fallback: str) -> str:
    """The page's H1 if the page opens with one; otherwise the fallback (pages often start at ## sections and only
    have a stray H1 further down)."""
    m = re.search(r"^(#{1,6})\s+(.+)$", md, re.M)
    if m and m.group(1) == "#":
        return re.sub(r"[*_`]", "", m.group(2)).strip()
    return fallback


def _path_title(rel: str) -> str:
    parts = rel.removesuffix(".md").split("/")
    name = parts[-2] if parts[-1] == "index" and len(parts) > 1 else parts[-1]
    title = name.replace("-", " ").replace("_", " ").title()
    if parts[0] in ("exchanges", "connectors") and len(parts) > 1:
        title = f"{title} connector"
    return title


# ---------------------------------------------------------------- hummingbot.org
def _hb_url(rel: str) -> str:
    rel = re.sub(r"(^|/)index\.md$", r"\1", rel)
    rel = re.sub(r"\.md$", "/", rel)
    return f"{HB_SITE}/{rel}"


_RELEASED = re.compile(r"Released on\s+([A-Z][a-z]+ \d{1,2},? \d{4})")


def release_dates(site_root: Path) -> list[tuple[str, str]]:
    """[(iso date, version)] from docs/release-notes/<version>.md, oldest first."""
    out = []
    for f in (site_root / "docs" / "release-notes").glob("*.md"):
        m = _RELEASED.search(f.read_text(errors="replace")[:2000])
        if m and re.fullmatch(r"\d+\.\d+\.\d+", f.stem):
            try:
                d = dt.datetime.strptime(m.group(1).replace(",", ""), "%B %d %Y").date()
            except ValueError:
                continue
            out.append((d.isoformat(), f.stem))
    return sorted(out)


class VersionMap:
    """Which Hummingbot release was current on a given date. Before the first known release: '<first'."""

    def __init__(self, releases: list[tuple[str, str]]):
        self.dates = [d for d, _ in releases]
        self.versions = [v for _, v in releases]

    def at(self, iso_date: str) -> str:
        i = bisect.bisect_right(self.dates, iso_date[:10])
        if not self.versions:
            return ""
        return self.versions[i - 1] if i else f"<{self.versions[0]}"


def load_hummingbot_site(root: Path) -> list[Chunk]:
    docs = root / "docs"
    releases = dict((v, d) for d, v in release_dates(root))
    chunks: list[Chunk] = []
    for f in sorted(docs.rglob("*.md")):
        rel = f.relative_to(docs).as_posix()
        if rel.split("/")[0] in SKIP_DIRS:
            continue
        raw = f.read_text(errors="replace")
        md = clean_markdown(raw)
        if len(md.strip()) < 80:
            continue
        top = rel.split("/")[0].removesuffix(".md")
        component = HB_COMPONENTS.get(top, "general")
        source = {"release-notes": "release_notes", "blog": "blog"}.get(top, "docs")
        title = _title(md, _path_title(rel))
        date = releases.get(f.stem, "") if source == "release_notes" else ""
        if source == "blog":
            m = re.search(r"^date:\s*['\"]?(\d{4}-\d{2}-\d{2})", raw, re.M)
            date = m.group(1) if m else ""
        url = _hb_url(rel)
        for title_i, text in split_markdown(md, title):
            chunks.append(Chunk(source=source, doc_key=f"hummingbot.org/{rel}", url=url, title=title_i, text=text,
                                component=component, date=date, version=f.stem if source == "release_notes" else ""))
    return chunks


# ---------------------------------------------------------------- condor.hummingbot.org
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_CALLOUT = re.compile(r"<(Note|Warning|Tip|Info|Check|Danger)\b[^>]*>", re.I)
_SELF_CLOSING_TITLED = re.compile(r"<(?:Card|Step|Tab|Accordion|Update)\b[^>]*?title=\"([^\"]+)\"[^>]*?/?>")
_JSX_TAG = re.compile(r"</?[A-Z][A-Za-z0-9.]*\b[^>]*?/?>")
_HTML_TAG = re.compile(r"</?(?:img|br|div|span|iframe|video|source|p|a|figure|figcaption)\b[^>]*?/?>", re.I)
_JSX_COMMENT = re.compile(r"\{/\*.*?\*/\}", re.S)
_IMPORT = re.compile(r"^(?:import|export)\s.*$", re.M)


def clean_mdx(text: str) -> tuple[str, str]:
    """Mintlify MDX -> (title, plain markdown). Callouts become bold labels; other components keep their text."""
    title, desc = "", ""
    m = _FRONT.match(text)
    if m:
        for line in m.group(1).splitlines():
            k, _, v = line.partition(":")
            v = v.strip().strip("'\"")
            if k.strip() == "title":
                title = v
            elif k.strip() == "description":
                desc = v
        text = text[m.end():]
    text = _JSX_COMMENT.sub("", text)
    text = _IMPORT.sub("", text)
    text = _CALLOUT.sub(lambda mm: f"**{mm.group(1).capitalize()}:** ", text)
    text = _SELF_CLOSING_TITLED.sub(lambda mm: f"\n**{mm.group(1)}**\n", text)
    text = _JSX_TAG.sub("", text)
    text = _HTML_TAG.sub("", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    body = (f"{desc}\n\n" if desc else "") + text
    return title, re.sub(r"\n{3,}", "\n\n", body).strip() + "\n"


def _nav_pages(node) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [p for x in node for p in _nav_pages(x)]
    if isinstance(node, dict):
        return [p for k, v in node.items() if k in ("pages", "groups", "tabs", "navigation", "anchors") for p in _nav_pages(v)]
    return []


def load_condor_docs(root: Path, llms_full: str | None = None) -> list[Chunk]:
    """Pages listed in docs.json navigation, from the repo's .mdx files. The API reference is generated from
    OpenAPI specs (no .mdx in the repo), so those pages come from the site's llms-full.txt when it's supplied."""
    nav = json.loads((root / "docs.json").read_text()).get("navigation", {})
    pages = list(dict.fromkeys(_nav_pages(nav)))
    chunks: list[Chunk] = []
    seen: set[str] = set()
    for page in pages:
        f = next((root / f"{page}{ext}" for ext in (".mdx", ".md") if (root / f"{page}{ext}").exists()), None)
        if f is None:
            continue
        title, md = clean_mdx(f.read_text(errors="replace"))
        title = title or page.split("/")[-1].replace("-", " ").title()
        seen.add(page)
        for title_i, text in split_markdown(md, title):
            chunks.append(Chunk(source="condor", doc_key=f"condor.hummingbot.org/{page}", url=f"{CONDOR_SITE}/{page}",
                                title=title_i, text=text, component="condor"))
    if llms_full:
        for title, url, body in _llms_full_pages(llms_full):
            page = url.removeprefix(CONDOR_SITE + "/")
            if page in seen or not page.startswith("api-reference"):
                continue
            seen.add(page)
            for title_i, text in split_markdown(body, title):
                chunks.append(Chunk(source="condor", doc_key=f"condor.hummingbot.org/{page}", url=url, title=title_i,
                                    text=text, component="hummingbot-api"))
    log.info("condor: %d nav pages, %d chunks", len(seen), len(chunks))
    return chunks


def _llms_full_pages(text: str):
    parts = re.split(r"\n(?=# .+\nSource: https?://)", "\n" + text)
    for p in parts:
        m = re.match(r"# (.+)\nSource: (\S+)\n", p.strip("\n") + "\n")
        if m:
            yield m.group(1).strip(), m.group(2).strip().rstrip("/"), p.strip()[m.end():]
