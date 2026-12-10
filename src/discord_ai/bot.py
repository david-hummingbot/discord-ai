"""Discord client: forum-thread answering, Solved / Need-a-human buttons, escalation, /remember, memory approvals."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import subprocess
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

from .agent import Agent, Reply
from .config import Settings, load_settings
from .guard import SECRET_WARNING, mask_secrets
from .llm import OpenRouterLLM
from .market import MarketTools
from .memory import GLOBAL, MemoryError, MemoryStore, draft_fact
from .spam import ACT, FLAG, OK, AuthorInfo, CrossPostTracker, Verdict, _squash, defang, llm_says_spam, score_message
from .store import DAY, Store, author_hash

log = logging.getLogger("discord_ai")

MAX_MSG = 2000
LIMIT_MSG = "You've reached today's limit for new AI-answered posts. A team member will pick this up."
SPEND_MSG = "The AI assistant is at its daily limit, so I've tagged the support team for this one."
REPLY_CAP_MSG = "You've reached today's limit for AI answers. A team member can still help here."
OPTED_OUT_THREAD_MSG = "This poster has opted out of the AI assistant, so a team member will answer."
OPTED_OUT_NOTE = "You've opted out of the AI assistant, so it won't read or answer your messages. Use `/opt-in` to undo."
FORGET_CONFIRM = (
    "**Delete your data and opt out of the AI assistant?**\n"
    "• Your messages stored by the assistant are deleted now, along with the stored history of threads you started.\n"
    "• From now on it won't store, read or answer your messages; a team member will help you instead.\n"
    "• Spam protection still checks every message. Moderation records hold only a score and reasons, never your "
    "text, and are deleted after {mod_days} days.\n"
    "• Messages on Discord itself are untouched: delete those in Discord if you want them gone.\n"
    "Use `/opt-in` at any time to undo the opt-out."
)
SCAM_WARNING = (
    "⚠️ **Heads up:** the message above looks like a scam. Hummingbot staff will **never** DM you first, ask you "
    "to open a ticket through a link, \"validate\" or \"sync\" your wallet, or ask for keys or seed phrases. "
    "Real team members have the **{label}** role on their profile; a name alone proves nothing. "
    "Don't click links or reply to DMs about this. Moderators have been notified."
)
CHAT_SPEND_MSG = "I'm at my daily limit for now. For Hummingbot help, open a post in the support forum."
REMOVED_NOTICE = (
    "🛡️ I removed a message here that looked like a scam. Reminder: Hummingbot staff will never DM you first "
    "or ask for keys or seed phrases."
)


def load_knowledge(settings: Settings):
    """KnowledgeTools over data/kb.sqlite, or None (the agent then uses the MVP search_docs corpus)."""
    cfg = settings.knowledge
    path = Path(cfg.db_path)
    if not cfg.enabled or not path.exists():
        log.info("knowledge index not loaded (enabled=%s, %s exists=%s)", cfg.enabled, path, path.exists())
        return None
    from .kb.index import KnowledgeIndex, try_embedder
    from .kb.tools import KnowledgeTools

    index = KnowledgeIndex(path, try_embedder(cfg.embed_model))
    log.info("knowledge index loaded: %s", index.stats())
    return KnowledgeTools(index, cfg)


def split_message(text: str, limit: int = MAX_MSG) -> list[str]:
    """Split on paragraph, then line, then hard boundaries; keep ``` fences balanced per chunk."""
    chunks: list[str] = []
    buf = ""
    for para in text.split("\n\n"):
        piece = para if not buf else "\n\n" + para
        if len(buf) + len(piece) <= limit:
            buf += piece
            continue
        if buf:
            chunks.append(buf)
        buf = ""
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            cut = cut if cut > limit // 2 else limit
            chunks.append(para[:cut])
            para = para[cut:].lstrip("\n")
        buf = para
    if buf:
        chunks.append(buf)
    fixed: list[str] = []
    carry = False
    for c in chunks:
        if carry:
            c = "```\n" + c
        if c.count("```") % 2 == 1:
            c += "\n```"
            carry = True
        else:
            carry = False
        fixed.append(c)
    return fixed or [""]


