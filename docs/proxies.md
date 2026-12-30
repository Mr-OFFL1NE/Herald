# Account proxies

Each account connects to Telegram through its assigned SOCKS5 proxy. By default,
up to two accounts can share a proxy or exit IP. The control bot (the panel)
always connects directly.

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
| `PROXY_SHARE_MAX` | `2` | maximum accounts per proxy or exit IP, with a minimum of `1` |
| `PROXY_HEALTH_INTERVAL` | `300` | seconds between checks |
| `PROXY_FAIL_THRESHOLD` | `3` | failures in a row before the proxy is banned and replaced |
| `PROXY_BAN_HOURS` | `24` | hours a failed proxy or subscription config is not used |
| `PROXY_DIRECT_MAX` | `3600` | seconds an account may advertise over the temporary direct connection |
| `PROXY_APPLY_COOLDOWN` / `PROXY_RESTART_GRACE` | `600` | no effect any more: the direct connection follows `PROXY_FAIL_THRESHOLD`; still read so that an old `.env` works |
| `PROXY_RECOVER_THRESHOLD` | `2` | successes in a row before returning to the proxy |
| `PROXY_SUBSCRIPTION_URL` | empty | subscription with VLESS configs; empty turns it off |
| `PROXY_SOURCE_INTERVAL` | `21600` | seconds between two reads of the subscription |
| `PROXY_POOL_MIN` | `5` | with fewer free proxies the subscription is read early |
| `PROXY_JARVIS_DB` | `/var/lib/jarvis/jarvis.db` | second source of configs, read only when the subscription gives none; empty turns it off |
| `PROXY_APPLY_KEY` | `/root/.ssh/herald-home-proxy` | SSH key for putting a config on a port of the proxy host; without the file ports are not refilled |
| `PROXY_APPLY_HOST` | `mmlosi@127.0.0.1` | user and address of the proxy host |
| `PROXY_APPLY_PORT` | `2222` | SSH port of the proxy host |

## Subscription

Herald asks for the address with `format=json` first and then as it is. It
accepts a JSON list and `vless://` lines, plain or in base64. The certificate of
this one server is not checked. The address is a secret and is never logged.

`proxy_configs` holds the configs; those missing from the latest answer get
`dead=1`. An answer without configs changes nothing. After any request the next
one waits at least 15 minutes, also while few proxies are free. Reading the
subscription does not change `proxies.json`.

Configs from the Jarvis database are added to the saved ones and mark none of
them dead. Only an answer of the subscription itself starts a new
`PROXY_SOURCE_INTERVAL`.

The configs contain credentials, so the backup sent to Telegram leaves them out.
`proxy_port_configs` (the config on each port) and `proxy_config_bans` hold only
SHA-256 hashes of the links.

A proxy counts as free while its assignments to non-removed accounts and its
pending reservations total fewer than `PROXY_SHARE_MAX`. A ban excludes it
until `banned_until`.

## When an account may advertise

- It is connected through its assigned proxy and the proxy is healthy: yes.
- It has no proxy, or the pool is missing or empty: no.
- Its proxy failed and it is on the temporary direct connection: yes, with half
  of the daily ads, until `PROXY_DIRECT_MAX`.
- Its proxy is switched off in the panel, or failed without a direct connection:
  no. Direct messages and answers keep working.

An account receives a working free proxy when it connects.

## When a proxy fails

A check fails when Telegram cannot be reached through the proxy, or when
`PROXY_SHARE_MAX` other accounts already have the same exit IP. Up to that many
accounts can keep the address. An unknown exit IP is allowed after checking
three services. A missing or broken pool file gives no result.

At `PROXY_FAIL_THRESHOLD` the proxy is banned, and Herald tries in this order:

1. up to three subscription configs on the port of the account. A config whose
   exit IP is unchanged or at capacity is put in `proxy_config_bans`;
2. up to three free proxies. One that cannot connect the account, or has an
   unchanged or full exit IP, is banned. A working proxy with an unknown exit IP
   can be kept;
3. both again after reading the subscription, when it is due;
4. a temporary direct connection, with half of the daily ads and only for
   `PROXY_DIRECT_MAX`.

While an account is direct, every check round tries the free proxies again. It
also returns to its old proxy after `PROXY_RECOVER_THRESHOLD` successes.

The test button in the panel reports the result and saves the exit IP and the
time. It does not count as a success or a failure.

A change of proxy waits for the message being sent, reconnects the account and
is saved only after `get_me` returns the same user. Otherwise the previous
connection is restored.
