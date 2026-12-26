"""Which of Raven's buyers did Herald already know? Reads both databases, writes to neither.

Raven keeps no start_param, so this can only compare Telegram ids and usernames.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

import herald_sales_sync


class RavenUnavailable(Exception):
    """Why Raven's database gave no answer. Safe to show: never holds a command or its output."""


@dataclass
class Sighting:
    """One trace of a buyer in Herald's data."""

    at: datetime
    kind: str  # "lead", "dm" or "group" (only a message in a watched group)
    title: str = ""
    link: str = ""


@dataclass
class Buyer:
    name: str
    paid: list[datetime]
    contact: Sighting | None = None  # the first lead or private message
    in_group: bool = False

    @property
    def before_payment(self) -> bool:
        return self.contact is not None and self.contact.at < min(self.paid)


@dataclass
class Counts:
    buyers: int = 0
    payments: int = 0
    linked: int = 0
    before: int = 0
    group_only: int = 0

    @property
    def unknown(self) -> int:
        return self.buyers - self.linked - self.group_only


# Money that really came in through Raven's own bot: purchases, renewals and wallet
# top-ups. Paying from the wallet would count the same money twice.
PAYMENTS = """
    SELECT COALESCE(json_agg(json_build_array(u.telegram_id, u.username, u.full_name,
                                              COALESCE(p.confirmed_at, p.created_at))), '[]'::json)
    FROM public.payments p JOIN public.users u ON u.id=p.user_id
    WHERE p.tenant_id IS NULL AND u.tenant_id IS NULL AND p.amount>0 AND p.method::text<>'wallet'
        AND p.status IN ('confirmed','auto_confirmed') AND COALESCE(p.confirmed_at, p.created_at) IS NOT NULL
"""

# A candidate is any VPN-like message in a watched group. The ones the radar turned
# down are not contact with Herald, only proof that the person was in the group.
SIGHTINGS = """
    WITH ids AS (SELECT value FROM json_each(?)), names AS (SELECT value FROM json_each(?)),
    seen AS (
        SELECT 'lead' AS kind, sender_id AS user_id, sender_username AS username, created_at AS at,
            group_title AS title, msg_link AS link, NULL AS group_id, NULL AS msg_id FROM vpn_leads
        UNION ALL SELECT CASE kind WHEN 'dm' THEN 'dm' ELSE 'lead' END, sender_id, sender_username, created_at,
            group_title, source_url, NULL, NULL FROM ai_reply_reviews
        UNION ALL SELECT 'dm', user_id, username, first_seen, NULL, NULL, NULL, NULL FROM dm_threads
        UNION ALL SELECT CASE WHEN leads>0 THEN 'lead' ELSE 'group' END, user_id, NULL,
            COALESCE(last_lead_at, seller_at), NULL, NULL, NULL, NULL FROM lead_senders
        UNION ALL SELECT CASE WHEN category IN ('irrelevant','seller','uncertain') THEN 'group' ELSE 'lead' END,
            sender_id, NULL, created_at, NULL, NULL, group_id, msg_id FROM vpn_lead_candidates
    )
    SELECT s.kind, s.user_id, LOWER(LTRIM(s.username,'@')) AS username, s.at, COALESCE(s.title, g.title) AS title,
        s.link, s.group_id, s.msg_id, g.username AS group_username
    FROM seen s LEFT JOIN groups g ON g.chat_id=s.group_id
    WHERE s.at IS NOT NULL AND (s.user_id IN ids OR LOWER(LTRIM(s.username,'@')) IN names)
"""


def _handle(username: str | None) -> str:
    return (username or "").lstrip("@").lower()


def raven_payments() -> list[tuple[int, str, str, datetime]]:
    """(telegram id, username, name, time) of every confirmed payment. Blocking: run it in a thread."""
    try:
        return [(int(user), _handle(username), name or "", herald_sales_sync.as_utc(at))
                for user, username, name, at in herald_sales_sync.postgres(PAYMENTS)]
    except FileNotFoundError:
        raise RavenUnavailable("داکر روی این سرور پیدا نشد.") from None
    except subprocess.TimeoutExpired:
        raise RavenUnavailable("دیتابیس به‌موقع جواب نداد.") from None
    except (subprocess.SubprocessError, OSError, ValueError, TypeError):
        raise RavenUnavailable("کانتینر یا دیتابیس ریون جواب نداد یا جوابش قابل خواندن نبود.") from None


def _link(row: Any) -> str:
    if row["link"] or row["msg_id"] is None:
        return row["link"] or ""
    chat = row["group_username"] or "c/" + str(row["group_id"]).removeprefix("-100").lstrip("-")
    return f"https://t.me/{chat}/{row['msg_id']}"


def match(payments: Iterable[tuple[int, str, str, datetime]], rows: Iterable[Any]) -> list[Buyer]:
    """One Buyer per Telegram account, latest payment first. `rows` come from SIGHTINGS."""
    buyers: dict[int, Buyer] = {}
    handles: dict[str, int] = {}
    for user, username, name, at in payments:
        buyers.setdefault(user, Buyer(name or username, [])).paid.append(at)
        if username:
            handles[username] = user
    for row in rows:
        user = row["user_id"] if row["user_id"] in buyers else handles.get(row["username"] or "")
        if user is None:
            continue
        buyer = buyers[user]
        if row["kind"] == "group":
            buyer.in_group = True
            continue
        seen = Sighting(herald_sales_sync.as_utc(row["at"]), row["kind"], row["title"] or "", _link(row))
        # of two traces of the same moment, keep the one that can be opened
        if buyer.contact is None or (seen.at, not seen.link) < (buyer.contact.at, not buyer.contact.link):
            buyer.contact = seen
    return sorted(buyers.values(), key=lambda b: max(b.paid), reverse=True)


def count(buyers: Iterable[Buyer], since: datetime | None = None) -> Counts:
    """Numbers for everyone who paid, or only for those with a payment after `since`."""
    out = Counts()
    for buyer in buyers:
        payments = sum(since is None or at >= since for at in buyer.paid)
        if not payments:
            continue
        out.buyers += 1
        out.payments += payments
        out.linked += buyer.contact is not None
        out.before += buyer.before_payment
        out.group_only += buyer.contact is None and buyer.in_group
    return out
