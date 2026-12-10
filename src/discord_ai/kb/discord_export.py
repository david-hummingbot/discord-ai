"""DiscordChatExporter JSON -> Q&A cards for the knowledge index.

Extractive, no LLM: a card is a member's question plus the answer(s) **verified team members** gave to it. Team status
comes only from roles (`staff_roles`, e.g. hummingbot-admin), as everywhere else in the bot. Community answers are not
used (they'd need the asker's confirmation plus staff review), so a planted "fix" from an ordinary account can't
become knowledge.

How a team answer finds its question, most reliable first:
  1. it's a Discord reply to a member's message,
  2. it @mentions a member who asked something in the previous 3 hours,
  3. it directly follows a question-like message (within 15 minutes) from one member.
Messages by the same author within 3 minutes are merged first. The asker's follow-ups that reply to the team's answer
join the same card, and so do team answers to those follow-ups.

Trust: A = the asker thanked / confirmed it worked afterwards, B = team answer without confirmation. A card whose asker
says it still fails after the last answer is dropped.

Privacy (see docs/legal/privacy-policy.md, section 7): cards carry no usernames or user IDs. Mentions become "@user",
the participants' names inside the text become asker / team; secrets are masked. Message IDs are kept (in `meta`) so a
card can be removed when its source is deleted. Opted-out people (hashes from the bot's database) are excluded.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..guard import mask_secrets
from ..spam import ACT, AuthorInfo, SpamConfig, score_message
from ..store import author_hash
from .chunk import Chunk
from .docs import VersionMap

log = logging.getLogger(__name__)

DEFAULT_STAFF_ROLES = ("hummingbot-admin", "hummingbot-foundation")
CHANNEL_COMPONENTS = {
    "support": "general", "developer-chat": "development", "trader-chat": "trading", "general": "general",
    "hummingbot-api": "hummingbot-api", "hummingbot-client": "client", "gateway": "gateway", "condor": "condor",
}
KEYWORD_COMPONENTS = [  # refine "general" channels by what the question is about
    (re.compile(r"\bcondor\b", re.I), "condor"),
    (re.compile(r"\bgateway\b|\buniswap|\bjupiter|\bmeteora|\braydium|\bamm\b|\bclmm\b", re.I), "gateway"),
    (re.compile(r"\bdashboard\b", re.I), "dashboard"),
    (re.compile(r"hummingbot[- ]api|\bbackend[- ]api\b", re.I), "hummingbot-api"),
    (re.compile(r"\bdocker\b|\binstall|\bcompose\b|\bwsl\b", re.I), "install"),
]

MERGE_GAP = dt.timedelta(minutes=3)
MENTION_WINDOW = dt.timedelta(hours=3)
ADJACENT_WINDOW = dt.timedelta(minutes=15)
CONFIRM_WINDOW = dt.timedelta(hours=24)
MAX_Q, MAX_A = 1500, 2500

_QUESTIONISH = re.compile(
    r"\?|\b(error|exception|traceback|failed|fails|failing|not working|doesn'?t work|can'?t|cannot|unable|issue|problem|"
    r"how (do|to|can)|why|stuck|crash|wrong)\b", re.I)
_THANKS = re.compile(r"\b(thanks|thank you|thx|ty|works now|it worked|that worked|worked!|fixed|solved|resolved|"
                     r"got it working|perfect)\b", re.I)
_STILL_BROKEN = re.compile(r"\b(still (not|doesn'?t|getting|the same|failing|broken)|same error|didn'?t (work|help)|"
                           r"no luck|not fixed)\b", re.I)
_DM_ONLY = re.compile(r"\b(dm|dms|direct message|private message|pm)\b", re.I)
_MENTION = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION = re.compile(r"<@&\d+>")
_CHANNEL_MENTION = re.compile(r"<#\d+>")
_CUSTOM_EMOJI = re.compile(r"<a?:(\w+):\d+>")


@dataclass
class Msg:
    id: str
    ts: dt.datetime
    author: str
    names: tuple[str, ...]
    staff: bool
    bot: bool
    ref: str | None
    text: str
    mentions: dict[str, tuple[str, ...]]


@dataclass
class Block:
    """Consecutive messages by one author (merged within MERGE_GAP)."""
    msgs: list[Msg]

    @property
    def id(self) -> str:
        return self.msgs[0].id

    @property
    def author(self) -> str:
        return self.msgs[0].author

    @property
    def staff(self) -> bool:
        return self.msgs[0].staff

    @property
    def ts(self) -> dt.datetime:
        return self.msgs[0].ts

    @property
    def end(self) -> dt.datetime:
        return self.msgs[-1].ts

    @property
    def text(self) -> str:
        return "\n".join(m.text for m in self.msgs if m.text)

    @property
    def refs(self) -> list[str]:
        return [m.ref for m in self.msgs if m.ref]

    @property
    def mentions(self) -> dict[str, tuple[str, ...]]:
        out: dict[str, tuple[str, ...]] = {}
        for m in self.msgs:
            out.update(m.mentions)
        return out


@dataclass
class Group:
    question: Block
    followups: list[Block] = field(default_factory=list)
    answers: list[Block] = field(default_factory=list)


@dataclass
class Stats:
    messages: int = 0
    blocks: int = 0
    team_blocks: int = 0
    linked: dict[str, int] = field(default_factory=lambda: {"reply": 0, "mention": 0, "adjacent": 0})
    cards: int = 0
    trust_a: int = 0
    dropped: dict[str, int] = field(default_factory=dict)

    def drop(self, why: str) -> None:
        self.dropped[why] = self.dropped.get(why, 0) + 1


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s)


def _names(a: dict) -> tuple[str, ...]:
    return tuple(dict.fromkeys(n for n in (a.get("nickname"), a.get("name")) if n))


def load_messages(path: Path, staff_roles: Iterable[str]) -> tuple[dict, list[Msg]]:
    d = json.loads(path.read_text())
    staff_roles = set(staff_roles)
    msgs: list[Msg] = []
    for m in d["messages"]:
        if m.get("type") not in ("Default", "Reply"):
            continue
        a = m.get("author") or {}
        text = (m.get("content") or "").strip()
        if not text and m.get("attachments"):
            text = "[attachment]"
        if not text:
            continue
        ref = (m.get("reference") or {})
        msgs.append(Msg(
            id=m["id"], ts=_ts(m["timestamp"]), author=a.get("id", ""), names=_names(a),
            staff=any(r.get("name") in staff_roles for r in a.get("roles") or []), bot=bool(a.get("isBot")),
            ref=ref.get("messageId") if ref.get("channelId") in (None, d["channel"]["id"]) else None,
            text=text, mentions={u["id"]: _names(u) for u in m.get("mentions") or []},
        ))
    msgs.sort(key=lambda x: x.ts)
    return d, msgs


def merge_blocks(msgs: list[Msg]) -> list[Block]:
    blocks: list[Block] = []
    for m in msgs:
        last = blocks[-1] if blocks else None
        if last and last.author == m.author and m.ts - last.end <= MERGE_GAP and not (m.ref and m.ref not in
                                                                                         {x.id for x in last.msgs}):
            last.msgs.append(m)
        else:
            blocks.append(Block([m]))
    return blocks


def link_groups(blocks: list[Block], stats: Stats) -> list[Group]:
    """Attach team answer blocks to the member block they answer; returns groups in question order."""
    by_msg = {m.id: b for b in blocks for m in b.msgs}
    group_of: dict[str, Group] = {}   # block id -> group (question, follow-ups and answers all map to it)
    groups: list[Group] = []
    last_by_author: dict[str, Block] = {}
    prev: Block | None = None

    def member(b: Block | None) -> bool:
        return b is not None and not b.staff and not b.msgs[0].bot

    for b in blocks:
        if b.msgs[0].bot:
            prev = b
            continue
        if b.staff:
            stats.team_blocks += 1
            target, how = None, ""
            for r in b.refs:
                t = by_msg.get(r)
                if member(t):
                    target, how = t, "reply"
                    break
                if t is not None and t.id in group_of and t.staff:
                    target, how = group_of[t.id].question, "reply"   # team replying to team inside a thread
                    break
            if target is None:
                for uid in b.mentions:
                    t = last_by_author.get(uid)
                    if member(t) and b.ts - t.end <= MENTION_WINDOW:
                        target, how = t, "mention"
                        break
            if target is None and member(prev) and b.ts - prev.end <= ADJACENT_WINDOW and _QUESTIONISH.search(prev.text):
                target, how = prev, "adjacent"
            if target is not None and len(b.text) >= 25:
                g = group_of.get(target.id)
                if g is None:
                    g = Group(question=target)
                    groups.append(g)
                    group_of[target.id] = g
                g.answers.append(b)
                group_of[b.id] = g
                stats.linked[how] += 1
        else:
            # the asker following up on a team answer joins that card
            for r in b.refs:
                t = by_msg.get(r)
                if t is not None and t.id in group_of and group_of[t.id].question.author == b.author:
                    g = group_of[t.id]
                    g.followups.append(b)
                    group_of[b.id] = g
                    break
            last_by_author[b.author] = b
        prev = b
    return groups


def _confirmation(g: Group, blocks: list[Block], index: dict[str, int]) -> tuple[bool, bool]:
    """(confirmed, still_broken) from the asker's messages after the last team answer."""
    last = g.answers[-1]
    confirmed = broken = False
    for b in blocks[index[last.id] + 1:]:
        if b.ts - last.end > CONFIRM_WINDOW:
            break
        if b.author == g.question.author:
            if _STILL_BROKEN.search(b.text):
                broken = True
            elif _THANKS.search(b.text):
                confirmed, broken = True, False
        elif b.staff and b.id in {x.id for x in g.answers}:
            continue
    return confirmed, broken


