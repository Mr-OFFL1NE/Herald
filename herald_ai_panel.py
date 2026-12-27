"""Owner screens for Herald AI, using the shared Control and Panel adapters."""

from __future__ import annotations

import base64
import binascii
import logging
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import herald_ai as ai
import herald_app
from herald_ai_service import MAX_TEMPLATE_BYTES

log = logging.getLogger(__name__)

_PROMPT_UPLOAD = ("📤 <b>بارگذاری پرامپت</b>", "متن خام یا فایل <code>.txt</code> با UTF-8 تا <b>۲۰۰ کیلوبایت</b> را بفرست.")
PROMPTS = {
    "ai_prompt": _PROMPT_UPLOAD,
    "ai_bizprompt": _PROMPT_UPLOAD,
    "ai_sample": ("🧪 <b>آزمایش پرامپت</b>", "یک پیام نمونهٔ مشتری را بفرست."),
    "ai_key": ("🔑 <b>کلید API</b>", "کلید Venice را در یک پیام بفرست."),
    "ai_model": ("🤖 <b>مدل</b>", "شناسهٔ مدل Venice را بفرست."),
    "ai_monthly_cap": ("💰 <b>سقف ماهانه</b>", "مبلغ را به دلار بفرست. صفر یعنی بدون سقف."),
    "ai_daily_cap": ("💰 <b>سقف روزانه</b>", "مبلغ را به دلار بفرست. صفر یعنی بدون سقف."),
}
_FILE_INPUTS = {"ai_prompt", "ai_bizprompt"}
UNPUBLISHED_INPUTS = frozenset({"ai_key", "ai_model", "ai_monthly_cap", "ai_daily_cap"})

_MODES = {"suggest": "🟡 پیشنهاد پاسخ", "auto": "🟢 پاسخ خودکار"}
_LEAD_TYPES = {"sale": "فروش", "reseller": "همکاری"}
_REPLY_MODES = {"g": "گروه", "p": "خصوصی"}
_OUTCOMES = {
    "ready": "🟡 پیشنهادی", "suggested": "🟡 پیشنهادی", "no_reply": f"🔇 {ai.NO_REPLY}",
    "sent": "✅ ارسال تأییدشده", "rejected": "❌ ردشده", "failed": "🔴 خطا",
    "uncertain": "⚠️ ارسال نامشخص", "expired": "⌛ منقضی", "obsolete": "🔒 بسته",
    "sending": "📤 در حال ارسال", "queued": "⏳ در صف",
}
_CONNECTION_CIRCLES = {"آزمایش نشده": "🟡", "موفق": "🟢", "ناموفق": "🔴"}
_RECENT_DAYS = 30
_PAGE_SIZE = 5


def _on(enabled):
    return "روشن" if enabled else "خاموش"


def _circle(enabled):
    return "🟢" if enabled else "🔴"


def _switch(enabled):
    return f"{_circle(enabled)} {_on(enabled)}"


def _bar(fraction):
    filled = int(5 * max(0, min(1, fraction)) + 0.5)
    return "▰" * filled + "▱" * (5 - filled)


def _saving(actual, estimate):
    return 100 * (estimate - actual) / estimate if estimate else 0


