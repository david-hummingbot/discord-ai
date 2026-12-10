"""Knowledge index: both docs sites, release notes and Discord history in one hybrid (keyword + vector) index.

Build:   python -m discord_ai.kb discord --export <dir of DiscordChatExporter JSON>   (-> cards.jsonl)
         python -m discord_ai.kb build                                               (-> data/kb.sqlite)
Search:  python -m discord_ai.kb search "gateway passphrase mismatch"

See the README section "Knowledge index" for the design, and docs/legal/privacy-policy.md (section 7) for the
rules the Discord archive part follows.
"""

from .chunk import Chunk

__all__ = ["Chunk"]
