# hummingbot-ai Discord bot: Privacy Policy

*Effective: 2026-12-08 · Last updated: 2026-12-08*

This policy explains what the **hummingbot-ai** Discord bot (the "bot") does with your information. The bot is
operated by the **Hummingbot Foundation** ("we", "us") in the official Hummingbot Discord server. It answers
support and trading questions, protects members from scams and spam, and hands conversations to our human team
when needed.

## Summary

- The bot reads message text **only in the support forums and chat channels our admins configure**. It never
  reads direct messages.
- It stores **masked** text of the support threads it takes part in for **30 days**, then deletes it. Secrets such
  as API keys are masked before anything is stored or sent anywhere.
- Your Discord user ID is never stored as-is, only as a salted one-way hash.
- Your messages are **never used to train or fine-tune AI models**, and we never sell your data.
- `/forget-me` deletes what the bot stored about you and opts you out. `/opt-in` undoes the opt-out.

## 1. What the bot processes

**Message content**
- **Support forums:** posts and replies in the support forum threads the bot answers.
- **Chat channels:** when you @mention the bot or reply to it, it reads your message and the 12 messages before it
  for context. This context is read live from Discord and is **not stored**.
- **Spam screening:** messages in the channels the bot monitors are checked for scams, spam and impersonation as
  they arrive. Ordinary messages are not stored as a result of screening.

**Discord account information**, used at the moment a message is handled:
- your user ID, which is stored only as a salted hash
- your server roles, for example whether you hold the verified team role
- your display names, used to detect accounts imitating our team
- your account age and when you joined the server, which count as spam signals only together with other
  suspicious content

## 2. What we store

| Data | Contents | Kept for |
|---|---|---|
| Support thread messages | Masked message text, a role label (original poster, member, staff or bot) and a hashed author ID | 30 days |
| Thread records | Hashed author ID, status (open, solved or needs a human), number of bot replies, and an AI-written summary of the problem used when handing off to staff | Summaries 30 days; the record itself (no text) remains for daily limits and statistics |
| Moderation records | Channel and message IDs, hashed author ID, spam score, the reasons, and the action taken. **No message text** | 90 days |
| Usage records | Model name, token counts, cost and response time per AI request. **No message text** | Kept for cost tracking |
| Memory notes | Short facts about Hummingbot drafted from **staff** answers and approved by staff, for example "command X was renamed Y". Not personal data | Until removed by staff |
| Opt-out list | Hashed IDs of people who used `/forget-me` | Until you use `/opt-in` |

We do **not** store direct messages (the bot doesn't read them), chat-channel conversations, or the secrets the
bot masks.

## 3. Who we share it with

We don't sell, rent or advertise with your data. To work, the bot sends limited data to these processors:

- **Discord:** the platform the bot runs on (see Discord's own Privacy Policy).
- **OpenRouter and the AI model providers it routes to** (for example Anthropic or DeepSeek providers):
  - The masked conversation is sent to generate a reply.
  - Requests are limited to providers that, under OpenRouter's data policy setting, **do not retain or train on
    the data**.
  - No user IDs or usernames are sent.
- **CoinGecko**, for market questions: only coin names or tickers. No user information.
- **Web search** (if enabled, through OpenRouter): a short search query the bot writes, for example "bitcoin ETF
  flows this week". No user information.

We may disclose information if the law requires it, or to protect the safety of our community. For example, we
may report a scam to Discord's Trust & Safety team.

## 4. AI training

Message content is **never** used to train, fine-tune or otherwise develop any machine-learning or AI model,
whether by us or, given the provider settings above, by our AI providers.

## 5. Security

- The bot's database is kept on an **encrypted volume** that only the Foundation's maintainers of the bot can
  access.
- Secrets such as private keys, seed phrases and API keys are masked before storage. The bot also warns you to
  rotate them.
- The bot never asks for keys or seed phrases. Our team never DMs you first.

## 6. Your choices and rights

- **`/forget-me`:** after you confirm, this:
  - deletes the support thread messages the bot stored for you, including the stored history of threads you
    started
  - clears the summaries of those threads
  - deletes any unapproved memory drafts linked to you
  - opts you out

  After that, the bot will not store, read or answer your messages. Your forum posts go straight to our human
  team. Spam screening still applies to everyone, and moderation records never contain message text.
- **`/opt-in`:** lets the bot answer you again. Data deleted earlier isn't restored.
- **Deleting a message on Discord:** the bot's stored copy is removed automatically within 30 days, or right away
  if you run `/forget-me`.
- **Other requests** (to access, correct or delete your data, or questions about this policy): contact us at the
  address below. Depending on where you live, you may have extra rights under laws such as the GDPR or CCPA, and
  we will honour them.

## 7. Support knowledge base (planned)

We plan to turn **solved, public support threads** into a staff-reviewed FAQ knowledge base the bot can search.
Before we start, we will announce it in the server and update this policy. These rules will apply:
- Entries are summaries without usernames or user IDs.
- People who opted out are excluded.
- An entry is removed when its source message is deleted or when its author uses `/forget-me`.
- The knowledge base is never used to train AI models.

## 8. Children

The bot is available only inside our Discord server, which follows Discord's minimum age requirements. We do not
knowingly collect information from children under the age Discord allows.

## 9. Changes

We will post changes to this page and announce significant ones in the server. The "Last updated" date shows the
latest version.

## 10. Contact

Hummingbot Foundation: **operations@hummingbot.org**. You can also message a moderator in the Hummingbot
Discord server.
