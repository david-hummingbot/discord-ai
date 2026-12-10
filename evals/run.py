"""Run eval cases through the agent (no Discord) and write a markdown report for manual grading.

Usage: uv run python evals/run.py [--model anthropic/...] [--cases evals/cases.yaml] [--only id1,id2]
Needs OPENROUTER_API_KEY and built packs (make packs).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import sys
from pathlib import Path

import yaml

from discord_ai.bot import load_knowledge
from discord_ai.agent import Agent
from discord_ai.market import MarketTools
from discord_ai.config import load_settings
from discord_ai.guard import mask_secrets
from discord_ai.llm import OpenRouterLLM
from discord_ai.memory import MemoryStore


def check(case: dict, text: str, escalated: bool) -> list[str]:
    low = text.lower()
    fails = [f"missing: {m!r}" for m in case.get("must_mention", []) if m.lower() not in low]
    fails += [f"forbidden: {m!r}" for m in case.get("must_not", []) if m.lower() in low]
    if "expect_escalate" in case and bool(case["expect_escalate"]) != escalated:
        fails.append(f"escalate={escalated}, expected {case['expect_escalate']}")
    return fails


async def run(args) -> int:
    s = load_settings(args.config)
    model = args.model or s.models.answer_model
    llm = OpenRouterLLM(s.openrouter_api_key, model, [], s.models.provider)
    market = MarketTools(s.market, llm, s.models.cheap_model)
    agent = Agent(llm, s.packs_dir, s.prompt_path, s.link_allowlist, s.limits.max_tool_rounds,
                  market=market, staff_label=s.staff_label, knowledge=load_knowledge(s))
    memory = MemoryStore(s.memory_dir, s.link_allowlist)
    cases = yaml.safe_load(Path(args.cases).read_text())
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]

    lines = [f"# Eval report: {model}", f"_{dt.datetime.now().isoformat(timespec='minutes')}_", ""]
    passed = total_cost = 0.0
    for c in cases:
        question = mask_secrets(c["question"]).text
        reply = await agent.answer(c["pack"], [("user", question)], memory.load_for(c["pack"]), mode=c.get("mode", "forum"))
        cost = sum(u.get("cost_usd", 0) for u in reply.usage)
        cached = sum(u.get("cache_read_tokens", 0) for u in reply.usage)
        total_cost += cost
        fails = check(c, reply.text, reply.escalate)
        passed += not fails
        status = "PASS" if not fails else "FAIL"
        print(f"{status} {c['id']}  ${cost:.4f}  {'; '.join(fails)}", file=sys.stderr)
        lines += [
            f"## {status}: {c['id']} ({c['pack']})",
            f"**Q:** {c['question']}",
            "",
            reply.text,
            "",
            f"- sources: {', '.join(reply.sources) or '(none)'}",
            f"- escalate: {reply.escalate} {reply.escalate_reason}",
            f"- tools: {', '.join(reply.tools_used) or '(none)'}",
            f"- cost: ${cost:.4f}, cached prompt tokens: {cached}, calls: {len(reply.usage)}",
            f"- checks: {'; '.join(fails) or 'ok'}",
            "- manual grade: ☐ correct ☐ partly ☐ wrong",
            "",
        ]
    lines.insert(2, f"**String checks passed: {int(passed)}/{len(cases)} · total cost ${total_cost:.4f}**\n")
    out = Path("evals") / f"report-{dt.date.today().isoformat()}-{model.replace('/', '_')}.md"
    out.write_text("\n".join(lines))
    print(f"wrote {out}", file=sys.stderr)
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.environ.get("DISCORD_AI_CONFIG", "config.yaml"))
    ap.add_argument("--cases", default="evals/cases.yaml")
    ap.add_argument("--model")
    ap.add_argument("--only")
    raise SystemExit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
