"""Build per-forum knowledge packs and the searchable corpus from source repo checkouts.

Output (in packs_dir):
  <pack>.md          every doc for that forum, each wrapped as <doc path=".." url="..">..</doc>
  corpus/<path>      cleaned copy of every corpus doc (what search_docs / read_doc read)
  index.json         {path: url} for every corpus and pack doc
  report.json        token estimate per pack

Usage: python -m discord_ai.packs --sources ./sources --out packs/out [--config packs/sources.yaml]
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

import yaml


def estimate_tokens(text: str) -> int:
    return len(text) // 4


_ADMONITION = re.compile(r'^(?P<indent>\s*)(?:!!!|\?\?\?\+?)\s*(?P<kind>\w+)(?:\s+"(?P<title>[^"]*)")?\s*$')
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)(\{[^}]*\})?")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_ATTR_LIST = re.compile(r"\{\s*[.#:][^}]*\}")
_ICON = re.compile(r":(?:material|fontawesome|octicons|simple)-[\w-]+:")
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)


def clean_markdown(text: str) -> str:
    """Strip mkdocs-material syntax that is noise to an LLM; keep the prose and code."""
    text = _FRONT_MATTER.sub("", text)
    text = _HTML_COMMENT.sub("", text)
    text = _IMAGE.sub("", text)
    text = _ICON.sub("", text)
    text = _ATTR_LIST.sub("", text)
    out: list[str] = []
    dedent_from: int | None = None
    for line in text.splitlines():
        m = _ADMONITION.match(line)
        if m:
            title = m.group("title") or m.group("kind").capitalize()
            out.append(f"{m.group('indent')}**{title}:**")
            dedent_from = len(m.group("indent")) + 4
            continue
        if dedent_from is not None:
            if line.strip() == "" or line.startswith(" " * dedent_from):
                out.append(line[4:] if line.startswith(" " * dedent_from) else line)
                continue
            dedent_from = None
        out.append(line)
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def url_for(path: str, repos: dict) -> str:
    repo, _, rel = path.partition("/")
    spec = repos.get(repo, {})
    if spec.get("url") == "mkdocs":
        docs_dir = spec.get("docs_dir", "docs")
        rel = rel.removeprefix(docs_dir + "/")
        rel = re.sub(r"(^|/)index\.md$", r"\1", rel)
        rel = re.sub(r"\.md$", "/", rel)
        return f"{spec['site'].rstrip('/')}/{rel}"
    git = spec.get("git", f"https://github.com/hummingbot/{repo}").removesuffix(".git")
    return f"{git}/blob/{spec.get('branch', 'main')}/{rel}"


def _match(rel: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.replace("**/", "")) for p in patterns)


def expand(sources: Path, patterns: list[str], exclude: list[str] | None = None) -> list[str]:
    found: set[str] = set()
    for pat in patterns:
        for f in sources.glob(pat):
            if f.is_file() and f.suffix == ".md":
                found.add(f.relative_to(sources).as_posix())
        # Path.glob's "**/" needs at least one dir level on some versions; also match the top level.
        if "**/" in pat:
            for f in sources.glob(pat.replace("**/", "")):
                if f.is_file() and f.suffix == ".md":
                    found.add(f.relative_to(sources).as_posix())
    if exclude:
        found = {r for r in found if not _match(r, exclude)}
    return sorted(found)


def wrap_doc(path: str, url: str, body: str) -> str:
    return f'<doc path="{path}" url="{url}">\n{body}</doc>\n'


def build(sources: Path, out: Path, cfg: dict) -> dict:
    repos = cfg.get("repos", {})
    out.mkdir(parents=True, exist_ok=True)
    corpus_dir = out / "corpus"
    index: dict[str, str] = {}
    cache: dict[str, str] = {}

    def doc(rel: str) -> str:
        if rel not in cache:
            cache[rel] = clean_markdown((sources / rel).read_text(errors="replace"))
            index[rel] = url_for(rel, repos)
        return cache[rel]

    for rel in expand(sources, cfg.get("corpus", []), cfg.get("corpus_exclude")):
        dest = corpus_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(doc(rel))

    report: dict[str, dict] = {}
    limit = int(cfg.get("max_pack_tokens", 120000))
    errors = []
    for name, patterns in (cfg.get("packs") or {}).items():
        files = expand(sources, patterns)
        if not files:
            errors.append(f"pack {name}: no files matched")
            continue
        body = "".join(wrap_doc(rel, url_for(rel, repos), doc(rel)) for rel in files)
        # Pack docs are also readable/searchable even if outside the corpus globs.
        for rel in files:
            dest = corpus_dir / rel
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(doc(rel))
        tokens = estimate_tokens(body)
        report[name] = {"files": len(files), "tokens": tokens}
        if tokens > limit:
            errors.append(f"pack {name}: ~{tokens} tokens exceeds max_pack_tokens={limit}")
        (out / f"{name}.md").write_text(body)

    (out / "index.json").write_text(json.dumps(index, indent=1, sort_keys=True))
    (out / "report.json").write_text(json.dumps(report, indent=1))
    if errors:
        raise SystemExit("pack build failed:\n  " + "\n  ".join(errors))
    return report


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", required=True, type=Path, help="dir holding the repo checkouts")
    ap.add_argument("--out", default=Path("packs/out"), type=Path)
    ap.add_argument("--config", default=Path("packs/sources.yaml"), type=Path)
    a = ap.parse_args(argv)
    report = build(a.sources, a.out, yaml.safe_load(a.config.read_text()))
    for name, r in report.items():
        print(f"{name:20} {r['files']:4} files  ~{r['tokens']:>7} tokens", file=sys.stderr)


if __name__ == "__main__":
    main()