class AIPanel:
    def __init__(self, control):
        self.control = control
        self.store = control.store
        self.service = control.ai2
        self.bot = control.bot
        self.h = sys.modules[type(control).__module__]
        self._confirmation = {}
        self._connection = "آزمایش نشده"
        self._screens = {
            "home": self.v_home, "mode": self.v_mode, "prompt": self.v_prompt,
            "cache": self.v_cache, "history": self.v_history, "settings": self.v_settings,
        }

    def _view(self, title, lines, *rows, toast=""):
        h = self.h
        return h.View(
            "\n".join([f"<b>{title}</b>", h._SEP, *lines]),
            h._kb(*[[h._b(label, route) for label, route in row] for row in rows]),
            toast=toast,
        )

    def _error(self, text):
        return self.h.View(toast=text, alert=True)

    def is_business_owner(self, chat, user):
        return bool(chat is not None and user is not None
                    and self.control._admin_pm(chat, user) and user.id == self.control.cfg.control_chat_id)

    async def business(self, arg):
        business_id = self.h._arg([arg], 0)
        if 0 < business_id < 2**63:
            business = await self.store.lead_ai_business(business_id)
            if business is not None:
                return business
        raise ai.AIError("این کمپین دیگر فعال نیست.")

    async def on_callback(self, cq):
        panel = self.control.panel
        if not self.control._admin_pm(cq.message.chat, cq.from_user):
            await panel._answer(cq, "به این بخش دسترسی نداری.", True)
            return
        action = (cq.data or "").removeprefix("h:").removeprefix("ai:")
        if action.startswith("biz:") and not self.is_business_owner(cq.message.chat, cq.from_user):
            await panel._answer(cq, "این بخش فقط برای مدیر اصلی است.", True)
            return
        key = (cq.message.chat.id, cq.from_user.id)
        confirmation = self._confirmation.pop(key, None)
        waiting = panel._waiting.get(key)
        if waiting and waiting[0].partition(":")[0] in PROMPTS:
            panel._waiting.pop(key)
        testing = action == "settings:test" or (action.startswith("biz:") and action.endswith(":test"))
        try:
            if testing:
                await panel._answer(cq, "در حال آزمایش…")
            view = await self._route(cq, action, key, confirmation)
            if view.text:
                await panel._show(cq, view)
        except ai.AIError as error:
            view = self._error(str(error))
        except Exception as error:
            log.warning("AI panel callback failed (%s)", type(error).__name__)
            view = self._error("خطا در اجرای درخواست.")
        if not testing or view.toast:
            await panel._answer(cq, view.toast, view.alert)

    async def _route(self, cq, action, key, confirmation):
        if screen := self._screens.get(action):
            return await screen()
        if action.startswith("biz:"):
            _, arg, *parts = action.split(":")
            return await self._business_action(cq, await self.business(arg), ":".join(parts))
        if action in ("mode:suggest", "mode:auto", "mode:auto!"):
            if action == "mode:auto":
                self._confirmation[key] = time.monotonic() + self.control.panel.INPUT_TTL
                return self._view(
                    "⚠️ تأیید حالت خودکار",
                    ["پاسخ‌های واجد شرایط <b>بدون تأیید دستی</b> برای مشتری ارسال می‌شوند."],
                    [("🟢 تأیید حالت خودکار", "ai:mode:auto!"), ("🔙 بازگشت", "ai:mode")],
                )
            if action == "mode:auto!":
                if confirmation is None or time.monotonic() > confirmation:
                    return self._error("ابتدا حالت خودکار را انتخاب و تأیید کن.")
            await self.service.set_setting("mode", "auto" if action.endswith("!") else "suggest")
            view = await self.v_mode()
            view.toast = "حالت پاسخ‌دهی ذخیره شد."
            return view
        if action in ("toggle", "cache:toggle", "cache:renew", "settings:thinking"):
            name, screen = {
                "toggle": ("enabled", self.v_home),
                "cache:toggle": ("cache_enabled", self.v_cache),
                "cache:renew": ("cache_renew", self.v_cache),
                "settings:thinking": ("thinking", self.v_settings),
            }[action]
            enabled = not (await self.service.settings())[name]
            if name == "enabled":
                await self.control.set_new_ai_enabled(enabled)
            else:
                await self.service.set_setting(name, enabled)
            if name == "thinking":
                self._connection = "آزمایش نشده"
            view = await screen()
            view.toast = f"{_on(enabled)} شد."
            return view
        if action.startswith("input:"):
            mode = action[6:]
            if mode in PROMPTS or mode.startswith("ai_bizprompt:"):
                return await self.control.panel.r_input(cq, [mode])
        if action == "prompt:download":
            await self._send_document(cq, "herald_ai_prompt.txt", await self.service.template())
            return self.h.View(toast="فایل پرامپت آماده شد.")
        if action == "prompt:previous":
            try:
                current = await self.service.template()
            except ai.AIError:
                current = ""
            rows = await self.store.q(
                "SELECT body FROM ai_prompt_templates WHERE body<>? ORDER BY rowid DESC LIMIT 1", (current,),
            )
            if not rows:
                return self._error("نسخهٔ قبلی وجود ندارد.")
            await self.service.set_template(rows[0]["body"])
            self._connection = "آزمایش نشده"
            view = await self.v_prompt()
            view.toast = "نسخهٔ قبلی فعال شد."
            return view
        if action == "settings:test":
            result = await self._test()
            view = await self.v_settings()
            view.text += "\n\n" + result
            return view
        if action.startswith(("history:list:", "history:no_reply:")):
            _, kind, page = action.split(":", 2)
            return await self.v_reviews(kind, int(page) if page.isascii() and page.isdecimal() and len(page) <= 9 else 0)
        if action == "history:export":
            await self._send_document(cq, "herald_ai_history.md", await self._history_md())
            return self.h.View(toast="فایل تاریخچه آماده شد.")
        return self._error("این دکمه معتبر نیست.")

    async def _business_action(self, cq, business, action):
        business_id = business["id"]
        route = f"ai:biz:{business_id}"
        if not action:
            return self.v_business(business)
        if action == "prompt":
            return self._view(
                f"📝 پرامپت · {self.h._esc(business['name'])}",
                [f"قالب فعلی <b>{self._business_prompt_label(business)}</b>"],
                [("↩️ پیش‌فرض", f"{route}:prompt:default"), ("📤 بارگذاری اختصاصی", f"{route}:prompt:custom")],
                [("🔙 بازگشت", route)],
            )
        if action == "prompt:custom":
            return await self.control.panel.r_input(cq, ["ai_bizprompt", str(business_id)])
        if action == "test":
            sample = "سلام، برای فروش سرویس همکاری می‌کنید؟" if business["lead_type"] == "reseller" else None
            result = await self._test(sample, prompt_template=business["prompt_template"], lead_type=business["lead_type"])
            view = self.v_business(business)
            view.text += "\n\n" + result
            return view
        if action == "prompt:default":
            await self.service.set_business_template(business_id, None)
        else:
            updates = {
                "on": ("ai_enabled", not business["ai_enabled"]),
                "lead": ("lead_type", "reseller" if business["lead_type"] == "sale" else "sale"),
                "mode": ("reply_mode", "p" if business["reply_mode"] == "g" else "g"),
                "cont": ("continue_enabled", not business["continue_enabled"]),
            }
            if action not in updates:
                return self._error("این دکمه معتبر نیست.")
            await self.service.set_business_setting(business_id, *updates[action])
        return self.v_business(await self.business(str(business_id)), toast="ذخیره شد.")

    @staticmethod
    def _business_prompt_label(business):
        return "🟢 اختصاصی" if business["prompt_template"] else "🔵 پیش‌فرض"

    def v_business(self, business, *, toast=""):
        route = f"ai:biz:{business['id']}"
        enabled = business["ai_enabled"]
        status = "فعال" if enabled else "غیرفعال"
        lead = _LEAD_TYPES[business["lead_type"]]
        mode = _REPLY_MODES[business["reply_mode"]]
        continued = _switch(business["continue_enabled"])
        prompt = self._business_prompt_label(business)
        lines = [
            f"🏢 وضعیت <b>{_circle(enabled)} {status}</b>",
            f"🎯 نوع لید <b>🟢 {lead}</b>",
            f"💬 تنظیم محل پاسخ <b>🟢 {mode}</b>",
            f"🔁 ادامهٔ مکالمه <b>{continued}</b>",
            f"📝 پرامپت <b>{prompt}</b>",
        ]
        if business["lead_type"] == "reseller":
            lines.insert(3, "<i>پاسخ همکاری همیشه خصوصی است.</i>")
        return self._view(
            f"🧠 🏢 {self.h._esc(business['name'])}", lines,
            [("🔴 غیرفعال‌کردن" if enabled else "🟢 فعال‌کردن", f"{route}:on")],
            [(f"🎯 نوع لید · {lead}", f"{route}:lead"), (f"💬 محل پاسخ · {mode}", f"{route}:mode")],
            [(f"🔁 ادامهٔ مکالمه · {continued}", f"{route}:cont")],
            [("📝 پرامپت", f"{route}:prompt"), ("🧪 آزمایش", f"{route}:test")],
            [("🔙 بازگشت", "h:aibiz:0")], toast=toast,
        )

    async def _send_document(self, cq, filename, text):
        await self.bot.send_document(cq.message.chat.id, self.h.BufferedInputFile(text.encode("utf-8"), filename))

    def _key_status(self):
        return "🟢 ذخیره شده" if self.service.key_exists() else "🔴 ثبت نشده"

    def _connection_status(self):
        return f"{_CONNECTION_CIRCLES[self._connection]} {self._connection}"

    def _usd(self, value):
        return f"<b>${self.h.fa(value, 6)}</b>"

    def _savings_line(self, estimate, savings, label="صرفه‌جویی"):
        if not estimate:
            return f"📉 {label} —"
        return f"📉 {label} <b>{self.h.fa(savings, 1)}٪</b>  {_bar(savings / 100)}"

    async def _today_lines(self, day):
        fa = self.h.fa
        # Review decisions can close a card while its original job still says "suggested".
        day_start = datetime.fromisoformat(day)
        start = day_start.replace(tzinfo=timezone(timedelta(hours=self.store.tz_offset)))
        end = start + timedelta(days=1)
        rows = await self.store.q(
            "SELECT COALESCE((SELECT r.state FROM ai_reply_reviews r "
            "WHERE r.peer_id=j.peer_id AND r.message_id=j.message_id AND r.account_id=j.account_id "
            "AND r.scope LIKE 'ai%' AND r.state IN ('ready','sent','rejected','failed','uncertain','no_reply',"
            "'obsolete','expired') ORDER BY r.id DESC LIMIT 1),j.state) AS state,COUNT(*) AS n "
            "FROM ai_lead_jobs j WHERE julianday(j.created_at)>=julianday(?) AND julianday(j.created_at)<julianday(?) "
            "GROUP BY 1", (start.isoformat(), end.isoformat()),
        )
        counts = {row["state"]: row["n"] for row in rows}
        return [
            "<b>لیدهای امروز</b>",
            f"📥 دریافتی <b>{fa(sum(counts.values()))}</b>",
            f"🤖 پیشنهادی <b>{fa(counts.get('suggested', 0) + counts.get('ready', 0))}</b>",
            f"🔇 NO_REPLY <b>{fa(counts.get('no_reply', 0))}</b>",
            f"✅ تأیید/ارسال <b>{fa(counts.get('sent', 0))}</b>",
            f"❌ ردشده <b>{fa(counts.get('rejected', 0))}</b>",
            f"⚠️ خطا <b>{fa(counts.get('failed', 0) + counts.get('uncertain', 0))}</b>",
        ]

    async def _buyers_line(self):
        fa = self.h.fa
        rows = await self.store.admin_performance()
        total = sum(row["buyers"] for row in rows)
        buyers = next((row["buyers"] for row in rows if row["admin_id"] == 0), 0)
        share = 100 * buyers / total if total else 0
        return (f"🛒 خریداران هوش مصنوعی <b>{fa(buyers)}</b> · "
                f"سهم از خریداران منتسب <b>{fa(share, 1)}٪</b>  {_bar(share / 100)}")

    async def _usage(self, *, day=None):
        if day is None:
            since = datetime.fromtimestamp(self.service.now_fn(), timezone.utc) - timedelta(hours=24)
            where, value = "julianday(created_at)>=julianday(?)", since.isoformat()
        else:
            where, value = "day=?", day
        row, = await self.store.q(
            "SELECT COUNT(*) AS requests, COALESCE(SUM(prompt_tokens),0) AS input, "
            "COALESCE(SUM(completion_tokens),0) AS output, COALESCE(SUM(cache_read_tokens),0) AS reads, "
            "COALESCE(SUM(cache_write_5m_tokens+cache_write_1h_tokens),0) AS writes, "
            f"COALESCE(SUM(cost_usd),0.0) AS cost FROM ai_usage WHERE {where}", (value,),
        )
        estimate = ai.cost_usd(row["input"], row["output"], 0, 0, 0)
        return row, estimate, _saving(row["cost"], estimate)

    async def _prompt_version(self):
        try:
            _, version = await self.service.system_prompt()
        except ai.AIError:
            return None
        return version

    async def _cache_status(self, settings, version):
        if not settings["cache_enabled"]:
            return "🔴 خاموش", None
        if version is None:
            return "🔴 پرامپت در دسترس نیست", None
        rows = await self.store.q(
            "SELECT state,expires_at FROM ai_cache WHERE model=? AND prompt_version=? "
            "ORDER BY last_used_at DESC LIMIT 1", (settings["model"], version),
        )
        if not rows:
            return "🟡 هنوز ایجاد نشده", None
        row = rows[0]
        expiry = row["expires_at"]
        if row["state"] != "active":
            return "🔴 نامعتبر", expiry
        left = expiry - self.service.now_fn()
        if left <= 0:
            return "🔴 منقضی", expiry
        minutes = self.h.fa(max(1, int(left / 60)))
        return f"🟢 فعال · ⏳ <b>{minutes} دقیقه مانده</b>", expiry

    async def _weekly_cost_lines(self, day):
        today = date.fromisoformat(day)
        days = [(today - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
        rows = await self.store.q(
            "SELECT day,SUM(cost_usd) AS cost FROM ai_usage WHERE day BETWEEN ? AND ? GROUP BY day",
            (days[0], days[-1]),
        )
        cost_by_day = {row["day"]: row["cost"] for row in rows}
        costs = [cost_by_day.get(local_day, 0.0) for local_day in days]
        peak = max(costs)
        blocks = "▁▂▃▄▅▆▇█"
        chart = "".join(blocks[1 + round(6 * cost / peak)] if cost > 0 else blocks[0] for cost in costs)
        return [
            f"📈 <b>هزینهٔ {self.h.fa(len(days))} روز اخیر</b> · قدیمی به جدید",
            f"\u200e<code>{chart}</code>\u200e · بیشترین هزینهٔ روزانه {self._usd(peak)}",
        ]

    async def v_home(self):
        h = self.h
        settings = await self.service.settings()
        day = self.store.local_day()
        _, savings_base, savings = await self._usage(day=day)
        daily, monthly = await ai.spend(self.store, day, day[:7])
        cache, _ = await self._cache_status(settings, await self._prompt_version())
        power = _switch(settings["enabled"])
        caps = [
            f"📊 سقف {period} {self._usd(actual)} / {self._usd(cap)}  {_bar(actual / cap)}"
            for period, actual, cap in (
                ("روزانه", daily, settings["daily_cap"]), ("ماهانه", monthly, settings["monthly_cap"]),
            )
            if cap > 0
        ]
        return self._view(
            "🧠 مدیریت هوش مصنوعی",
            [
                f"🤖 مدل <code>{h._esc(settings['model'])}</code>",
                f"<b>{_MODES[settings['mode']]}</b> · <b>{power}</b>",
                f"🔑 کلید API {self._key_status()}",
                f"🔌 اتصال {self._connection_status()}",
                "", *await self._today_lines(day), "",
                f"⚡ کش {cache}",
                f"💰 هزینهٔ امروز {self._usd(daily)} · ماه {self._usd(monthly)}",
                self._savings_line(savings_base, savings, "صرفه‌جویی امروز"),
                *caps, "", await self._buyers_line(),
            ],
            [("🟡 حالت پاسخ‌دهی", "ai:mode"), (power, "ai:toggle")],
            [("📝 پرامپت", "ai:prompt"), ("⚡ کش و هزینه", "ai:cache")],
            [("📊 تاریخچه", "ai:history"), ("⚙️ تنظیمات", "ai:settings")],
            [("🔄 بروزرسانی", "ai:home"), ("🔙 بازگشت", "h:home")],
        )

    async def v_mode(self):
        current = (await self.service.settings())["mode"]
        return self._view(
            "💬 حالت پاسخ‌دهی",
            [
                f"حالت فعلی <b>{_MODES[current]}</b>", "",
                f"{_MODES['suggest']} · <b>ارسال پس از تأیید مدیر</b>",
                f"{_MODES['auto']} · <b>ارسال پاسخ واجد شرایط بدون تأیید دستی</b>",
            ],
            [(label, f"ai:mode:{mode}") for mode, label in _MODES.items()],
            [("🔙 بازگشت", "ai:home")],
        )

    async def v_prompt(self):
        fa = self.h.fa
        try:
            raw = await self.service.template()
            rendered, version = await self.service.system_prompt()
        except ai.AIError as error:
            version = None
            lines = [f"🔴 {self.h._esc(str(error))}"]
        else:
            size = len(raw.encode("utf-8"))
            tokens = (len(rendered.encode("utf-8")) + 3) // 4
            lines = [
                f"🏷 نسخهٔ فعال <b>{version}</b>",
                f"📄 اندازهٔ قالب <b>{fa(size)}</b> بایت",
                f"🔢 تخمین توکن پرامپت <b>{fa(tokens)}</b>",
            ]
        cache, _ = await self._cache_status(await self.service.settings(), version)
        return self._view(
            "📝 پرامپت", [*lines, f"⚡ کش {cache}"],
            [("📥 دانلود", "ai:prompt:download"), ("📤 بارگذاری", "ai:input:ai_prompt")],
            [("🧪 آزمایش", "ai:input:ai_sample"), ("⏪ نسخه قبلی", "ai:prompt:previous")],
            [("🔙 بازگشت", "ai:home")],
        )

    async def v_cache(self):
        h = self.h
        settings = await self.service.settings()
        version = await self._prompt_version()
        cache, expires = await self._cache_status(settings, version)
        usage, estimate, savings = await self._usage()
        renewal = _switch(settings["cache_renew"])
        cache_lines = [f"⚡ کش {cache}"]
        if expires is not None:
            local = timezone(timedelta(hours=self.store.tz_offset))
            expiry = datetime.fromtimestamp(expires, local).strftime("%Y-%m-%d %H:%M")
            cache_lines.append(f"⏰ انقضا <b>{h.fa(expiry)}</b>")
        return self._view(
            "⚡ کش و هزینه",
            [
                f"🤖 مدل <code>{h._esc(settings['model'])}</code>",
                f"📝 نسخهٔ پرامپت <b>{version or '—'}</b>",
                *cache_lines, f"🔄 تمدید خودکار <b>{renewal}</b>",
                "", f"<b>{h.fa(24)} ساعت اخیر</b>",
                f"📨 درخواست‌ها <b>{h.fa(usage['requests'])}</b>",
                f"📥 توکن ورودی <b>{h.fa(usage['input'])}</b> · خروجی <b>{h.fa(usage['output'])}</b>",
                f"⚡ توکن کش · خواندن <b>{h.fa(usage['reads'])}</b> · نوشتن <b>{h.fa(usage['writes'])}</b>",
                f"💰 هزینهٔ واقعی {self._usd(usage['cost'])}",
                f"🧮 تخمین بدون کش {self._usd(estimate)}",
                self._savings_line(estimate, savings),
                "", *await self._weekly_cost_lines(self.store.local_day()),
            ],
            [(f"{_switch(settings['cache_enabled'])} · کش", "ai:cache:toggle"),
             (f"{renewal} · تمدید", "ai:cache:renew")],
            [("🔙 بازگشت", "ai:home")],
        )

    async def v_history(self):
        return self._view(
            "📊 تاریخچه", [*await self._today_lines(self.store.local_day()), "", await self._buyers_line()],
            [("📋 بررسی‌ها", "ai:history:list:0"), ("🔇 NO_REPLY", "ai:history:no_reply:0")],
            [("📥 خروجی Markdown", "ai:history:export")],
            [("🔙 بازگشت", "ai:home")],
        )

    def _review_filter(self, no_reply=False):
        since = datetime.fromtimestamp(self.service.now_fn(), timezone.utc) - timedelta(days=_RECENT_DAYS)
        where = "scope LIKE 'ai%' AND julianday(COALESCE(reviewed_at,created_at))>=julianday(?)"
        if no_reply:
            where += " AND (state='no_reply' OR TRIM(draft)='NO_REPLY' COLLATE NOCASE)"
        return where, (since.isoformat(),)

    async def v_reviews(self, kind, page):
        h = self.h
        no_reply = kind == "no_reply"
        where, params = self._review_filter(no_reply)
        total, = await self.store.q(f"SELECT COUNT(*) FROM ai_reply_reviews WHERE {where}", params)
        pages = max(1, (total[0] + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(page, pages - 1)
        rows = await self.store.q(
            "SELECT id,state,incoming,draft,COALESCE(reviewed_at,created_at) AS time "
            f"FROM ai_reply_reviews WHERE {where} ORDER BY time DESC,id DESC LIMIT ? OFFSET ?",
            (*params, _PAGE_SIZE, page * _PAGE_SIZE),
        )
        lines = [f"📅 <b>{h.fa(_RECENT_DAYS)}</b> روز اخیر · صفحهٔ <b>{h.fa(page + 1)}</b> از <b>{h.fa(pages)}</b>"]
        if not rows:
            lines.append("موردی ثبت نشده.")
        for row in rows:
            state = _OUTCOMES.get(row["state"], "⚪ نامشخص")
            timestamp = h.fa(row["time"][:16].replace("T", " "))
            lines += [
                "", f"{state} · <b>#{h.fa(row['id'])}</b> · <b>{h._esc(timestamp)}</b>",
                f"📥 پیام · {h._esc((row['incoming'] or '')[:180])}",
            ]
            if row["draft"] and not no_reply:
                lines.append(f"📝 پیش‌نویس · {h._esc(row['draft'][:180])}")
        route = f"ai:history:{kind}"
        pager = []
        if page > 0:
            pager.append(("◀️ قبلی", f"{route}:{page - 1}"))
        if page + 1 < pages:
            pager.append(("▶️ بعدی", f"{route}:{page + 1}"))
        title = "🔇 NO_REPLY" if no_reply else "📋 بررسی‌های اخیر"
        return self._view(title, lines, pager, [("🔙 بازگشت", "ai:history")])

    async def _history_md(self):
        where, params = self._review_filter()
        rows = await self.store.q(
            "SELECT id,incoming,draft,state,feedback,sent_body,created_at,reviewed_at "
            f"FROM ai_reply_reviews WHERE {where} ORDER BY COALESCE(reviewed_at,created_at) DESC,id DESC", params,
        )
        lines = [f"# تاریخچهٔ هوش مصنوعی · {_RECENT_DAYS} روز اخیر", ""]
        for row in rows:
            decision = " / ".join(value for value in (row["state"], row["feedback"]) if value)
            lines += [f"## #{row['id']}", "", f"- زمان دریافت: {row['created_at']}",
                      f"- زمان تصمیم: {row['reviewed_at'] or '—'}", f"- تصمیم: {decision}", ""]
            for label, field in (("پیام ورودی", "incoming"), ("پیش‌نویس", "draft"), ("متن ارسال‌شده", "sent_body")):
                lines += [f"### {label}", "", *("    " + line for line in (row[field] or "—").splitlines()), ""]
        return "\n".join(lines)

    async def v_settings(self):
        h = self.h
        settings = await self.service.settings()
        monthly, daily = settings["monthly_cap"], settings["daily_cap"]
        thinking = _switch(settings["thinking"])
        return self._view(
            "⚙️ تنظیمات هوش مصنوعی",
            [
                f"🤖 مدل <code>{h._esc(settings['model'])}</code>",
                f"🔑 کلید API <b>{self._key_status()}</b>",
                f"💰 سقف روزانه {self._usd(daily) if daily else 'بدون سقف'}",
                f"💰 سقف ماهانه {self._usd(monthly) if monthly else 'بدون سقف'}",
                f"🧠 تفکر <b>{thinking}</b>",
                f"🔌 اتصال <b>{self._connection_status()}</b>",
            ],
            [("🔑 کلید API", "ai:input:ai_key"), ("🤖 مدل", "ai:input:ai_model")],
            [("💰 سقف ماهانه", "ai:input:ai_monthly_cap"), ("💰 سقف روزانه", "ai:input:ai_daily_cap")],
            [(f"🧠 تفکر · {thinking}", "ai:settings:thinking"), ("🔌 تست اتصال", "ai:settings:test")],
            [("🔙 بازگشت", "ai:home")],
        )

    async def input_view(self, mode, arg=""):
        if mode == "ai_bizprompt":
            try:
                return self.v_business(await self.business(arg))
            except ai.AIError:
                return await self.control.panel.v_lead_ai_businesses()
        return await (self.v_prompt() if mode in ("ai_prompt", "ai_sample") else self.v_settings())

    async def _test(self, sample=None, **options):
        if sample is not None and ai.looks_like_injection(sample):
            return "نمونه پذیرفته نشد."
        try:
            if sample is None:
                reply = await self.service.test_connection(force=True, **options)
            else:
                reply = await self.service.test_connection(sample, force=True, **options)
        except ai.AIError as error:
            self._connection = "ناموفق"
            return f"❌ {self.h._esc(str(error))}"
        self._connection = "موفق"
        return f"🧪 <b>پاسخ آزمایشی</b>\n<blockquote>{self.h._esc(reply)}</blockquote>"

    async def _prompt_text(self, message):
        if message.image is None:
            return message.text or ""
        filename, size = message.image
        if not filename.lower().endswith(".txt") or not 0 < size <= MAX_TEMPLATE_BYTES:
            raise ai.AIError("فایل باید .txt و حداکثر ۲۰۰ کیلوبایت باشد.")
        try:
            with TemporaryDirectory() as folder:
                path = Path(folder) / "prompt.txt"
                await self.bot.download(message, destination=path)
                with path.open("rb") as file:
                    raw = file.read(MAX_TEMPLATE_BYTES + 1)
                if len(raw) > MAX_TEMPLATE_BYTES:
                    raise ai.AIError("فایل باید حداکثر ۲۰۰ کیلوبایت باشد.")
                return raw.decode("utf-8")
        except ai.AIError:
            raise
        except Exception:
            raise ai.AIError("خواندن فایل UTF-8 ممکن نشد.") from None

    async def take_input(self, message, mode, arg=""):
        h = self.h
        if not self.control._admin_pm(message.chat, message.from_user) or mode not in PROMPTS:
            return h.View("به این بخش دسترسی نداری."), True
        if mode == "ai_bizprompt" and not self.is_business_owner(message.chat, message.from_user):
            return h.View("این بخش فقط برای مدیر اصلی است."), True
        text = message.text or ""
        try:
            if mode == "ai_key":
                try:
                    await message.delete()
                except Exception:
                    pass
                ai.write_key(self.service.key_path, text)
                self._connection = "آزمایش نشده"
            elif mode == "ai_prompt":
                await self.service.set_template(await self._prompt_text(message))
                self._connection = "آزمایش نشده"
            elif mode == "ai_bizprompt":
                business = await self.business(arg)
                await self.service.set_business_template(business["id"], await self._prompt_text(message))
            elif mode == "ai_sample":
                if not text.strip():
                    raise ai.AIError("یک پیام متنی بفرست.")
                result = await self._test(text)
                view = await self.v_prompt()
                view.text += "\n\n" + result
                return view, True
            else:
                if mode.endswith("_cap"):
                    text = text.replace("٫", ".")
                await self.service.set_setting(mode[3:], text)
                if mode == "ai_model":
                    self._connection = "آزمایش نشده"
        except ai.AIError as error:
            return h.View(f"❌ {h._esc(str(error))}"), False
        view = await self.input_view(mode, arg)
        view.text += "\n\n✅ ذخیره شد."
        return view, True


class AIAppDoor(herald_app.AppDoor):
    """Adapt AI callbacks and file transfers to the Jarvis panel protocol."""

    async def press(self, data, message_id):
        if data.startswith("ai:"):
            data = "h:" + data
        bot = self.control.bot
        bot.app_document = None
        try:
            response = await super().press(data, message_id)
            if document := bot.app_document:
                response["document"] = {
                    "filename": document.filename,
                    "data": base64.b64encode(document.data).decode("ascii"),
                }
            return response
        finally:
            bot.app_document = None

    async def input(self, request):
        if self._prompt() not in _FILE_INPUTS or not request.get("file"):
            return await super().input(request)
        name, encoded = request.get("filename", "prompt.txt"), request["file"]
        if not isinstance(name, str) or not isinstance(encoded, str):
            raise herald_app.BadRequest("bad file")
        if len(encoded) > 4 * ((MAX_TEMPLATE_BYTES + 2) // 3):
            raise herald_app.BadRequest("bad file size")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise herald_app.BadRequest("bad file") from None
        self.screen.begin()
        message = self.types.Message(
            self.control.bot, 0, self.types.TgChat(herald_app.CHAT_ID), self.owner,
            raw=raw, image=(name, len(raw)),
        )
        await self.control.feed_message(message)
        return self.state()

    def state(self):
        response = super().state()
        prompt = response["input"]
        if prompt and prompt["mode"] in PROMPTS:
            mode = prompt["mode"]
            prompt.update(secret=mode == "ai_key", single_line=mode in UNPUBLISHED_INPUTS, file=mode in _FILE_INPUTS)
        return response
