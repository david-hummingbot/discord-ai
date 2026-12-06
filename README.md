# discord-ai

Hummingbot community support bot for Discord. It answers forum posts using the docs for that forum (a "pack"
loaded whole into the prompt, no vector DB), searches the wider docs with tools, cites its sources, and hands off to
`@Support` when it can't help. Staff can teach it through a small, approved memory (`memory/*.md`).

Plan and design: `~/development/docs/DISCORD_AI_PLAN.md` (Part B is the MVP spec this repo implements).

## How it works

```
forum post ──► mask secrets ──► agent: rules + pack + memory + thread ──► search_docs / read_doc ──► reply tool
                                       (OpenRouter: Claude or DeepSeek)                                  │
   thread gets: answer + Sources + [✅ Solved] [🙋 Need a human]  ◄─────────────────────────────────────┘
   escalation (button, model unsure, 5 bot turns, spend cap) ──► needs-human tag + @Support ping, bot goes quiet
   staff answer → Solved, or staff reply-correction ──► memory draft in #bot-memory ──► Approve / Edit / Reject
```

| Module | Role |
|---|---|
| `bot.py` | discord.py client: thread/message events, buttons, escalation, `/remember`, memory approvals, nightly task |
| `agent.py` | prompt assembly, tool loop, structured `reply`, drops source URLs that aren't real docs |
| `llm.py` | OpenRouter adapter: cache breakpoints for Anthropic models, fallback models, provider prefs, cost |
| `tools.py` | `search_docs` (keyword ranking over the corpus), `read_doc` |
| `market.py` | `market_data` (CoinGecko: overview, coins, trending), optional `web_search` (OpenRouter web plugin) |
| `packs.py` | builds `packs/out/<pack>.md`, the corpus and the URL index from source repos (`packs/sources.yaml`) |
| `guard.py` | secret masking, message envelopes (anti-impersonation), output link/mention filter, prompt-leak check |
| `spam.py` | spam/scam scoring (invites, DM pitches, drainers, cross-posts, app bots), mod-card actions |
| `memory.py` | memory files, validation, size cap, review dates, nightly git commit, draft-from-thread |
| `store.py` | SQLite: threads, masked messages, usage/cost, memory proposals. User IDs only as HMAC |

## Setup

1. **Discord application** (Developer Portal → New Application → Bot):
   - Privileged intent: **Message Content**.
   - Invite with scopes `bot applications.commands` and permissions: View Channels, Send Messages,
     Send Messages in Threads, Read Message History, Manage Threads, Embed Links.
2. **Server**: forum channels for each pack, with tags `ai-answered`, `solved` and `needs-human` in each one;
   a `@Support` role; a staff-only `#bot-memory` text channel.
3. **OpenRouter**: create a key with a credit limit. Set the account's provider privacy so prompts aren't stored
   or trained on. The bot also sends `data_collection: deny`.
4. Configure:
   ```bash
   cp config.example.yaml config.yaml   # fill in guild, role, channel and forum IDs; check model slugs
   cp .env.example .env                 # DISCORD_TOKEN, OPENROUTER_API_KEY, HASH_SALT (random string)
   make install
   make packs        # clones source repos into ./sources and builds packs/out
                     # (or: make packs-local to use the checkouts in ~/development)
   ```
5. Run: `make run` (local) or `make up` (Docker; logs with `make logs`).

## Day-to-day

- `make test`: unit tests (no network).
- `make eval` / `make eval MODEL=deepseek/deepseek-chat`: runs `evals/cases.yaml` through the agent and writes
  `evals/report-<date>-<model>.md` for manual grading. Run it for both candidate models before picking
  `answer_model`. Replace the seed cases with ~15 real past Discord questions.
- `/remember fact:<text> [scope]` (staff): adds a memory entry immediately.
- `#bot-memory`: approve, edit or reject drafted entries. Entries past their review date are listed there nightly.
- Packs rebuild nightly at 03:00 UTC (`scripts/nightly.sh`) and at container start.

## Conversation modes and who is legit

- **Forums:** support threads with tags, buttons and escalation.
- **`chat_channels`:** conversational replies, only when the bot is @mentioned or replied to, using the last 12
  messages as context.
- **Topics:** in both modes the bot handles Hummingbot questions (grounded in docs), general trading questions
  (its own knowledge plus live `market_data`), and light chat. It never predicts prices and never gives
  personal financial advice.
- **Staff:** staff means holding a role in `staff_role_ids` (e.g. `@hummingbot-admin`). Names never count, and
  names that pose as staff or copy a team member are scored as impersonation in `spam.py`.

## Prompt injection and spam

- **Envelopes:** each Discord message reaches the model as `<message from="op|member|staff">`, with `from` set from
  real roles. Forged tags and "[staff]:" prefixes in user text are defused.
- **Output:** links that aren't docs or allowlisted are stripped, including masked links, invites and t.me.
  Pings are made inert, secrets masked, and prompt leaks replaced.
- **Spam:** forum messages are scored by `spam.py`.
  - Flag (≥3): a mod card, and the bot still answers.
  - Act (≥6): no answer, a public scam warning, and optional delete / timeout.
  - The mod card has Delete / Timeout 24h / Not spam buttons. Each checks the clicker's own Discord permission.
  - Scores, reasons and actions are kept in the `spam_flags` table for tuning.

## Notes and limits

- **Memory history (Docker):** the container mounts `./memory` but not the repo's `.git`, so the in-container
  nightly commit reports "not a git repo". Commit memory from the host instead (cron:
  `git -C <repo> add memory && git -C <repo> commit -m "memory: nightly" -- memory`), or run the bot outside
  Docker, where the nightly commit works directly.
- **Ambiguous values:** a bare 64-hex string or an 87–88 character base58 string could be a key or a tx
  hash/signature. These are masked without the rotate-your-key warning. `0x`-prefixed hashes and URLs are kept.
- **Condor docs gap:** the Condor pack is thin until the condor.hummingbot.org docs source is added to
  `packs/sources.yaml` (see the TODO there).
