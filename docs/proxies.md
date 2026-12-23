# One proxy per account

Each account connects to Telegram through its own SOCKS5 proxy. The control
bot (the panel) always connects directly.

The pool is a JSON list of `socks5://user:password@host:port` strings in
`proxies.json` next to the database. Keep it at mode `0600` and out of git.
Herald reads the file again on every use, so an edit needs no restart. Each
`host:port` counts once.

The `account_proxies` table stores only `socks5://host:port`. The database is
sent to Telegram as a backup, so user names and passwords stay in the pool file.

| `.env` | Default | Meaning |
| --- | --- | --- |
| `PROXY_ENABLED` | `1` | `0` connects every account directly and lifts the ad rules below |
| `PROXY_POOL_FILE` | `proxies.json` beside `DB_PATH` | the pool |
| `PROXY_HEALTH_INTERVAL` | `300` | seconds between checks |
| `PROXY_FAIL_THRESHOLD` | `3` | failures in a row before ads stop |
| `PROXY_DIRECT_AFTER` | `600` | seconds of failure, from the first one, before a direct connection |
| `PROXY_RECOVER_THRESHOLD` | `2` | successes in a row before returning to the proxy |
| `PROXY_SUBSCRIPTION_URL` | empty | subscription with VLESS configs; empty turns it off |
| `PROXY_SOURCE_INTERVAL` | `21600` | seconds between two reads of the subscription |
| `PROXY_POOL_MIN` | `5` | with fewer free proxies the subscription is read early |

## Subscription

Herald asks for the address with `format=json` first and then as it is. It
accepts a JSON list and `vless://` lines, plain or in base64. The certificate of
this one server is not checked. The address is a secret and is never logged.

`proxy_configs` holds the configs; those missing from the latest answer get
`dead=1`. An answer without configs changes nothing. After any request the next
one waits at least 15 minutes, also while few proxies are free. Reading the
subscription does not change `proxies.json`.

The configs contain credentials, so the backup sent to Telegram leaves them out.

A proxy in `proxy_bans` does not count as free until `banned_until`.

## When an account may advertise

- It is connected through its own proxy and the proxy is healthy: yes.
- It has no proxy while one is free, or the pool is missing or empty: no.
- Every proxy is taken by other accounts: yes, directly.
- Its proxy is failing or switched off in the panel: no, also while it is
  connected directly. Direct messages and answers keep working.

An account receives a working free proxy when it connects. With the default
values, the third failure comes ten minutes after the first, so ads stop and
the account moves to a direct connection at the same check.

A change of proxy waits for the message being sent, reconnects the account and
is saved only after `get_me` returns the same user. Otherwise the previous
connection is restored.
