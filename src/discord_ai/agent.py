"""The answer loop: rules + pack + memory + thread history -> tool calls -> one structured reply."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from .guard import link_allowed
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
    def __init__(self, llm: LLM, packs_dir: Path, prompt_path: Path, link_allowlist: list[str], max_tool_rounds: int = 4):
        self.llm = llm
        self.packs_dir = packs_dir
        self.prompt_path = prompt_path
        self.link_allowlist = link_allowlist
        self.max_tool_rounds = max_tool_rounds
        self.reload()

    def reload(self) -> None:
        self.rules = self.prompt_path.read_text()
        self.docs = DocsIndex(self.packs_dir)
        self.packs: dict[str, str] = {p.stem: p.read_text() for p in self.packs_dir.glob("*.md")}

    def system_blocks(self, pack: str, memory_text: str) -> list[str]:
        pack_text = self.packs.get(pack, "")
        return [
            self.rules,
            f"# Docs for this forum ({pack})\n\n{pack_text}" if pack_text else "",
            f"# Memory notes (staff-approved, newer than the docs)\n\n{memory_text}" if memory_text.strip() else "",
        ]

    def _valid_sources(self, urls: list[str]) -> list[str]:
        out = []
        for u in urls:
            if not isinstance(u, str):
                continue
            u = u.strip()
            if u and u not in out and (self.docs.known_url(u) or link_allowed(u, self.link_allowlist)):
                out.append(u)
        return out

    def _to_reply(self, args: dict) -> Reply:
        return Reply(
            text=str(args.get("text", "")).strip(),
            sources=self._valid_sources(list(args.get("sources") or [])),
            escalate=bool(args.get("escalate", False)),
            escalate_reason=str(args.get("escalate_reason", "") or ""),
            problem_summary=str(args.get("problem_summary", "") or ""),
        )

    async def answer(self, pack: str, history: list[tuple[str, str]], memory_text: str = "") -> Reply:
        """history: [(role, masked_text)] with role user|bot|staff, oldest first."""
        system = self.system_blocks(pack, memory_text)
        messages: list[dict] = []
        for role, text in history:
            if role == "bot":
                messages.append({"role": "assistant", "content": text})
            elif role == "staff":
                messages.append({"role": "user", "content": f"[Hummingbot staff member]: {text}"})
            else:
                messages.append({"role": "user", "content": text})

        usage: list[dict] = []
        tools_used: list[str] = []
        tools = [*TOOL_SPECS, REPLY_TOOL]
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
                return self._to_reply(json.loads(content))
            except json.JSONDecodeError:
                pass
        # Plain prose without the reply tool: usable, but with no verified sources.
        return Reply(text=content, problem_summary="")