class Scrubber:
    """Replace participants' names with role labels and strip IDs, inside one card."""

    def __init__(self, labels: dict[str, str], names: dict[str, tuple[str, ...]],
                 team_names: dict[str, tuple[str, ...]] | None = None):
        self.labels = labels
        pats = []
        everyone = {**(team_names or {}), **names}
        for uid, ns in everyone.items():
            label = labels.get(uid) or ("team" if team_names and uid in team_names else "a member")
            for n in ns:
                if n and len(n) >= 3:
                    pats.append((re.compile(rf"(?<!\w){re.escape(n)}(?!\w)", re.I), label))
        self.pats = sorted(pats, key=lambda p: -len(p[0].pattern))

    def __call__(self, text: str) -> str:
        text = _MENTION.sub(lambda m: "@" + self.labels.get(m.group(1), "user"), text)
        text = _ROLE_MENTION.sub("@role", text)
        text = _CHANNEL_MENTION.sub("#channel", text)
        text = _CUSTOM_EMOJI.sub(r":\1:", text)
        for pat, label in self.pats:
            text = pat.sub(label, text)
        return mask_secrets(text).text


def _component(channel: str, text: str) -> str:
    base = CHANNEL_COMPONENTS.get(channel, "general")
    if base in ("general", "development"):
        for pat, comp in KEYWORD_COMPONENTS:
            if pat.search(text):
                return comp
    return base


