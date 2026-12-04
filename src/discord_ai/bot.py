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
from .memory import GLOBAL, MemoryError, MemoryStore, draft_fact
from .store import DAY, Store, author_hash

log = logging.getLogger("discord_ai")

MAX_MSG = 2000
LIMIT_MSG = "You've reached today's limit for new AI-answered posts. A team member will pick this up."
SPEND_MSG = "The AI assistant is at its daily limit, so I've tagged the support team for this one."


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
        self.agent = Agent(
            self.llm, settings.packs_dir, settings.prompt_path, settings.link_allowlist, settings.limits.max_tool_rounds
        )
        self.memory = MemoryStore(
            settings.memory_dir, settings.link_allowlist, settings.limits.memory_max_tokens,
            settings.limits.memory_review_days,
        )
        self.locks: dict[int, asyncio.Lock] = {}

    # ---------------------------------------------------------------- setup
    async def setup_hook(self) -> None:
        await self.store.open()
        self.add_view(ThreadButtons(self))
        self.add_dynamic_items(ProposalButton)
        register_commands(self)
        guild = discord.Object(id=self.s.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.nightly.start()

    async def close(self) -> None:
        await self.store.close()
        await super().close()

    # ---------------------------------------------------------------- helpers
    def hash(self, user: discord.abc.User) -> str:
        return author_hash(user.id, self.s.hash_salt)

    def is_staff(self, member: discord.abc.User) -> bool:
        roles = getattr(member, "roles", None) or []
        return any(r.id in self.s.staff_role_ids or r.id == self.s.support_role_id for r in roles)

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
        if starter is None or starter.author.bot:
            return
        author = self.hash(starter.author)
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
        if message.author.bot or not isinstance(message.channel, discord.Thread):
            return
        thread = message.channel
        if message.id == thread.id:
            return  # forum starter message: handled by on_thread_create
        pack = self.pack_for(thread)
        if not pack:
            return
        row = await self.store.get_thread(thread.id)
        if row is None:
            return  # thread predates the bot
        staff = self.is_staff(message.author)
        mentioned = self.user is not None and self.user in message.mentions

        masked = mask_secrets(message.content)
        if masked.warn:
            await message.reply(SECRET_WARNING, mention_author=True)

        if staff and not mentioned:
            await self.store.add_message(thread.id, "staff", masked.text)
            await self._maybe_draft_correction(message, thread, pack)
            return

        is_op = self.hash(message.author) == row.author_hash
        if not mentioned and (not is_op or row.status in ("solved", "needs_human")):
            await self.store.add_message(thread.id, "staff" if staff else "user", masked.text)
            return
        await self.handle_user_message(thread, message, masked.text, pack, premasked=True)

    # ---------------------------------------------------------------- answering
    async def handle_user_message(
        self, thread: discord.Thread, message: discord.Message, text: str, pack: str, premasked: bool = False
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
            await self.store.add_message(thread.id, "user", text)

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


def register_commands(bot: SupportBot) -> None:
    scopes = [GLOBAL, *bot.s.pack_names]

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


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings(os.environ.get("DISCORD_AI_CONFIG", "config.yaml"))
    missing = [k for k in ("discord_token", "openrouter_api_key", "hash_salt") if not getattr(settings, k)]
    if missing:
        raise SystemExit(f"missing env: {', '.join(m.upper() for m in missing)}")
    SupportBot(settings).run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
