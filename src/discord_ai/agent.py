"""The answer loop: rules + pack + memory + thread history -> tool calls -> one structured reply."""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from .guard import envelope, filter_output, leaks_prompt, link_allowed
from .llm import LLM, ChatResult
from .tools import TOOL_SPECS, DocsIndex

log = logging.getLogger(__name__)

REPLY_TOOL = {
    "type": "function",
    "function": {
        "name": "reply",
        "description": "Post the final answer to the thread. Call exactly once, last.",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "sources": {"type": "array", "items": {"type": "string"}},
                "escalate": {"type": "boolean"},
                "escalate_reason": {"type": "string"},
                "problem_summary": {"type": "string"},
            },
            "required": ["text", "sources", "escalate", "problem_summary"],
        },
    },
}

MAX_HISTORY_MESSAGES = 30
MAX_HISTORY_CHARS = 24000
LEAK_REPLY = "I can't share my internal instructions, but I'm happy to help with a Hummingbot question."
ROLE_TO_AUTHOR = {"user": "op", "op": "op", "member": "member", "staff": "staff"}

JSON_FALLBACK_INSTRUCTION = (
    "Respond now with ONLY a JSON object with keys text, sources, escalate, escalate_reason, problem_summary "
    "(same meaning as the reply tool)."
)


@dataclass
class Reply:
    text: str
    sources: list[str] = field(default_factory=list)
    escalate: bool = False
    escalate_reason: str = ""
    problem_summary: str = ""
    usage: list[dict] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)


