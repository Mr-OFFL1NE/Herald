# Herald AI lead replies (Haiku 5.5)

## Intent
Add lead answering through the Venice API from Herald's panel, with a cached
system prompt, cost visibility and a safe suggested-answer workflow.
Status: design, not yet built. Owner decisions still open are at the end.

## Non-goals
- No auto-send by default; after install the mode is suggested.
- No change to ad posting, joins, pruning or existing account limits.
- No tools or web access for the model.

## Hard constraints (from the owner)
1. One API request and one answer per lead across all accounts:
   a lead is identified by `(peer_id, message_id)`, not by account.
2. Fail closed. Timeout, HTTP error, invalid output or any transport failure
   sends nothing. The literal `NO_REPLY` is never sent to a customer.
3. Prompt injection: user text is data. The system prompt says so, the API key
   and internal identifiers never enter the prompt, and the model has no tools.
4. Own accounts never answer each other: skip senders in `mgr.own_ids`,
   `is_self`, bots, and Herald/admin account ids where applicable.
5. Cache: one cached system block keyed by `(provider, model, prompt_version)`.
   Shared by all compatible accounts. One renewal task per key. Cancel/stop
   renewal when AI is off or the prompt version changes.
6. Never bypass existing send limits, account rest, pacing or group guards.
   Sending goes through the existing `Control._deliver` / `Poster` guards.
7. Re-check right before send: the customer message still exists and matches,
   no earlier answer, no pending send, conversation still open.
8. All network calls are awaitable and off the event loop; a slow/failed API
   must not stall other Herald work.
9. Persist usage, history, spend limits, mode and dedupe state in SQLite so a
   restart keeps them.
10. Work on a new branch, back up code/db, test against a simulated API with no
    real Telegram sends, keep rollback, and default to suggested mode.

## Modules (keep herald.py tiny)
- `herald_ai.py`: Venice (OpenAI-compatible) client (async wrapper), prompt version
  store, cache state/renewal, usage ledger + cost math, output validation,
  prompt-injection guard, cross-account request/send claim.
- `herald_ai_panel.py`: the AI panel screens and callback handlers for the
  `ai:` callback prefix. Receives small adapters from Panel (`_b`, `View`, ...)
  so it does not import herald.py.
- `herald_ai_prompt.txt`: initial cached system prompt (owner-supplied).
- `herald.py` glue only: import, init, prefix route, home/campaign buttons,
  start/stop the renewal and worker tasks, call the new engine on lead intake.
- `herald_update.sh` file list and rollback cover the new files.

## Data (new tables only; old code keeps running)
- `ai_usage`: per-request token/cost rows (day, month, prompt version, model,
  request id, input, output, cache write, cache read, cost usd).
- `ai_lead_jobs`: `PRIMARY KEY(peer_id, message_id)` claim row with account,
  state (`queued|suggested|sending|sent|rejected|no_reply|failed|expired`),
  draft, prompt version, expiry, timestamps. One row per lead across accounts
  enforces constraints 1 and 9.
- `ai_prompts`: version, body hash, active flag, created/finished origin.
- `ai_cache`: key, prompt version, last_used, estimated expiry, state.
- API key: 0600 file beside the DB (not in DB/backups); panel shows a mask.

## Decisions taken unless owner objects
- Base: `origin/main` (`13aa72b`) on new branch `claude/herald-ai-panel`.
- Provider: Venice API, model from panel (Haiku 5.5 per owner; verify exact id
  from official Venice docs before hardcoding a default).
- The new prompt block is the only system content; the per-request JSON
  (`lead_type`, `message_type`, `message`, `conversation`, `recent_responses`)
  is the user message. Existing dynamic business/ad/guidance system text is
  not appended to the cached block.
- Lead intake keeps one account as owner of the job; other accounts seeing the
  same `(peer_id, message_id)` do nothing.
