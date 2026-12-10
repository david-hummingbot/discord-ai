"""Settings: config.yaml for structure and IDs, environment for secrets."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .market import MarketConfig
from .kb.tools import KnowledgeConfig
from .spam import SpamConfig


@dataclass
class Models:
    answer_model: str
    fallback_models: list[str] = field(default_factory=list)
    cheap_model: str = ""
    provider: dict = field(default_factory=dict)


@dataclass
class Limits:
    max_bot_turns: int = 5
    threads_per_user_per_day: int = 5
    daily_spend_usd: float = 10.0
    max_tool_rounds: int = 4
    memory_max_tokens: int = 4000
    memory_review_days: int = 90
    replies_per_user_per_day: int = 30   # bot answers one person can trigger per day (posts + mentions)


@dataclass
class Retention:
    messages_days: int = 30      # stored message text + AI thread summaries (told to Discord in the intent review)
    moderation_days: int = 90    # spam flags: score, reasons and actions (no message text)


@dataclass
class Settings:
    guild_id: int
    support_role_id: int
    staff_role_ids: list[int]
    memory_channel_id: int
    forums: dict[int, str]  # forum channel id -> pack name
    tags: dict[str, str]
    models: Models
    limits: Limits
    link_allowlist: list[str]
    packs_dir: Path
    memory_dir: Path
    db_path: Path
    prompt_path: Path
    spam: SpamConfig = field(default_factory=SpamConfig)
    market: MarketConfig = field(default_factory=MarketConfig)
    retention: Retention = field(default_factory=Retention)
    knowledge: KnowledgeConfig = field(default_factory=KnowledgeConfig)
    chat_channels: dict[int, str] = field(default_factory=dict)  # text channel id -> pack name (or "general")
    staff_label: str = "@hummingbot-admin"   # how the verified team role is named to users and the model
    team_names: list[str] = field(default_factory=list)  # seed list of real team display names (lookalike check)
    discord_token: str = ""
    openrouter_api_key: str = ""
    hash_salt: str = ""

    @property
    def pack_names(self) -> list[str]:
        return sorted(set(self.forums.values()) | set(self.chat_channels.values()))


def _knowledge(raw: dict, base: Path) -> KnowledgeConfig:
    cfg = KnowledgeConfig(**raw)
    path = Path(cfg.db_path)
    cfg.db_path = str(path if path.is_absolute() else base / path)
    return cfg


def load_settings(path: str | Path = "config.yaml", base_dir: Path | None = None) -> Settings:
    load_dotenv()
    path = Path(path)
    base = base_dir or path.resolve().parent
    raw = yaml.safe_load(path.read_text())
    paths = raw.get("paths", {})

    def p(key: str, default: str) -> Path:
        v = Path(paths.get(key, default))
        return v if v.is_absolute() else base / v

    return Settings(
        guild_id=int(raw["guild_id"]),
        support_role_id=int(raw["support_role_id"]),
        staff_role_ids=[int(x) for x in raw.get("staff_role_ids", [])],
        memory_channel_id=int(raw.get("memory_channel_id", 0)),
        forums={int(k): str(v) for k, v in raw["forums"].items()},
        tags=raw.get("tags", {"ai_answered": "ai-answered", "solved": "solved", "needs_human": "needs-human"}),
        models=Models(**raw["models"]),
        limits=Limits(**raw.get("limits", {})),
        link_allowlist=list(raw.get("link_allowlist", [])),
        packs_dir=p("packs_dir", "packs/out"),
        memory_dir=p("memory_dir", "memory"),
        db_path=p("db_path", "data/discord-ai.sqlite"),
        prompt_path=p("prompt_path", "src/discord_ai/prompts/system.md"),
        spam=SpamConfig(**raw.get("spam", {})),
        market=MarketConfig(**raw.get("market", {})),
        retention=Retention(**(raw.get("retention") or {})),
        knowledge=_knowledge(raw.get("knowledge") or {}, base),
        chat_channels={int(k): str(v) for k, v in (raw.get("chat_channels") or {}).items()},
        staff_label=str(raw.get("staff_label", "@hummingbot-admin")),
        team_names=[str(n) for n in raw.get("team_names", [])],
        discord_token=os.environ.get("DISCORD_TOKEN", ""),
        openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", ""),
        hash_salt=os.environ.get("HASH_SALT", ""),
    )
