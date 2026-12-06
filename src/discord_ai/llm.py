"""OpenRouter adapter (OpenAI-compatible chat completions).

- Prompt caching: Anthropic models need explicit `cache_control` breakpoints on content blocks; we put one after
  the pack and one after memory. Other providers (DeepSeek) cache matching prefixes automatically, so they get
  plain strings in the same order.
- Fallback: `models=[primary, *fallbacks]` lets OpenRouter retry on another model if the primary errors.
- Privacy: provider preferences (e.g. data_collection=deny) are sent with every request.
- Cost: taken from OpenRouter's usage accounting (`usage.cost`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from openai import AsyncOpenAI

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


@dataclass
class Usage:
    model: str = ""
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0

    def as_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class ChatResult:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw_message: dict = field(default_factory=dict)  # assistant message to append to history
    citations: list[dict] = field(default_factory=list)  # web plugin: [{"url", "title"}]


class LLM(Protocol):
    async def chat(
        self,
        system_blocks: list[str],
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_choice: Any = None,
        model: str | None = None,
        json_mode: bool = False,
        plugins: list[dict] | None = None,
    ) -> ChatResult: ...


def is_anthropic(model: str) -> bool:
    return model.startswith("anthropic/")


def build_system(system_blocks: list[str], model: str) -> dict:
    """One system message. Anthropic: a block per part, cache breakpoints after every part but the first
    (rules are tiny; pack and memory are the big stable prefixes). Max 4 breakpoints per request."""
    blocks = [b for b in system_blocks if b]
    if not is_anthropic(model):
        return {"role": "system", "content": "\n\n".join(blocks)}
    content = []
    marks = 0
    for i, b in enumerate(blocks):
        part: dict = {"type": "text", "text": b}
        # the per-request "# Session" block (time, mode) changes every call: never a cache breakpoint
        if i > 0 and marks < 3 and not b.startswith("# Session"):
            part["cache_control"] = {"type": "ephemeral"}
            marks += 1
        content.append(part)
    return {"role": "system", "content": content}


class OpenRouterLLM:
    def __init__(self, api_key: str, model: str, fallback_models: list[str] | None = None, provider: dict | None = None):
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=OPENROUTER_BASE_URL,
            default_headers={"X-Title": "discord-ai"},
        )
        self.model = model
        self.fallback_models = fallback_models or []
        self.provider = provider or {}

    async def chat(self, system_blocks, messages, tools=None, tool_choice=None, model=None, json_mode=False,
                   plugins=None):
        model = model or self.model
        extra: dict = {"usage": {"include": True}}
        if self.provider:
            extra["provider"] = self.provider
        if plugins:
            extra["plugins"] = plugins  # e.g. [{"id": "web", "max_results": 5}] for OpenRouter web search
        fallbacks = [m for m in self.fallback_models if m != model]
        if fallbacks:
            extra["models"] = [model, *fallbacks]
        kwargs: dict = {
            "model": model,
            "messages": [build_system(system_blocks, model), *messages],
            "max_tokens": 2000,
            "extra_body": extra,
        }
        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        t0 = time.monotonic()
        resp = await self.client.chat.completions.create(**kwargs)
        latency = int((time.monotonic() - t0) * 1000)

        msg = resp.choices[0].message
        u = resp.usage
        extra_u = (getattr(u, "model_extra", None) or {}) if u else {}
        details = getattr(u, "prompt_tokens_details", None) if u else None
        usage = Usage(
            model=getattr(resp, "model", model) or model,
            input_tokens=getattr(u, "prompt_tokens", 0) or 0,
            cache_read_tokens=(getattr(details, "cached_tokens", 0) or 0) if details else 0,
            cache_write_tokens=int(
                ((getattr(details, "model_extra", None) or {}).get("cache_write_tokens") or 0) if details else 0
            ),
            output_tokens=getattr(u, "completion_tokens", 0) or 0,
            cost_usd=float(extra_u.get("cost") or 0.0),
            latency_ms=latency,
        )
        calls = [ToolCall(tc.id, tc.function.name, tc.function.arguments or "{}") for tc in (msg.tool_calls or [])]
        raw = {"role": "assistant", "content": msg.content or ""}
        if calls:
            raw["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}} for c in calls
            ]
        citations = []
        for a in (getattr(msg, "model_extra", None) or {}).get("annotations") or []:
            c = (a or {}).get("url_citation") or {}
            if c.get("url"):
                citations.append({"url": c["url"], "title": str(c.get("title") or "")[:200]})
        return ChatResult(content=msg.content or "", tool_calls=calls, usage=usage, raw_message=raw, citations=citations)