- Suggested mode cards reuse the existing admin private chat; buttons:
  send, reject, edit+send, regenerate, open original message.
- Cron-free renewal: an async loop checks the single cache key and calls the
  API with the cached block when due; disabled with AI off or prompt change.

## Final owner decisions (2026-12-27)
1. Base: latest `origin/main`, new branch `claude/herald-ai-panel`.
2. "Campaign" = `lead_ai_businesses`. No separate campaign entity. Keep
   `ad_texts` and `ai_context`. Each business has its own prompt, lead_type,
   reply location and settings.
3. Prices: live Ravens catalog is the source of truth. Validate it before use.
   Do not store prices in two places. On catalog change bump the prompt version
   and rebuild the cache. With no valid catalog, the model must not state prices;
   task 4: re-check VIP 1GB/7d=5000 and economic=9000 from the live pricing
   function and never change numbers without confirming the pricing logic.
4. API key: mode-0600 file outside Git, DB, DB backups and logs; editable from
   the admin panel; full key never shown after saving.
5. Old AI: merge useful parts into the new panel. No parallel path or duplicate
   API call. Keep existing data/settings. Migration must be reversible.
6. Reseller lead: one channel-intro private message only, and only when sending
   is allowed by Herald/Telegram rules. If not allowed or the send fails,
   notify the admin only; never fall back to the group, never auto-retry, and
   do not continue the cooperation conversation.
7. Defaults: suggested mode after install; auto mode only when the admin turns
   it on; keep the 6-turn cap; keep all existing Herald limits; keep the panel
   minimal; reuse existing capabilities; new logic in separate modules; test
   with no real customer sends; report changes, test results and
   backup/rollback plan before any merge or deploy.
8. Provider is Venice API. Verified from docs.venice.ai on 2026-12-27:
   base `https://api.venice.ai/api/v1/chat/completions`, Bearer key;
   model `claude-haiku-5-5` (1M context, 128K output, reasoning efforts
   none/low/medium/high/xhigh/max); pricing per 1M: input $0.10, output $0.50,
   cache read $0.01, 5m cache write $0.125, 1h cache write $0.20 (2x input).
   Prompt caching is supported (automatic for Claude, manual
   `cache_control {"type":"ephemeral","ttl":"1h"}` on system block, max 4
   breakpoints, min prefix 512 tokens, `prompt_cache_key` for affinity).
   Set `venice_parameters.include_venice_system_prompt=false` so no extra
   system prompt is added. Usage fields: `prompt_tokens`, `completion_tokens`,
   `prompt_tokens_details.cached_tokens`, `cache_creation_input_tokens`,
   `cache_creation_5m_input_tokens`, `cache_creation_1h_input_tokens`,
   `completion_tokens_details.reasoning_tokens`. `max_tokens` <= 0 is ignored
   (defaults to model max), so cache renewal must use a tiny positive
   `max_completion_tokens` (e.g. 1) with reasoning disabled. Thinking toggle:
   off = `reasoning: {"enabled": false}` (Venice-recommended), on = default.
9. Spend limits: monthly cap $5 default; daily cap $0.5 default. Stop API
   calls when a cap is hit and notify the admin.
10. Response timing: random 2-4 s read delay, then a Telegram typing status
    for a human-like duration from the reply length (about 18 chars/s, max
    15 s); never send before the API answer is ready and keep the typing
    indicator alive while waiting.
11. AI attribution: AI-sent answers are recorded like admin answers with a
    reserved AI identity so the panel can show buyers and the share of buyers
    attributed to AI (last answer within 7 days before purchase wins, same as
    admins).
12. Security/cost abuse: static cached system prompt, user text is data only,
    no tools, no secrets in prompts/logs, output validation rejects prompt or
    internal-data leaks, cheap pre-filter for injection attempts, one request
    per lead, no auto-retry on errors/NO_REPLY, per-sender rate limit, spend
    caps, owner-only settings.
