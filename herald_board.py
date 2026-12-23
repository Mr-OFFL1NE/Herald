"""Herald's numbers and lists as plain data, for the native screens of the Jarvis app.

Reading only: whatever changes something goes through the panel's own buttons
(herald_app.AppDoor.press). Times are UTC ISO strings, days are local days.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import herald_sales

VIEWS = ("overview", "leads", "ads", "team", "settings")
RANGES = (7, 30, 90)
LEADS_SHOWN = 60
ANSWERS_SHOWN = 40
POST_DAYS = 30  # post_log keeps this many days
SERIES = {"posts": ("posts",), "leads": ("lead_reported",), "filtered": ("lead_irrelevant", "lead_seller"),
          "replies": ("lead_replies", "dm_out"), "dms": ("dm_in",), "joins": ("joins",), "left": ("left_groups",)}


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds") if epoch else None


class Board:
    def __init__(self, control: Any) -> None:
        self.c, self.panel = control, control.panel
        self.store, self.st, self.mgr, self.cfg = control.store, control.st, control.mgr, control.cfg
        # herald.py runs as __main__, so importing it by name here would load it twice.
        self.h = sys.modules[type(control.panel).__module__]

    async def view(self, name: str, days: int) -> dict[str, Any]:
        return await getattr(self, name)(days if days in RANGES else 7)

    # -- shared pieces -----------------------------------------------------

    def _days(self, count: int) -> list[str]:
        today = self.cfg.local_now().date()
        return [(today - timedelta(days=n)).isoformat() for n in range(count - 1, -1, -1)]

    def _local_day_sql(self, column: str) -> str:
        return f"date({column}, '{self.cfg.tz_offset * 60:+.0f} minutes')"

    def _since(self, days: int) -> str:
        """UTC start of the first of the last `days` local days."""
        start = datetime.fromisoformat(self.store._day_start()) - timedelta(days=days - 1)
        return start.isoformat(timespec="seconds")

    # -- overview ----------------------------------------------------------

    async def overview(self, days: int) -> dict[str, Any]:
        store, st = self.store, self.st
        window = self._days(days * 2)
        rows = await store.q("SELECT day,key,value FROM daily_stats WHERE day>=?", (window[0],))
        owner = {key: name for name, keys in SERIES.items() for key in keys}
        table: dict[str, dict[str, int]] = {day: dict.fromkeys(SERIES, 0) for day in window}
        for r in rows:
            if r["key"] in owner and r["day"] in table:
                table[r["day"]][owner[r["key"]]] += r["value"]
        first = (await store.q("SELECT MIN(day) AS d FROM daily_stats"))[0]["d"]
        now, before = window[days:], window[:days]
        accounts = await self._accounts()
        inbox = await self.panel._inbox()
        good, bad = await store.post_results_today()
        groups = await store.active_groups()
        texts = await store.texts()
        return {
            "paused": self.mgr.paused, "quiet": st.in_quiet_hours(),
            "quiet_start": st.get("quiet_start"), "quiet_end": st.get("quiet_end"),
            "clock": self.cfg.local_now().strftime("%H:%M"), "waiting": len(inbox),
            "groups": len(groups), "texts": len(texts),
            "today": {**table[window[-1]], "posts": good, "failed": bad},
            "series": [{"day": day, **table[day]} for day in now],
            "totals": {name: sum(table[day][name] for day in now) for name in SERIES},
            # Only a period that was recorded from its first day can be compared with.
            "before": ({name: sum(table[day][name] for day in before) for name in SERIES}
                       if first and first <= before[0] else None),
            "hours": await self._hours(),
            "funnel": await self._funnel(days),
            "accounts": accounts,
            "alerts": await self._alerts(accounts, len(texts)),
        }

    async def _hours(self) -> list[dict[str, Any]]:
        busy = {r["hour"]: r["n"] for r in await self.store.peak_hours_normalized()}
        posts = {r["h"]: r["n"] for r in await self.store.q(
            f"SELECT CAST(strftime('%H', sent_at, '{self.cfg.tz_offset * 60:+.0f} minutes') AS INTEGER) AS h,COUNT(*) AS n "
            "FROM post_log WHERE ok=1 AND sent_at>=? GROUP BY h", (self._since(7),))}
        return [{"hour": h, "busy": round(busy.get(h, 0), 1), "posts": posts.get(h, 0)} for h in range(24)]

    async def _funnel(self, days: int) -> dict[str, int]:
        since = self._since(days)

        async def one(sql: str) -> int:
            return (await self.store.q(sql, (since,)))[0]["n"]

        return {
            "leads": await one("SELECT COUNT(*) AS n FROM vpn_leads WHERE status='reported' AND created_at>=?"),
            "drafts": await one("SELECT COUNT(*) AS n FROM ai_reply_reviews WHERE kind='lead' AND in_reply_to IS NULL "
                                "AND draft IS NOT NULL AND created_at>=?"),
            "answered": await one("SELECT COUNT(DISTINCT peer_id||':'||message_id) AS n FROM ("
                                  "SELECT peer_id,message_id,COALESCE(reviewed_at,created_at) AS at FROM ai_reply_reviews "
                                  "WHERE kind='lead' AND state='sent' UNION ALL "
                                  "SELECT group_id,msg_id,created_at FROM lead_replies WHERE ok=1) WHERE at>=?"),
            "buyers": await one("SELECT COUNT(*) AS n FROM ai_vpn_purchases WHERE paid_at>=?"),
        }

    async def _alerts(self, accounts: list[dict[str, Any]], texts: int) -> list[dict[str, Any]]:
        """What needs a hand now. The app words them; `tab` is where to fix it."""
        out: list[dict[str, Any]] = []
        for a in accounts:
            if a["state"] in ("needs_login", "error", "resting"):
                out.append({"kind": a["state"], "name": a["label"], "until": a["rest_until"], "tab": "team", "id": a["id"]})
            elif a["blocked_until"]:
                out.append({"kind": "blocked", "name": a["label"], "until": a["blocked_until"], "tab": "team", "id": a["id"]})
            elif a["health"] >= 2:
                out.append({"kind": "health", "name": a["label"], "tab": "team", "id": a["id"]})
        if not texts:
            out.append({"kind": "no_texts", "tab": "ads"})
        if not self.c.ai_review_enabled():
            out.append({"kind": "drafts_off", "tab": "settings"})
        return out

    # -- leads -------------------------------------------------------------

    async def leads(self, days: int) -> dict[str, Any]:
        store, since = self.store, self._since(days)
        waiting = await self.panel._inbox()
        categories = await store.q(
            "SELECT COALESCE(category,'') AS c,COUNT(*) AS n FROM vpn_leads WHERE status='reported' AND created_at>=? "
            "GROUP BY c ORDER BY n DESC", (since,))
        by_day = {r["d"]: r["n"] for r in await store.q(
            f"SELECT {self._local_day_sql('created_at')} AS d,COUNT(*) AS n FROM vpn_leads "
            "WHERE status='reported' AND created_at>=? GROUP BY d", (since,))}
        feedback = {r["feedback"]: r["n"] for r in await store.q(
            "SELECT feedback,COUNT(*) AS n FROM vpn_lead_feedback WHERE created_at>=? GROUP BY feedback", (since,))}
        answered = await store.q(
            "SELECT r.id,r.kind,r.sender_name,r.sender_username,r.incoming,r.source_url,COALESCE(r.sent_body,r.draft) AS body,"
            "COALESCE(r.reviewed_at,r.created_at) AS at,r.account_id,(SELECT a.admin_name FROM admin_answers a "
            "WHERE a.review_id=r.id AND a.ok=1 ORDER BY a.id DESC LIMIT 1) AS admin FROM ai_reply_reviews r "
            "WHERE r.state='sent' ORDER BY at DESC,r.id DESC LIMIT ?", (ANSWERS_SHOWN,))
        dms = await store.q(
            "SELECT m.control_msg_id,m.user_id,m.account_id,m.incoming,m.at,t.name,t.username FROM dm_map m "
            "LEFT JOIN dm_threads t ON t.user_id=m.user_id WHERE m.control_msg_id IN (SELECT MAX(control_msg_id) FROM dm_map "
            "WHERE chat_id=? AND incoming IS NOT NULL GROUP BY account_id,user_id) ORDER BY m.control_msg_id DESC LIMIT 20",
            (self.cfg.control_chat_id,))
        return {
            "drafts_on": self.c.ai_review_enabled(), "total": len(waiting), "hours": self.panel.INBOX_HOURS,
            "waiting": [self._lead(r) for r in waiting[:LEADS_SHOWN]],
            "answered": [{
                "id": r["id"], "kind": r["kind"], "name": r["sender_name"] or "", "username": r["sender_username"] or "",
                "text": r["incoming"], "body": r["body"] or "", "at": r["at"], "admin": r["admin"] or "",
                "url": r["source_url"] or "", "account": self.mgr.label(r["account_id"]),
            } for r in answered],
            "dms": [{
                "id": r["control_msg_id"], "name": r["name"] or str(r["user_id"]), "username": r["username"] or "",
                "text": r["incoming"] or "", "at": r["at"] or "", "account": self.mgr.label(r["account_id"]),
            } for r in dms],
            "categories": [{"key": r["c"], "n": r["n"]} for r in categories],
            "by_day": [{"day": day, "n": by_day.get(day, 0)} for day in self._days(days)],
            "feedback": feedback,
        }

    def _lead(self, r: Any) -> dict[str, Any]:
        draft, own = r["draft"] or "", r["manual_body"] or ""
        can_send = bool(draft and not own and self.c.ai_review_enabled()
                        and self.c.ai_review_sendable(draft, bool(r["sales_topic"])))
        return {
            "id": r["id"], "kind": r["kind"], "coop": r["scope"] == "cooperation", "followup": bool(r["in_reply_to"]),
            "name": r["sender_name"] or "", "username": r["sender_username"] or "", "group": r["group_title"] or "",
            "account": self.mgr.label(r["account_id"]), "at": r["created_at"], "url": r["source_url"] or "",
            "text": r["incoming"], "draft": draft, "own": own, "can_send": can_send,
            "category": r["lead_category"] or "",
        }

    # -- texts and groups --------------------------------------------------

    async def ads(self, days: int) -> dict[str, Any]:
        store = self.store
        span = min(days, POST_DAYS)
        since = self._since(span)
        results = await store.text_results(span)
        texts = []
        for number, t in enumerate(await store.texts(), 1):
            pair = [results.get((t["id"], link), {}) for link in (True, False)]
            total = {k: sum(p.get(k, 0) for p in pair) for k in ("sent", "deleted", "kicked")}
            texts.append({"id": t["id"], "number": number, "body": t["body"] or "", "nolink": t["body_nolink"] or "",
                          "bio": t["bio_username"] or "", "context": t["ai_context"] or "", "created_at": t["created_at"],
                          "sent_total": (t["times_sent"] or 0) + (t["sent_nolink"] or 0), **total})
        delivery = {r["d"]: r for r in await store.q(
            f"SELECT {self._local_day_sql('sent_at')} AS d,SUM(ok=1) AS ok,SUM(ok=0) AS failed,"
            "SUM(ok=1 AND COALESCE(deleted,0)=1) AS deleted FROM post_log WHERE sent_at>=? GROUP BY d", (since,))}
        queue = await store.queue_summary()
        joining = [p for p in self.mgr.online() if p.enabled]
        return {
            "span": span, "texts": texts, "groups": await self._groups(),
            "delivery": [{"day": day, **{k: (delivery[day][k] or 0) if day in delivery else 0
                                         for k in ("ok", "failed", "deleted")}} for day in self._days(span)],
            "gone": [{"title": r["title"] or "", "reason": r["left_reason"] or "", "at": r["left_at"]}
                     for r in (await store.left_summary())[:25]],
            "queue": {
                "pending": queue.get("pending", 0), "joined": queue.get("joined", 0), "requested": queue.get("requested", 0),
                "failed": queue.get("failed", 0), "today": await store.joins_today(),
                "allowed": sum(self.h.joins_allowed(p.speed, self.st.get("joins_per_day")) for p in joining),
                "next": [r["link"] for r in await store.queue_head(5)],
            },
            "sources": [{"id": r["id"], "kind": r["kind"], "title": r["title"] or "", "link": r["link"],
                         "status": r["status"], "error": r["error"] or ""}
                        for r in await store.channel_sources(kind=None)],
            "voices": len(self.h.list_voices()),
        }

    async def _groups(self) -> list[dict[str, Any]]:
        store, now = self.store, self.h.utcnow()
        today, busy = await store.posts_today_all(), await store.group_activity()
        watched = {r["chat_id"] for r in await store.q("SELECT chat_id FROM vpn_approved")}
        out = []
        for g in await store.all_groups():
            if g["left_at"] is not None:
                continue
            mode = g["link_mode"] or "auto"
            links = {"on": "yes", "off": "no"}.get(mode) or {1: "yes", 0: "no"}.get(g["links_ok"], "unknown")
            muted = g["muted_until"] if (g["muted_until"] or "") > now else None
            out.append({
                "id": g["chat_id"], "title": g["title"] or str(g["chat_id"]), "username": g["username"] or "",
                "account": self.mgr.label(g["account_id"] or 1), "members": g["members"] or 0,
                "busy": busy.get(g["chat_id"]), "today": today.get(g["chat_id"], 0),
                "limit": g["daily_limit"] or self.st.get("posts_per_group"), "custom": g["daily_limit"] is not None,
                "total": g["posts_total"] or 0, "last": g["last_post_at"], "links": links, "mode": mode,
                "note": g["links_note"] or "", "watched": g["chat_id"] in watched, "keep": bool(g["keep"]),
                "leaving_at": None if g["keep"] else g["prune_at"], "leaving_why": g["prune_reason"] or "",
                "muted": bool(muted), "muted_until": None if muted and muted.startswith("9999") else muted,
                "deleted": g["deleted_posts"] or 0, "fails": g["fail_streak"] or 0,
            })
        return out

    # -- accounts and admins -----------------------------------------------

    async def _accounts(self) -> list[dict[str, Any]]:
        store, clock = self.store, time.time()
        overview = await store.account_overview()
        days = self._days(14)
        history: dict[int, dict[str, int]] = {}
        for r in await store.q(
            f"SELECT COALESCE(p.account_id,g.account_id,1) AS a,{self._local_day_sql('p.sent_at')} AS d,COUNT(*) AS n "
            "FROM post_log p LEFT JOIN groups g ON g.chat_id=p.group_id WHERE p.ok=1 AND p.sent_at>=? GROUP BY a,d",
            (self._since(14),),
        ):
            history.setdefault(r["a"], {})[r["d"]] = r["n"]
        out = []
        for row in await store.accounts():
            poster, mine = self.mgr.posters.get(row["id"]), overview.get(row["id"], {})
            online = poster is not None and poster.online
            if online:
                state = "paused" if not poster.enabled else "resting" if row["rest_until"] > clock else "active"
            else:
                state = row["status"] if row["status"] in ("needs_login", "error") else "connecting"
            sp = poster.speed if poster is not None else None
            gap = await poster.gap_range() if poster is not None else None
            blocked = row["send_blocked_until"] or 0
            out.append({
                "id": row["id"], "label": row["label"], "name": row["name"] or "", "username": row["username"] or "",
                "phone": self.h.mask_phone(row["phone"]), "state": state, "added_at": row["added_at"],
                "rest_until": _iso(row["rest_until"]) if row["rest_until"] > clock else None,
                "blocked_until": _iso(blocked) if blocked > clock else None,
                "note": "" if online else (row["status_note"] or "")[:200],
                "groups": mine.get("groups", 0), "max_groups": self.cfg.max_groups,
                "posts": mine.get("posts", 0), "posts_limit": self.st.get("posts_per_account"), "joins": mine.get("joins", 0),
                "joins_limit": self.h.joins_allowed(sp, self.st.get("joins_per_day")) if sp else 0,
                "speed": sp.pct if sp else 0, "manual": bool(sp and sp.mode == "manual"),
                "warm_day": sp.warm_day if sp else None, "warm_days": sp.warm_days if sp else 0,
                "health": sp.health if sp else 0, "health_name": sp.health_name if sp else "",
                "gap": [round(gap[0] / 60), round(gap[1] / 60)] if gap else [],
                "own_api": self.h._api_file(row["session"]).exists(),
                "days": [history.get(row["id"], {}).get(day, 0) for day in days],
            })
        return out

    async def team(self, days: int) -> dict[str, Any]:
        store = self.store
        results = {r["admin_id"]: r for r in await store.admin_performance(days)}
        current = {a["user_id"]: a for a in await store.limited_admins()}
        admins = []
        for uid in [*current, *(uid for uid in results if uid not in current)]:
            row, done = current.get(uid), results.get(uid, {})
            admins.append({
                "id": uid, "name": row["name"] if row else done["name"], "username": (row["username"] or "") if row else "",
                "active": row is not None, "added_at": row["added_at"] if row else None,
                "perms": sorted(store.panel_admins.get(uid, ())),
                "answers": done.get("answers", 0), "customers": done.get("customers", 0), "buyers": done.get("buyers", 0),
                "sales": [{"name": s["sender_name"] or "", "at": s["at"], "reseller": s["outcome"] == "reseller_sale"}
                          for s in (await store.admin_sales(uid, days))[:20]],
            })
        log = await store.q("SELECT * FROM admin_answers ORDER BY id DESC LIMIT ?", (ANSWERS_SHOWN,))
        return {
            "accounts": await self._accounts(), "account_days": self._days(14), "admins": admins,
            "perms": [{"key": key, "label": label.partition(" ")[2]} for key, label in self.h.ADMIN_PERMS.items()],
            "answers": [{"id": r["id"], "admin_id": r["admin_id"], "admin": r["admin_name"], "customer": r["sender_name"] or "",
                         "text": r["incoming"], "body": r["body"], "own": bool(r["own"]), "ok": bool(r["ok"]),
                         "learning": r["learning"], "reusable": self.c.reusable_ai_example(r["body"]),
                         "at": r["created_at"]} for r in log],
            "topic_problem": self.c.topic_problem,
            "drafts_on": self.c.ai_review_enabled(), "sale_window": herald_sales.WINDOW_DAYS,
            "sales_synced_at": await store.get("vpn_sales_observed_through", "") or None,
        }

    # -- settings ----------------------------------------------------------

    async def settings(self, days: int) -> dict[str, Any]:
        fields, panel = self.h.Settings.FIELDS, self.panel
        url, model = await self.c.lead_ai.settings()
        try:
            url = self.c.lead_ai.base_url(url) if url else ""
        except self.h.LeadAIError:
            url = ""
        return {
            "sections": [{"key": key, "title": title, "fields": [{
                "key": name, "label": fields[name][0], "unit": fields[name][1], "min": fields[name][2], "max": fields[name][3],
                "step": fields[name][4], "value": self.st.get(name), "shown": panel.fmt(name),
                "toggle": name in self.h.Settings.BOOLEAN, "hour": name in panel.HOURS, "hint": panel.HINTS.get(name, ""),
            } for name in names]} for key, (_, title, names) in panel.CATEGORIES.items()],
            "api_url": url, "model": model[:120], "rules": await self.c.lead_ai.business_context(),
            "free_text": (await self.store.get("free_reply_text") or "").strip(),
            "last_backup": await self.store.get("last_backup") or None,
        }