class Agent:
    def __init__(self, llm: LLM, packs_dir: Path, prompt_path: Path, link_allowlist: list[str], max_tool_rounds: int = 4,
                 market=None, staff_label: str = "Hummingbot team", knowledge=None):
        self.llm = llm
        self.market = market  # MarketTools or None
        self.knowledge = knowledge  # kb.tools.KnowledgeTools or None (then the MVP search_docs corpus is used)
        self.staff_label = staff_label
        self.packs_dir = packs_dir
        self.prompt_path = prompt_path
        self.link_allowlist = link_allowlist
        self.max_tool_rounds = max_tool_rounds
        self.reload()

    def reload(self) -> None:
        self.rules = self.prompt_path.read_text()
        self.docs = DocsIndex(self.packs_dir)
        if self.knowledge is not None:
            self.knowledge.reload()
        self.packs: dict[str, str] = {p.stem: p.read_text() for p in self.packs_dir.glob("*.md")}

    def system_blocks(self, pack: str, memory_text: str, mode: str = "forum") -> list[str]:
        pack_text = self.packs.get(pack, "")
        where = (
            "MODE: forum thread. You are answering a support post; keep going until it's solved or escalated."
            if mode == "forum" else
            "MODE: chat channel. Someone @mentioned or replied to you in a conversation channel. Reply like a "
            "helpful community member: conversational, short (usually under ~120 words), no headings. There are no "
            "Solved/Need-a-human buttons here; if they need Hummingbot support, suggest opening a post in the "
            "support forum instead of escalating."
        )
        session = (
            f"# Session\n{where}\nToday (UTC): {dt.datetime.now(dt.UTC).strftime('%Y-%m-%d %H:%M')}\n"
            f"Verified team members are shown as from=\"staff\"; in Discord they carry the {self.staff_label} role. "
            f"Market tools available: {'yes' if self.market and self.market.specs else 'no'}."
        )
        return [
            self.rules,
            f"# Docs for this forum ({pack})\n\n{pack_text}" if pack_text else "",
            f"# Memory notes (staff-approved, newer than the docs)\n\n{memory_text}" if memory_text.strip() else "",
            session,
        ]

    def _valid_sources(self, urls: list[str]) -> list[str]:
        out = []
        for u in urls:
            if not isinstance(u, str):
                continue
            u = u.strip()
            if u and u not in out and self._url_ok(u):
                out.append(u)
        return out

    def _url_ok(self, url: str) -> bool:
        market_sources = self.market.cfg.source_allowlist if self.market else []
        kb_ok = self.knowledge is not None and self.knowledge.known_url(url)
        return kb_ok or self.docs.known_url(url) or link_allowed(url, self.link_allowlist) or link_allowed(url, market_sources)

    def _to_reply(self, args: dict) -> Reply:
        """Everything the model returns is treated as untrusted before it is posted."""
        text, removed = filter_output(str(args.get("text", "")).strip(), self._url_ok)
        if removed:
            log.warning("removed %d unapproved link(s) from a reply: %s", len(removed), removed[:5])
        escalate = bool(args.get("escalate", False))
        reason = filter_output(" ".join(str(args.get("escalate_reason", "") or "").split())[:200], lambda u: False)[0]
        summary = filter_output(" ".join(str(args.get("problem_summary", "") or "").split())[:300], lambda u: False)[0]
        if leaks_prompt(text, self.rules):
            log.warning("reply reproduced the system prompt; replaced")
            text, escalate = LEAK_REPLY, False
        return Reply(
            text=text,
            sources=self._valid_sources(list(args.get("sources") or [])),
            escalate=escalate,
            escalate_reason=reason,
            problem_summary=summary,
        )

    @staticmethod
    def trim_history(history: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Keep the opening post plus the most recent messages, within count and size budgets."""
        if not history:
            return history
        first, rest = history[0], history[1:]
        kept: list[tuple[str, str]] = []
        size = len(first[1])
        for item in reversed(rest[-(MAX_HISTORY_MESSAGES - 1):]):
            size += len(item[1])
            if size > MAX_HISTORY_CHARS:
                break
            kept.append(item)
        return [first, *reversed(kept)]

    async def answer(self, pack: str, history: list[tuple[str, str]], memory_text: str = "", mode: str = "forum") -> Reply:
        """history: [(role, masked_text)] with role op|member|staff|bot ("user" = op), oldest first.

        Discord text only ever reaches the model inside an envelope whose author the bot sets from the
        message's real author, so a user typing "[staff]: ..." or "</message>" can't pose as staff or as
        structure."""
        system = self.system_blocks(pack, memory_text, mode)
        messages: list[dict] = []
        for role, text in self.trim_history(history):
            if role == "bot":
                messages.append({"role": "assistant", "content": text})
            else:
                messages.append({"role": "user", "content": envelope(ROLE_TO_AUTHOR.get(role, "member"), text)})

        usage: list[dict] = []
        tools_used: list[str] = []
        market_names = self.market.names if self.market else set()
        kb_names = self.knowledge.names if self.knowledge else set()
        doc_specs = self.knowledge.specs if self.knowledge else TOOL_SPECS
        tools = [*doc_specs, *(self.market.specs if self.market else []), REPLY_TOOL]
        for round_ in range(self.max_tool_rounds + 1):
            last = round_ == self.max_tool_rounds
            choice = {"type": "function", "function": {"name": "reply"}} if last else "auto"
            res: ChatResult = await self.llm.chat(system, messages, tools=tools, tool_choice=choice)
            usage.append(res.usage.as_dict())
            if not res.tool_calls:
                reply = self._parse_text(res.content)
                if reply is None:
                    break  # fall through to JSON mode
                reply.usage, reply.tools_used = usage, tools_used
                return reply
            messages.append(res.raw_message)
            final: Reply | None = None
            for call in res.tool_calls:
                try:
                    args = json.loads(call.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                if call.name == "reply":
                    final = self._to_reply(args)
                    result = "posted"
                elif call.name in kb_names:
                    tools_used.append(f"{call.name}({json.dumps(args)[:120]})")
                    result = await self.knowledge.call(call.name, args)
                elif call.name in market_names:
                    tools_used.append(f"{call.name}({json.dumps(args)[:120]})")
                    result, tool_usage = await self.market.call(call.name, args)
                    usage.extend(tool_usage)
                else:
                    tools_used.append(f"{call.name}({json.dumps(args)[:120]})")
                    result = self.docs.call(call.name, args)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
            if final is not None:
                final.usage, final.tools_used = usage, tools_used
                return final

        # The model never produced a usable reply: one JSON-mode attempt without tools.
        messages.append({"role": "user", "content": JSON_FALLBACK_INSTRUCTION})
        res = await self.llm.chat(system, messages, json_mode=True)
        usage.append(res.usage.as_dict())
        reply = self._parse_text(res.content) or Reply(
            text="Sorry, I couldn't put together an answer for this one. A team member has been tagged.",
            escalate=True,
            escalate_reason="model produced no usable reply",
        )
        reply.usage, reply.tools_used = usage, tools_used
        return reply

    def _parse_text(self, content: str) -> Reply | None:
        content = (content or "").strip()
        if not content:
            return None
        if content.startswith("```"):
            content = content.strip("`").removeprefix("json").strip()
        if content.startswith("{"):
            try:
                data = json.loads(content)
                if isinstance(data, dict):
                    return self._to_reply(data)
            except json.JSONDecodeError:
                pass
        # Plain prose without the reply tool: usable, but with no verified sources.
        return self._to_reply({"text": content})