def build_cards(path: Path, versions: VersionMap, staff_roles: Iterable[str] = DEFAULT_STAFF_ROLES,
                stale_before: str = "2024-01-01", opted_out: set[str] | None = None, salt: str = "",
                stats: Stats | None = None) -> list[Chunk]:
    stats = stats or Stats()
    meta, msgs = load_messages(path, staff_roles)
    guild, channel = meta["guild"]["id"], meta["channel"]
    stats.messages += len(msgs)
    team_names = {m.author: m.names for m in msgs if m.staff}
    blocks = merge_blocks(msgs)
    stats.blocks += len(blocks)
    index = {b.id: i for i, b in enumerate(blocks)}
    groups = link_groups(blocks, stats)
    spam_cfg = SpamConfig()
    cards: list[Chunk] = []
    for g in groups:
        q = g.question
        people = {q.author, *(a.author for a in g.answers)}
        if opted_out and salt and any(author_hash(int(p), salt) in opted_out for p in people if p.isdigit()):
            stats.drop("opted out")
            continue
        confirmed, broken = _confirmation(g, blocks, index)
        if broken:
            stats.drop("asker says still broken")
            continue
        answer_raw = "\n\n".join(a.text for a in g.answers)
        if len(answer_raw) < 40 or (_DM_ONLY.search(answer_raw) and len(answer_raw) < 160):
            stats.drop("answer too short / DM-only")
            continue
        if score_message(q.text, AuthorInfo(), [], spam_cfg).level == ACT:
            stats.drop("question scored as spam")
            continue
        labels = {q.author: "asker"}
        team_n = 0
        for a in g.answers:
            if a.author not in labels:
                team_n += 1
                labels[a.author] = "team" if team_n == 1 else f"team member {team_n}"
        names = {m.author: m.names for b in (q, *g.followups, *g.answers) for m in b.msgs}
        for b in (q, *g.followups, *g.answers):
            names.update(b.mentions)
        scrub = Scrubber(labels, names, team_names)
        question = scrub(q.text)
        follow = "\n".join(scrub(f.text) for f in g.followups)
        if follow:
            question = f"{question}\n(follow-up) {follow}"
        answer = "\n\n".join(scrub(a.text) for a in g.answers)
        date = q.ts.date().isoformat()
        version = versions.at(date)
        comp = _component(channel["name"], question)
        text = f"Question: {question[:MAX_Q]}\n\nAnswer from the Hummingbot team: {answer[:MAX_A]}"
        ids = [m.id for b in (q, *g.followups, *g.answers) for m in b.msgs]
        cards.append(Chunk(
            source="archive", doc_key=f"discord/{channel['id']}/{q.id}",
            url=f"https://discord.com/channels/{guild}/{channel['id']}/{q.id}",
            title=f"#{channel['name']} Q&A ({date}): {question.splitlines()[0][:100]}",
            text=text, component=comp, date=date, version=version,
            trust="A" if confirmed else "B", stale=date < stale_before,
            meta={"channel": channel["name"], "source_msg_ids": ids, "answers": len(g.answers)},
        ))
        stats.cards += 1
        stats.trust_a += confirmed
    return cards
