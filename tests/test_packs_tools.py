import json

import pytest

from discord_ai.packs import build, clean_markdown, url_for
from discord_ai.tools import DocsIndex

REPOS = {
    "hummingbot-site": {"url": "mkdocs", "site": "https://hummingbot.org", "docs_dir": "docs"},
    "condor": {"git": "https://github.com/hummingbot/condor.git", "url": "github"},
}


def test_url_for():
    assert url_for("hummingbot-site/docs/installation/condor.md", REPOS) == "https://hummingbot.org/installation/condor/"
    assert url_for("hummingbot-site/docs/condor/index.md", REPOS) == "https://hummingbot.org/condor/"
    assert url_for("hummingbot-site/docs/index.md", REPOS) == "https://hummingbot.org/"
    assert url_for("condor/README.md", REPOS) == "https://github.com/hummingbot/condor/blob/main/README.md"


def test_clean_markdown():
    src = '---\ntitle: x\n---\n# T\n![img](a.png)\n!!! tip "Help"\n    body line\n\nafter :material-arrow-right: [b](c){ .md-button }\n<!-- hidden -->'
    out = clean_markdown(src)
    assert "**Help:**" in out and "body line" in out and "\n    body" not in out
    assert "img" not in out and "hidden" not in out and "title: x" not in out
    assert ":material" not in out and ".md-button" not in out


@pytest.fixture
def built(tmp_path):
    src = tmp_path / "src"
    (src / "hummingbot-site/docs/installation").mkdir(parents=True)
    (src / "hummingbot-site/docs/installation/condor.md").write_text("# Condor\nRun `make doctor` to check.\n")
    (src / "hummingbot-site/docs/blog").mkdir()
    (src / "hummingbot-site/docs/blog/post.md").write_text("# Blog\nmake doctor gossip\n")
    (src / "condor").mkdir()
    (src / "condor/README.md").write_text("# Condor README\nDashboard on port 8088.\n")
    cfg = {
        "repos": REPOS,
        "corpus": ["hummingbot-site/docs/**/*.md"],
        "corpus_exclude": ["hummingbot-site/docs/blog/**"],
        "packs": {"condor": ["hummingbot-site/docs/installation/*.md", "condor/README.md"]},
    }
    out = tmp_path / "out"
    report = build(src, out, cfg)
    return out, report


def test_build_pack_and_corpus(built):
    out, report = built
    assert report["condor"]["files"] == 2
    pack = (out / "condor.md").read_text()
    assert '<doc path="condor/README.md" url="https://github.com/hummingbot/condor/blob/main/README.md">' in pack
    idx = json.loads((out / "index.json").read_text())
    assert "hummingbot-site/docs/blog/post.md" not in idx  # excluded from corpus
    assert (out / "corpus/condor/README.md").exists()  # pack docs are readable even outside corpus globs


def test_build_fails_when_pack_too_big(tmp_path):
    src = tmp_path / "src"
    (src / "condor").mkdir(parents=True)
    (src / "condor/README.md").write_text("x" * 1000)
    with pytest.raises(SystemExit):
        build(src, tmp_path / "out", {"repos": REPOS, "packs": {"condor": ["condor/README.md"]}, "max_pack_tokens": 10})


def test_search_and_read(built):
    out, _ = built
    idx = DocsIndex(out)
    hits = idx.search("make doctor")
    assert hits and hits[0]["path"] == "hummingbot-site/docs/installation/condor.md"
    assert hits[0]["url"] == "https://hummingbot.org/installation/condor/"
    assert idx.read("https://hummingbot.org/installation/condor/")["path"].endswith("condor.md")
    assert "8088" in idx.read("condor/README.md")["text"]
    assert "error" in idx.read("nope.md")
    assert idx.known_url("https://hummingbot.org/installation/condor")
    assert not idx.known_url("https://hummingbot.org/made-up/")
