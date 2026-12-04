"""Secret masking and link checks. Runs on every inbound message before it is stored or sent to the LLM.

Two kinds of match:
- *certain* secrets (PEM keys, seed phrases, key=value secrets, 64-int keypair arrays, hex/base58 keys next to
  words like "private key"): masked, and the user gets the fixed rotate-your-key warning.
- *ambiguous* values (a bare 64-hex string or an 87–88 char base58 string with no key words nearby): these can
  be EVM private keys or Solana secret keys, but are usually tx hashes / signatures. Masked without a warning.
  `0x`-prefixed 64-hex values (EVM tx hashes) and anything inside a URL are left alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import urlparse

SECRET_WARNING = (
    "⚠️ That message looks like it contains a **private key, seed phrase or API secret**. "
    "I've hidden it from my processing, but anyone can still read it here. "
    "**Rotate that key / move your funds now, and delete your message.** "
    "Nobody from Hummingbot will ever ask you for keys or seed phrases."
)

_KEY_WORDS = r"(?:private[ _-]?key|secret[ _-]?key|priv[ _-]?key|\bpk\b|seed|mnemonic|keypair|secret)"
_URL = re.compile(r"https?://\S+")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_KV = re.compile(
    r"(?i)\b(api[_ -]?key|api[_ -]?secret|secret[_ -]?key|secret|passphrase|password|private[_ -]?key)"
    r"(\s*[:=]\s*[\"']?)([^\s\"',]{8,})"
)
_KEYPAIR_ARRAY = re.compile(r"\[\s*(?:\d{1,3}\s*,\s*){63}\d{1,3}\s*\]")
_HEX64 = re.compile(r"(?<![0-9a-fA-Fx])(0x)?([0-9a-fA-F]{64})(?![0-9a-fA-F])")
_B58_88 = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{86,88}(?![1-9A-HJ-NP-Za-km-z])")
_WORD = re.compile(r"[a-z]+")


@lru_cache(maxsize=1)
def _bip39() -> frozenset[str]:
    from mnemonic import Mnemonic

    return frozenset(Mnemonic("english").wordlist)


@dataclass
class MaskResult:
    text: str
    certain: list[str] = field(default_factory=list)  # kinds of certain secrets found
    ambiguous: int = 0

    @property
    def warn(self) -> bool:
        return bool(self.certain)


def _url_spans(text: str) -> list[tuple[int, int]]:
    return [m.span() for m in _URL.finditer(text)]


def _inside(spans: list[tuple[int, int]], i: int) -> bool:
    return any(a <= i < b for a, b in spans)


def _near_key_words(text: str, start: int, end: int, window: int = 40) -> bool:
    ctx = text[max(0, start - window) : start] + " " + text[end : end + 10]
    return re.search(_KEY_WORDS, ctx, re.I) is not None


def _mask_seed_phrases(text: str, res: MaskResult) -> str:
    words = _bip39()
    tokens = list(_WORD.finditer(text.lower()))
    run: list[re.Match] = []
    spans: list[tuple[int, int]] = []

    def flush():
        if len(run) >= 12:
            spans.append((run[0].start(), run[-1].end()))

    for t in tokens:
        if t.group() in words and (not run or text[run[-1].end() : t.start()].strip(" \t\n,.-0123456789)") == ""):
            run.append(t)
        else:
            flush()
            run = [t] if t.group() in words else []
    flush()
    for a, b in reversed(spans):
        text = text[:a] + "[REDACTED_SEED_PHRASE]" + text[b:]
        res.certain.append("seed_phrase")
    return text


def mask_secrets(text: str) -> MaskResult:
    res = MaskResult(text=text)
    t = text

    if _PEM.search(t):
        t = _PEM.sub("[REDACTED_PRIVATE_KEY]", t)
        res.certain.append("pem")

    def kv(m: re.Match) -> str:
        res.certain.append("key_value")
        return f"{m.group(1)}{m.group(2)}[REDACTED]"

    t = _KV.sub(kv, t)

    if _KEYPAIR_ARRAY.search(t):
        t = _KEYPAIR_ARRAY.sub("[REDACTED_KEYPAIR]", t)
        res.certain.append("keypair_array")

    t = _mask_seed_phrases(t, res)

    for pattern, label in ((_HEX64, "HEX64"), (_B58_88, "BASE58")):
        urls = _url_spans(t)
        out, last = [], 0
        for m in pattern.finditer(t):
            if _inside(urls, m.start()):
                continue
            if label == "HEX64" and m.group(1) and not _near_key_words(t, m.start(), m.end()):
                continue  # 0x + 64 hex without key words: an EVM tx hash
            out.append(t[last : m.start()])
            if _near_key_words(t, m.start(), m.end()):
                out.append("[REDACTED_PRIVATE_KEY]")
                res.certain.append(f"{label.lower()}_key")
            else:
                out.append(f"[REDACTED_{label}]")
                res.ambiguous += 1
            last = m.end()
        out.append(t[last:])
        t = "".join(out)

    res.text = t
    return res


_LINK = re.compile(r"https?://[^\s)>\]]+")


def find_links(text: str) -> list[str]:
    return _LINK.findall(text)


def link_allowed(url: str, allowlist: list[str]) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    target = host + u.path
    for entry in allowlist:
        entry = entry.lower().rstrip("/")
        dom, _, path = entry.partition("/")
        if host == dom or host.endswith("." + dom):
            if not path or target.startswith(f"{host}/{path}"):
                return True
    return False


def disallowed_links(text: str, allowlist: list[str]) -> list[str]:
    return [u for u in find_links(text) if not link_allowed(u, allowlist)]