def utc_midnight() -> float:
    now = dt.datetime.now(dt.UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def message_text(message: discord.Message) -> str:
    """Content plus embed text: spam bots often post through embeds."""
    parts = [message.content or ""]
    for e in message.embeds:
        parts += [e.title or "", e.description or "", e.url or ""]
        parts += [f"{f.name} {f.value}" for f in e.fields]
    return "\n".join(p for p in parts if p)


def _age_days(when: dt.datetime | None) -> float | None:
    return None if when is None else (dt.datetime.now(dt.UTC) - when).total_seconds() / DAY


def format_reply(reply: Reply) -> str:
    text = reply.text.strip()
    if reply.sources:
        text += "\n\n**Sources:** " + " · ".join(f"<{u}>" for u in reply.sources[:5])
    return text


class SupportBot(discord.Client):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.s = settings
        self.tree = app_commands.CommandTree(self)
        self.store = Store(settings.db_path)
        self.llm = OpenRouterLLM(
            settings.openrouter_api_key,
            settings.models.answer_model,
            settings.models.fallback_models,
            settings.models.provider,
        )
        self.market = MarketTools(settings.market, self.llm, settings.models.cheap_model)
        self.agent = Agent(
            self.llm, settings.packs_dir, settings.prompt_path, settings.link_allowlist, settings.limits.max_tool_rounds,
            market=self.market, staff_label=settings.staff_label, knowledge=load_knowledge(settings),
        )
        self.memory = MemoryStore(
            settings.memory_dir, settings.link_allowlist, settings.limits.memory_max_tokens,
            settings.limits.memory_review_days,
        )
        self.locks: dict[int, asyncio.Lock] = {}
        self.crossposts = CrossPostTracker()
        self.reply_counts: dict[tuple[str, float], int] = {}
        # squashed names of verified team members (config seed + learned when they post): lookalike detection
        self.team_names: set[str] = {_squash(n) for n in settings.team_names if _squash(n)}
        self.opted_out: set[str] = set()                 # author hashes that used /forget-me (loaded at start)
        self.opt_notes: dict[str, float] = {}            # hash -> day we last told them they're opted out

    # ---------------------------------------------------------------- setup
    async def setup_hook(self) -> None:
        await self.store.open()
        await self.purge()
        self.opted_out = await self.store.opted_out()
        self.add_view(ThreadButtons(self))
        self.add_dynamic_items(ProposalButton, ModButton)
        register_commands(self)
        guild = discord.Object(id=self.s.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.nightly.start()

    async def close(self) -> None:
        await self.store.close()
        await self.market.close()
        await super().close()

    # ---------------------------------------------------------------- helpers
    def hash(self, user: discord.abc.User) -> str:
        return author_hash(user.id, self.s.hash_salt)

    def is_opted_out(self, user: discord.abc.User) -> bool:
        return self.hash(user) in self.opted_out

    async def note_opted_out(self, message: discord.Message) -> None:
        """Tell an opted-out person (at most once a day) why the bot isn't answering them."""
        h, day = self.hash(message.author), utc_midnight()
        if self.opt_notes.get(h) == day:
            return
        self.opt_notes[h] = day
        await message.reply(OPTED_OUT_NOTE, mention_author=False)

    async def purge(self) -> None:
        r = self.s.retention
        counts = await self.store.purge(r.messages_days, r.moderation_days)
        log.info("retention purge (%sd messages, %sd moderation): %s", r.messages_days, r.moderation_days, counts)

    def is_staff(self, member: discord.abc.User) -> bool:
        """Verified team = holds a configured team role (e.g. @hummingbot-admin). Names never count."""
        roles = getattr(member, "roles", None) or []
        return any(r.id in self.s.staff_role_ids or r.id == self.s.support_role_id for r in roles)

    @staticmethod
    def names_of(user: discord.abc.User) -> tuple[str, ...]:
        return tuple(dict.fromkeys(n for n in (getattr(user, "nick", None), getattr(user, "global_name", None),
                                                getattr(user, "display_name", None), user.name) if n))

    def learn_team_names(self, member: discord.abc.User) -> None:
        for n in self.names_of(member):
            if sq := _squash(n):
                self.team_names.add(sq)

    def chat_pack_for(self, channel) -> str | None:
        for cid in (getattr(channel, "id", None), getattr(channel, "parent_id", None)):
            if cid in self.s.chat_channels:
                return self.s.chat_channels[cid]
        return None

    def pack_for(self, channel: discord.abc.GuildChannel | discord.Thread | None) -> str | None:
        parent_id = getattr(channel, "parent_id", None)
        return self.s.forums.get(parent_id) if parent_id else None

    async def set_tag(self, thread: discord.Thread, key: str, remove: tuple[str, ...] = ()) -> None:
        forum = thread.parent
        if not isinstance(forum, discord.ForumChannel):
            return
        names = {self.s.tags.get(k) for k in remove}
        want = self.s.tags.get(key)
        tags = [t for t in thread.applied_tags if t.name not in names]
        tag = discord.utils.get(forum.available_tags, name=want)
        if tag and tag not in tags:
            tags.append(tag)
        try:
            await thread.edit(applied_tags=tags[:5])
        except discord.HTTPException as e:
            log.warning("could not tag thread %s: %s", thread.id, e)

    def thread_link(self, thread: discord.Thread) -> str:
        return f"https://discord.com/channels/{thread.guild.id}/{thread.id}"

    # ---------------------------------------------------------------- events
    async def on_ready(self) -> None:
        log.info("logged in as %s; forums=%s", self.user, self.s.forums)

    async def on_thread_create(self, thread: discord.Thread) -> None:
        pack = self.pack_for(thread)
        if not pack:
            return
        starter = await self._starter_message(thread)
        if starter is None or (self.user and starter.author.id == self.user.id):
            return
        if await self.screen(starter, pack, bot_free=True):
            return  # acted on as spam: mods decide; "Not spam" starts the answer
        if starter.author.bot:
            return
        await self.start_thread(thread, starter, pack)

    async def start_thread(self, thread: discord.Thread, starter: discord.Message, pack: str) -> None:
        author = self.hash(starter.author)
        if author in self.opted_out:
            await self.store.create_thread(thread.id, pack, author)
            await self.escalate(thread, "poster opted out of the AI assistant", prefix=OPTED_OUT_THREAD_MSG)
            return
        if await self.store.threads_by_author_since(author, utc_midnight()) >= self.s.limits.threads_per_user_per_day:
            await self.store.create_thread(thread.id, pack, author)
            await thread.send(LIMIT_MSG)
            await self.store.update_thread(thread.id, status="needs_human", escalate_reason="user daily limit")
            await self.set_tag(thread, "needs_human")
            return
        await self.store.create_thread(thread.id, pack, author)
        text = f"{thread.name}\n\n{starter.content}".strip()
        await self.handle_user_message(thread, starter, text, pack)

    async def _starter_message(self, thread: discord.Thread) -> discord.Message | None:
        for delay in (0, 1, 2, 4):
            await asyncio.sleep(delay)
            if thread.starter_message:
                return thread.starter_message
            try:
                return await thread.fetch_message(thread.id)
            except discord.NotFound:
                continue
        log.warning("no starter message for thread %s", thread.id)
        return None

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.guild.id != self.s.guild_id:
            return
        if self.user and message.author.id == self.user.id:
            return
        pack = self.pack_for(message.channel)
        chat_pack = None if pack else self.chat_pack_for(message.channel)
        if isinstance(message.channel, discord.Thread) and message.id == message.channel.id and pack:
            return  # forum starter message: on_thread_create screens and answers it
        if not message.author.bot and self.is_staff(message.author):
            self.learn_team_names(message.author)
        if await self.screen(message, pack or chat_pack, bot_free=bool(pack)):
            return
        if message.author.bot:
            return
        if self.is_opted_out(message.author):
            # screened above like everyone else; never stored, read by the model or answered
            if self.user is not None and self.user in message.mentions and (pack or chat_pack is not None):
                await self.note_opted_out(message)
            return
        if chat_pack is not None:
            await self.handle_chat(message, chat_pack)
            return
        if not isinstance(message.channel, discord.Thread) or not pack:
            return
        thread = message.channel
        row = await self.store.get_thread(thread.id)
        if row is None:
            return  # thread predates the bot
        staff = self.is_staff(message.author)
        mentioned = self.user is not None and self.user in message.mentions

        masked = mask_secrets(message.content)
        if masked.warn:
            await message.reply(SECRET_WARNING, mention_author=True)

        who = self.hash(message.author)
        if staff and not mentioned:
            await self.store.add_message(thread.id, "staff", masked.text, who)
            await self._maybe_draft_correction(message, thread, pack)
            return

        is_op = who == row.author_hash
        role = "staff" if staff else "user" if is_op else "member"
        # Once escalated, only staff can bring the bot back in; otherwise the OP (or an @mention) gets an answer.
        quiet = (row.status == "needs_human" and not staff) or (
            not mentioned and (not is_op or row.status == "solved")
        )
        if quiet:
            await self.store.add_message(thread.id, role, masked.text, who)
            return
        await self.handle_user_message(thread, message, masked.text, pack, premasked=True, role=role)

    # ---------------------------------------------------------------- answering
    async def handle_user_message(
        self, thread: discord.Thread, message: discord.Message, text: str, pack: str, premasked: bool = False,
        role: str = "user",
    ) -> None:
        lock = self.locks.setdefault(thread.id, asyncio.Lock())
        if lock.locked():
            return  # one answer in flight per thread; the message is still picked up in history next turn
        async with lock:
            if not premasked:
                m = mask_secrets(text)
                if m.warn:
                    await message.reply(SECRET_WARNING, mention_author=True)
                text = m.text
            await self.store.add_message(thread.id, role, text, self.hash(message.author))

            if role != "staff" and not await self._take_reply_slot(message.author, thread):
                return
            if await self.store.spend_since(utc_midnight()) >= self.s.limits.daily_spend_usd:
                await self.escalate(thread, "daily spend cap reached", prefix=SPEND_MSG)
                return
            row = await self.store.get_thread(thread.id)
            if row and row.bot_turns >= self.s.limits.max_bot_turns:
                await self.escalate(thread, f"{row.bot_turns} bot replies without a resolution")
                return

            async with thread.typing():
                try:
                    reply = await self.agent.answer(pack, await self.store.history(thread.id), self.memory.load_for(pack))
                except Exception:
                    log.exception("agent failed on thread %s", thread.id)
                    await self.escalate(thread, "assistant error", prefix="I hit an error answering this.")
                    return
            for u in reply.usage:
                await self.store.record_usage(thread.id, u)

            chunks = split_message(format_reply(reply))
            for i, chunk in enumerate(chunks):
                last = i == len(chunks) - 1
                await thread.send(chunk, view=ThreadButtons(self) if last and not reply.escalate else None)
            await self.store.add_message(thread.id, "bot", reply.text)
            turns = await self.store.incr_bot_turns(thread.id)
            if reply.problem_summary:
                await self.store.update_thread(thread.id, problem_summary=reply.problem_summary)
            if turns == 1:
                await self.set_tag(thread, "ai_answered")
            if reply.escalate:
                await self.escalate(thread, reply.escalate_reason or "assistant not confident")

    async def _take_reply_slot(self, user: discord.abc.User, channel: discord.abc.Messageable) -> bool:
        """Per-person daily cap on bot answers (new posts + follow-ups + mentions). In memory; resets on restart."""
        day = utc_midnight()
        key = (self.hash(user), day)
        for k in [k for k in self.reply_counts if k[1] != day]:
            del self.reply_counts[k]
        n = self.reply_counts.get(key, 0)
        self.reply_counts[key] = n + 1
        if n < self.s.limits.replies_per_user_per_day:
            return True
        if n == self.s.limits.replies_per_user_per_day:
            await channel.send(REPLY_CAP_MSG)
        return False

    # ---------------------------------------------------------------- chat channels
    async def handle_chat(self, message: discord.Message, pack: str) -> None:
        """Conversational replies in chat channels: only when the bot is @mentioned or replied to."""
        masked = mask_secrets(message.content)
        if masked.warn:
            await message.reply(SECRET_WARNING, mention_author=True)
        me = self.user
        ref = message.reference.resolved if message.reference else None
        addressed = me is not None and (me in message.mentions or (
            isinstance(ref, discord.Message) and ref.author.id == me.id))
        if not addressed:
            return
        channel = message.channel
        lock = self.locks.setdefault(channel.id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            staff = self.is_staff(message.author)
            if not staff and not await self._take_reply_slot(message.author, channel):
                return
            if await self.store.spend_since(utc_midnight()) >= self.s.limits.daily_spend_usd:
                await message.reply(CHAT_SPEND_MSG, mention_author=False)
                return
            history = await self._chat_history(message)
            async with channel.typing():
                try:
                    reply = await self.agent.answer(pack, history, self.memory.load_for(pack), mode="chat")
                except Exception:
                    log.exception("agent failed in chat channel %s", channel.id)
                    return
            for u in reply.usage:
                await self.store.record_usage(None, u)
            text = format_reply(reply)
            if reply.escalate and self.s.forums:
                text += f"\n\nFor a proper look, open a post in <#{next(iter(self.s.forums))}> and the team will help."
            for i, chunk in enumerate(split_message(text)):
                if i == 0:
                    await message.reply(chunk, mention_author=False)
                else:
                    await channel.send(chunk)

    async def _chat_history(self, message: discord.Message, limit: int = 12) -> list[tuple[str, str]]:
        """Recent channel context, oldest first. The asker is 'op'; everyone else is member/staff/bot by role."""
        me = getattr(self.user, "id", None)
        msgs = [m async for m in message.channel.history(limit=limit, before=message)][::-1] + [message]
        out = []
        for m in msgs:
            text = mask_secrets(m.content or "").text.strip()
            if not text:
                continue
            if m.author.id == me:
                role = "bot"
            elif m.author.bot or self.is_opted_out(m.author):
                continue
            elif self.is_staff(m.author):
                role = "staff"
            elif m.author.id == message.author.id:
                role = "user"
            else:
                role = "member"
            if me:
                text = text.replace(f"<@{me}>", "").replace(f"<@!{me}>", "").strip()
            out.append((role, text))
        return out

    # ---------------------------------------------------------------- spam
    def mod_channel(self) -> discord.TextChannel | None:
        ch = self.get_channel(self.s.spam.mod_channel_id or self.s.memory_channel_id)
        return ch if isinstance(ch, discord.TextChannel) else None

    async def screen(self, message: discord.Message, pack: str | None, bot_free: bool = True) -> bool:
        """Score a message for spam and flag or act on it. True (act level only) means: don't answer it.
        bot_free: app bots are suspicious here (support forums), not in chat channels."""
        cfg = self.s.spam
        author = message.author
        is_bot = author.bot or message.webhook_id is not None
        if not cfg.enabled or (cfg.scope != "all" and not pack):
            return False
        if is_bot and (author.id in cfg.allowed_bot_ids or not pack or not bot_free):
            return False  # bots elsewhere in the server are normal; only the support forums are bot-free
        if not is_bot and self.is_staff(author):
            return False
        text = message_text(message)
        if not text.strip() and not is_bot:
            return False
        channel = message.channel
        info = AuthorInfo(
            is_bot=is_bot,
            names=() if is_bot else self.names_of(author),
            account_age_days=_age_days(getattr(author, "created_at", None)),
            joined_days=_age_days(getattr(author, "joined_at", None)),
            in_others_thread=isinstance(channel, discord.Thread) and channel.owner_id not in (None, author.id),
        )
        crossposts = self.crossposts.record(author.id, channel.id, text)
        v = score_message(text, info, self.s.link_allowlist, cfg, crossposts, self.team_names)
        if v.level == FLAG and cfg.llm_check and self.s.models.cheap_model:
            try:
                spam, why, usage = await llm_says_spam(self.llm, self.s.models.cheap_model, text)
                await self.store.record_usage(None, usage)
                if spam:
                    v.add(cfg.act_score - v.score, f"LLM check: {why or 'scam'}")
                    v.level = ACT
            except Exception:
                log.exception("spam LLM check failed")
        if v.level == OK:
            return False
        await self.act_on_spam(message, v)
        return v.level == ACT

    async def act_on_spam(self, message: discord.Message, v: Verdict) -> None:
        cfg = self.s.spam
        actions: list[str] = []
        author = message.author
        if v.level == ACT:
            if cfg.auto_delete:
                try:
                    await message.delete()
                    actions.append("deleted")
                except discord.HTTPException as e:
                    actions.append(f"delete failed ({e.status})")
            if cfg.auto_timeout_minutes and isinstance(author, discord.Member) and not author.bot:
                try:
                    await author.timeout(dt.timedelta(minutes=cfg.auto_timeout_minutes), reason="discord-ai: suspected spam")
                    actions.append(f"timed out {cfg.auto_timeout_minutes}m")
                except discord.HTTPException as e:
                    actions.append(f"timeout failed ({e.status})")
            if cfg.warn_in_thread:
                try:
                    if "deleted" in actions:
                        if isinstance(message.channel, discord.Thread) and message.id != message.channel.id:
                            await message.channel.send(REMOVED_NOTICE)
                    else:
                        await message.reply(SCAM_WARNING.format(label=self.s.staff_label), mention_author=False)
                        actions.append("warned")
                except discord.HTTPException:
                    pass
        action = ", ".join(actions) or "none (flag only)"
        log.info("spam %s score=%s msg=%s action=%s reasons=%s", v.level, v.score, message.id, action, v.reasons)
        await self.store.add_spam_flag(message.channel.id, message.id, self.hash(author), v.score, v.level, v.reasons, action)
        channel = self.mod_channel()
        if channel is None:
            log.warning("no mod channel; spam flag for message %s not posted", message.id)
            return
        age = _age_days(getattr(author, "created_at", None))
        embed = discord.Embed(
            title=f"🚩 Suspected spam · score {v.score} · {'auto-acted' if v.level == ACT else 'needs review'}",
            description="```\n" + defang(mask_secrets(message_text(message)).text)[:1500] + "\n```",
            color=discord.Color.red() if v.level == ACT else discord.Color.orange(),
        )
        embed.add_field(
            name="Author",
            value=f"{author.mention} `{author.id}`" + (" · app bot/webhook" if author.bot or message.webhook_id else "")
            + (f" · account {age:.1f} days old" if age is not None else ""),
            inline=False,
        )
        embed.add_field(name="Where", value=message.jump_url, inline=False)
        embed.add_field(name="Why", value="\n".join(v.reasons)[:1000], inline=False)
        embed.add_field(name="Auto action", value=action, inline=False)
        view = discord.ui.View(timeout=None)
        ids = (message.channel.id, message.id, author.id)
        if "deleted" not in actions:
            view.add_item(ModButton("delete", *ids))
        if isinstance(author, discord.Member) and not author.bot:
            view.add_item(ModButton("timeout", *ids))
        view.add_item(ModButton("ok", *ids))
        await channel.send(embed=embed, view=view)

    async def escalate(self, thread: discord.Thread, reason: str, prefix: str = "") -> None:
        row = await self.store.get_thread(thread.id)
        if row and row.status == "needs_human":
            return
        await self.store.update_thread(thread.id, status="needs_human", escalate_reason=reason)
        summary = (row.problem_summary if row else "") or thread.name
        msg = (prefix + "\n\n" if prefix else "") + (
            f"<@&{self.s.support_role_id}> could someone take a look?\n> **Summary:** {summary}\n> **Why:** {reason}"
        )
        # Buttons stay on the escalation message so staff/OP can mark it Solved after a human answer
        # (that Solved is what drafts a memory proposal from the staff reply).
        await thread.send(
            msg,
            view=ThreadButtons(self),
            allowed_mentions=discord.AllowedMentions(roles=[discord.Object(self.s.support_role_id)]),
        )
        await self.set_tag(thread, "needs_human", remove=("ai_answered",))

    # ---------------------------------------------------------------- memory
    async def propose(self, pack: str, text: str, source: str, link: str, by: discord.abc.User, applies: str = "") -> None:
        channel = self.get_channel(self.s.memory_channel_id)
        if not isinstance(channel, discord.TextChannel):
            log.warning("memory channel %s not found; proposal dropped", self.s.memory_channel_id)
            return
        try:
            text = self.memory.validate(text)
        except MemoryError as e:
            log.info("draft rejected by validation: %s", e)
            return
        pid = await self.store.add_proposal(pack, text, source, link, self.hash(by))
        embed = discord.Embed(title=f"Memory proposal #{pid} → memory/{pack}.md", description=text)
        embed.add_field(name="Source", value=f"{source} · {link}" if link else source, inline=False)
        if applies:
            embed.add_field(name="Applies to", value=applies, inline=False)
        view = discord.ui.View(timeout=None)
        for action in ("approve", "edit", "reject"):
            view.add_item(ProposalButton(action, pid))
        await channel.send(embed=embed, view=view)

    async def _maybe_draft_correction(self, message: discord.Message, thread: discord.Thread, pack: str) -> None:
        ref = message.reference.resolved if message.reference else None
        if not isinstance(ref, discord.Message) or ref.author.id != getattr(self.user, "id", None):
            return
        await self._draft_from_thread(thread, pack, "correction", message.author)

    async def _draft_from_thread(self, thread: discord.Thread, pack: str, source: str, by: discord.abc.User) -> None:
        if not self.s.models.cheap_model:
            return
        try:
            drafted = await draft_fact(self.llm, self.s.models.cheap_model, await self.store.history(thread.id))
        except Exception:
            log.exception("memory draft failed for thread %s", thread.id)
            return
        if drafted:
            await self.propose(pack, drafted[0], source, self.thread_link(thread), by, drafted[1])

    # ---------------------------------------------------------------- nightly
    @tasks.loop(time=dt.time(hour=3, tzinfo=dt.UTC))
    async def nightly(self) -> None:
        await self.purge()
        script = Path(__file__).resolve().parents[2] / "scripts" / "nightly.sh"
        if script.exists():
            r = await asyncio.to_thread(subprocess.run, ["bash", str(script)], capture_output=True, text=True)
            log.info("nightly.sh exit=%s %s", r.returncode, (r.stderr or "")[-500:])
            if r.returncode == 0:
                self.agent.reload()
        status = await asyncio.to_thread(self.memory.commit, os.environ.get("MEMORY_GIT_PUSH") == "true")
        log.info("memory commit: %s", status)
        due = self.memory.due_for_review()
        channel = self.get_channel(self.s.memory_channel_id)
        if due and isinstance(channel, discord.TextChannel):
            lines = "\n".join(f"• `{f}` {e}" for f, e in due[:20])
            await channel.send(f"**Memory entries due for review** (keep, edit or delete in the repo):\n{lines}")


class ThreadButtons(discord.ui.View):
    def __init__(self, bot: SupportBot):
        super().__init__(timeout=None)
        self.bot = bot

    async def _allowed(self, interaction: discord.Interaction) -> bool:
        row = await self.bot.store.get_thread(interaction.channel_id)
        if row is None:
            await interaction.response.send_message("This thread isn't tracked.", ephemeral=True)
            return False
        if self.bot.hash(interaction.user) == row.author_hash or self.bot.is_staff(interaction.user):
            return True
        await interaction.response.send_message("Only the original poster or staff can use these.", ephemeral=True)
        return False

    @discord.ui.button(label="Solved", emoji="✅", style=discord.ButtonStyle.success, custom_id="dai:solved")
    async def solved(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not await self._allowed(interaction):
            return
        thread = interaction.channel
        row = await self.bot.store.get_thread(thread.id)
        was_escalated = row.status == "needs_human"
        await self.bot.store.update_thread(thread.id, status="solved")
        await interaction.response.send_message("Glad that's sorted! Marked as solved. 🎉")
        await self.bot.set_tag(thread, "solved", remove=("needs_human",))
        history = await self.bot.store.history(thread.id)
        if was_escalated and any(role == "staff" for role, _ in history):
            await self.bot._draft_from_thread(thread, row.channel, "staff_answer", interaction.user)

    @discord.ui.button(label="Need a human", emoji="🙋", style=discord.ButtonStyle.secondary, custom_id="dai:human")
    async def human(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not await self._allowed(interaction):
            return
        await interaction.response.defer()
        await self.bot.escalate(interaction.channel, "user asked for a human")


class EditProposalModal(discord.ui.Modal, title="Edit memory entry"):
    def __init__(self, bot: SupportBot, pid: int, text: str):
        super().__init__()
        self.bot, self.pid = bot, pid
        self.fact = discord.ui.TextInput(label="Fact", style=discord.TextStyle.paragraph, default=text, max_length=500)
        self.add_item(self.fact)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _approve(self.bot, interaction, self.pid, str(self.fact.value))


async def _approve(bot: SupportBot, interaction: discord.Interaction, pid: int, text: str | None = None) -> None:
    p = await bot.store.get_proposal(pid)
    if not p or p["status"] != "pending":
        await interaction.response.send_message("Already decided.", ephemeral=True)
        return
    final = text if text is not None else p["text"]
    try:
        eid = await bot.memory.add(p["channel"], final, "staff", p["source_link"])
    except MemoryError as e:
        await interaction.response.send_message(f"Not saved: {e}", ephemeral=True)
        return
    await bot.store.decide_proposal(pid, "approved", bot.hash(interaction.user), final)
    await interaction.response.edit_message(
        content=f"✅ Approved by {interaction.user.mention} as `{eid}` in memory/{p['channel']}.md", view=None
    )


class ProposalButton(discord.ui.DynamicItem[discord.ui.Button], template=r"dai:mem:(?P<action>approve|edit|reject):(?P<pid>\d+)"):
    STYLES = {"approve": discord.ButtonStyle.success, "edit": discord.ButtonStyle.primary, "reject": discord.ButtonStyle.danger}

    def __init__(self, action: str, pid: int):
        super().__init__(
            discord.ui.Button(label=action.capitalize(), style=self.STYLES[action], custom_id=f"dai:mem:{action}:{pid}")
        )
        self.action, self.pid = action, pid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["action"], int(match["pid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: SupportBot = interaction.client  # type: ignore[assignment]
        if not bot.is_staff(interaction.user):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if self.action == "approve":
            await _approve(bot, interaction, self.pid)
        elif self.action == "edit":
            p = await bot.store.get_proposal(self.pid)
            if not p or p["status"] != "pending":
                await interaction.response.send_message("Already decided.", ephemeral=True)
                return
            await interaction.response.send_modal(EditProposalModal(bot, self.pid, p["text"]))
        else:
            if await bot.store.decide_proposal(self.pid, "rejected", bot.hash(interaction.user)):
                await interaction.response.edit_message(
                    content=f"❌ Rejected by {interaction.user.mention}", view=None
                )
            else:
                await interaction.response.send_message("Already decided.", ephemeral=True)


class ModButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"dai:mod:(?P<action>delete|timeout|ok):(?P<ch>\d+):(?P<msg>\d+):(?P<user>\d+)",
):
    """Buttons on a spam flag. Each action needs the clicker's own Discord permission, not just a staff role."""

    LABELS = {"delete": ("Delete message", discord.ButtonStyle.danger),
              "timeout": ("Timeout 24h", discord.ButtonStyle.secondary),
              "ok": ("Not spam", discord.ButtonStyle.success)}

    def __init__(self, action: str, ch: int, msg: int, user: int):
        label, style = self.LABELS[action]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"dai:mod:{action}:{ch}:{msg}:{user}"))
        self.action, self.ch, self.msg, self.user_id = action, ch, msg, user

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["action"], int(match["ch"]), int(match["msg"]), int(match["user"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: SupportBot = interaction.client  # type: ignore[assignment]
        perms = getattr(interaction.user, "guild_permissions", None)
        need = {"delete": "manage_messages", "timeout": "moderate_members", "ok": None}[self.action]
        if not bot.is_staff(interaction.user) or (need and not (perms and getattr(perms, need))):
            await interaction.response.send_message(
                "You need a staff role" + (f" and the {need.replace('_', ' ')} permission" if need else "") + ".",
                ephemeral=True,
            )
            return
        guild = interaction.guild
        channel = bot.get_channel(self.ch)
        try:
            if channel is None:
                channel = await bot.fetch_channel(self.ch)
            if self.action == "delete":
                await (await channel.fetch_message(self.msg)).delete()
                result = "🗑️ Deleted"
            elif self.action == "timeout":
                member = guild.get_member(self.user_id) or await guild.fetch_member(self.user_id)
                await member.timeout(dt.timedelta(hours=24), reason=f"discord-ai spam flag, by {interaction.user}")
                result = "⏳ Timed out 24h"
            else:
                result = "✅ Marked not spam"
                await self._answer_if_unhandled_thread(bot, channel)
        except discord.NotFound:
            result = "Already gone"
        except discord.Forbidden:
            await interaction.response.send_message("The bot lacks the Discord permission for that.", ephemeral=True)
            return
        await bot.store.note_spam_action(self.msg, f"{self.action} by mod")
        content = f"{result} by {interaction.user.mention}"
        if interaction.message and interaction.message.content:
            content = interaction.message.content + "\n" + content
        await interaction.response.edit_message(content=content)

    @staticmethod
    async def _answer_if_unhandled_thread(bot: SupportBot, channel) -> None:
        """'Not spam' on a forum post the bot held back: answer it now."""
        if not isinstance(channel, discord.Thread):
            return
        pack = bot.pack_for(channel)
        if not pack or await bot.store.get_thread(channel.id) is not None:
            return
        try:
            starter = await channel.fetch_message(channel.id)
        except discord.NotFound:
            return
        if not starter.author.bot:
            asyncio.create_task(bot.start_thread(channel, starter, pack))


def register_commands(bot: SupportBot) -> None:
    scopes = [GLOBAL, *bot.s.pack_names]
    register_privacy_commands(bot)

    @bot.tree.command(name="remember", description="Staff: add a fact to the bot's memory")
    @app_commands.describe(fact="One short, durable fact", scope="Which memory file (default: this forum, else global)")
    @app_commands.choices(scope=[app_commands.Choice(name=s, value=s) for s in scopes])
    async def remember(interaction: discord.Interaction, fact: str, scope: app_commands.Choice[str] | None = None):
        if not bot.is_staff(interaction.user):
            await interaction.response.send_message("Only staff can add to the bot's memory.", ephemeral=True)
            return
        name = scope.value if scope else (bot.pack_for(interaction.channel) or GLOBAL)
        link = bot.thread_link(interaction.channel) if isinstance(interaction.channel, discord.Thread) else ""
        try:
            eid = await bot.memory.add(name, fact, "staff", link)
        except MemoryError as e:
            await interaction.response.send_message(f"Not saved: {e}", ephemeral=True)
            return
        await interaction.response.send_message(f"Saved `{eid}` to memory/{name}.md", ephemeral=True)


class ForgetConfirm(discord.ui.View):
    """Ephemeral confirm step for /forget-me (only the person who ran the command can see it)."""

    def __init__(self, bot: SupportBot):
        super().__init__(timeout=180)
        self.bot = bot

    @discord.ui.button(label="Delete my data and opt out", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        h = self.bot.hash(interaction.user)
        counts = await self.bot.store.forget(h)
        await self.bot.store.set_opt_out(h, True)
        self.bot.opted_out.add(h)
        log.info("forget-me: %s", counts)  # counts only, never who
        await interaction.response.edit_message(
            content=(f"Done. Deleted {counts['messages']} stored message(s) and cleared {counts['threads']} "
                     "thread summary(ies). The AI assistant won't store, read or answer your messages from now on. "
                     "Use `/opt-in` to undo."),
            view=None,
        )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled. Nothing was deleted.", view=None)
        self.stop()


def register_privacy_commands(bot: SupportBot) -> None:
    @bot.tree.command(name="forget-me", description="Delete what the AI assistant stored about you and opt out")
    async def forget_me(interaction: discord.Interaction):
        await interaction.response.send_message(
            FORGET_CONFIRM.format(mod_days=bot.s.retention.moderation_days), view=ForgetConfirm(bot), ephemeral=True)

    @bot.tree.command(name="opt-in", description="Let the AI assistant answer you again after /forget-me")
    async def opt_in(interaction: discord.Interaction):
        h = bot.hash(interaction.user)
        if h not in bot.opted_out:
            await interaction.response.send_message("You're not opted out; the assistant can already answer you.",
                                                    ephemeral=True)
            return
        await bot.store.set_opt_out(h, False)
        bot.opted_out.discard(h)
        await interaction.response.send_message(
            "Done. The AI assistant can answer you again. Nothing deleted earlier comes back.", ephemeral=True)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings(os.environ.get("DISCORD_AI_CONFIG", "config.yaml"))
    missing = [k for k in ("discord_token", "openrouter_api_key", "hash_salt") if not getattr(settings, k)]
    if missing:
        raise SystemExit(f"missing env: {', '.join(m.upper() for m in missing)}")
    SupportBot(settings).run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
