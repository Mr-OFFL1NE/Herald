# Pacing of ads and account limits

| `.env` | Default | Meaning |
| --- | --- | --- |
| `GLOBAL_AD_GAP_SECONDS` | `60` | shortest time between two ads of any accounts; `0` turns it off |
| `GLOBAL_ADS_PER_HOUR` | `20` | most ads of all accounts together in an hour; `0` turns it off |

These two are counted in memory, from the start of the bot. Answers to people
are not counted.

- **First ad:** a group gets its first ad 12 to 40 hours after joining. The time
  is drawn once per group (`groups.ad_wait_h`).
- **Daily cap:** each group gets 1 to 3 ads a day, drawn every day
  (`groups.day_cap`, `groups.cap_day`) and never above "سقف روزانه هر گروه". A
  limit set for the group in the panel replaces it.
- **Texts:** `group_text_history` keeps the ads each group got for 60 days. The
  half of the texts it got last is not chosen again. A single text is repeated.
- **Bio:** changes before the ad is sent. If that fails, the ad still goes out,
  unless Telegram says that the account itself is limited.
- **@SpamBot:** every account asks it every 6 hours, one account per 10 minutes,
  not under memory pressure. A limited account stops sending until the end that
  @SpamBot names, or for 6 hours. An answer in unknown wording stops nothing;
  the control chat is told to look.
