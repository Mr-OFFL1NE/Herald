"""Render the active catalog and coordinate Herald AI requests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import herald_ai as ai
from herald_sales import HANDLE


SERVICE_DEFAULTS = {
    "ai_new_enabled": "0",
    "ai_send_mode": "suggest",
    "ai_model": ai.DEFAULT_MODEL,
    "ai_thinking": "0",
    "ai_monthly_cap": "5",
    "ai_daily_cap": "0.5",
    "ai_cache_enabled": "1",
    "ai_cache_renew": "1",
}
_SETTING_KEYS = {
    "enabled": "ai_new_enabled",
    "mode": "ai_send_mode",
    "model": "ai_model",
    "thinking": "ai_thinking",
    "monthly_cap": "ai_monthly_cap",
    "daily_cap": "ai_daily_cap",
    "cache_enabled": "ai_cache_enabled",
    "cache_renew": "ai_cache_renew",
}
_HANDLES = {"Ravens_robot": "paid_bot", "JarvisVPN_Robot": "free_bot", "RavensVPN": "channel"}
_HANDLE_PATTERN = re.compile(r"\b(?:Ravens_robot|JarvisVPN_Robot|RavensVPN)\b")
_TRIAL_BULLETS = re.compile(r"^- حجم یک گیگ(\r?\n)- اعتبار سه ساعت(?=\r?$)", re.M)
_PRICE_BLOCK = re.compile(r"^## قیمت ۳۰ روزه اقتصادی(?=\r?$).*?(?=^## قوانین اعلام قیمت\r?$)", re.M | re.S)
_PROMPT_PATH = Path(__file__).with_name("herald_ai_prompt.txt")
_CACHE_TTL_SECONDS = 3600
MAX_TEMPLATE_BYTES = 200 * 1024


def _validate_template(raw):
    if not isinstance(raw, str) or not raw.strip() or len(raw.encode("utf-8")) > MAX_TEMPLATE_BYTES:
        raise ai.AIError("قالب باید متن UTF-8 و حداکثر ۲۰۰ کیلوبایت باشد.")


def _positive_int(value):
    return type(value) is int and value > 0


def _valid_catalog(data):
    return isinstance(data, dict) and isinstance(data.get("plans"), list) and all(
        isinstance(plan, dict) and all(_positive_int(plan.get(key)) for key in ("gb", "days", "toman"))
        for plan in data["plans"]
    )


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def load_catalog(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, TypeError, RecursionError):
        raise ai.AIError("خواندن کاتالوگ قیمت ممکن نشد.") from None
    if not _valid_catalog(data):
        raise ai.AIError("ساختار کاتالوگ قیمت معتبر نیست.")
    return data


def _custom_sections(custom):
    if not isinstance(custom, dict):
        return [], []
    first, last, max_gb = (custom.get(key) for key in ("min_days", "max_days", "max_gb"))
    if not all(map(_positive_int, (first, last, max_gb))) or first > last:
        return [], []
    limits = [
        f"## خرید سفارشی\n\nمدت قابل انتخاب: {first} تا {last} روز\nحجم قابل انتخاب: ۱ تا {max_gb} گیگ\n\n"
        "حجم انتخابی برای کل دوره است.\nدر خرید چندماهه سهمیه ماهانه جداگانه تمدید نمی‌شود."
    ]
    prices = custom.get("prices")
    if not first <= 7 <= last or not isinstance(prices, list) or len(prices) <= 7 - first:
        return limits, []
    week = prices[7 - first]
    if not isinstance(week, list):
        return limits, []
    available = {gb: amount for gb, amount in enumerate(week[:max_gb], 1) if _positive_int(amount)}
    sample_volumes = [gb for gb in (1, 5) if gb in available] or list(available)[:2]
    samples = [f"{gb}GB = {available[gb]}" for gb in sample_volumes]
    return limits, samples


def _price_text(catalog, paid_bot):
    prices = defaultdict(set)
    if catalog is not None:
        for plan in catalog["plans"]:
            prices[plan["days"], plan["gb"]].add(plan["toman"])

    tiers = defaultdict(list)
    for (days, gb), amounts in sorted(prices.items()):
        tiers[days, "اقتصادی"].append((gb, min(amounts)))
        if len(amounts) > 1:
            tiers[days, "سرویس ویژه"].append((gb, max(amounts)))

    sections = []
    for (days, tier), entries in tiers.items():
        duration = "۳۰" if days == 30 else str(days)
        rows = [f"## قیمت {duration} روزه {tier}\n"]
        for gb, amount in entries:
            volume = f"{gb}GB" if gb < 200 else "Unlimited"
            rows.append(f"{volume} = {amount}")
            if gb == 200:
                rows.append("سقف مصرف منصفانهٔ این پلن نامحدود ۲۰۰ گیگ است.")
        sections.append("\n".join(rows))

    limits, samples = _custom_sections(catalog.get("custom") if catalog is not None else None)
    if samples:
        limits.append("## نمونه قیمت‌های هفت روزه خرید سفارشی\n\n" + "\n".join(samples))
    if not (prices or samples):
        sections.append(
            f"## قیمت‌های فعلی\n\nهیچ قیمتی اعلام نکن و مشتری را برای استعلام قیمت به ربات {paid_bot} هدایت کن."
        )
    guidance = (
        "برای اعلام قیمت و شرایط خرید فقط از داده‌های همین بخش استفاده کن. "
        "قیمت‌ها و اعدادِ خرید یا تست در قوانین و نمونه‌های دیگر فقط برای نمایش لحن و قالب‌اند. "
        "آن‌ها را به مشتری نقل نکن. برای مشخصات تست فقط بخش «تست رایگان سرویس پولی» را ملاک قرار بده."
    )
    return "\n\n".join([*sections, *limits, guidance])


def _catalog_handles(fields):
    handles = {}
    for original, field in _HANDLES.items():
        handle = fields.get(field)
        handles[original] = handle if isinstance(handle, str) and HANDLE.fullmatch(handle) else original
    return handles


def render_system_prompt(raw: str, catalog: dict | None) -> str:
    catalog = catalog if _valid_catalog(catalog) else None
    fields = catalog or {}
    handles = _catalog_handles(fields)
    rendered = _HANDLE_PATTERN.sub(lambda match: handles[match[0]], raw)

    trial = fields.get("trial")
    if isinstance(trial, dict) and all(_positive_int(trial.get(key)) for key in ("gb", "hours")):
        rendered = _TRIAL_BULLETS.sub(
            lambda match: f"- حجم {trial['gb']} گیگ{match[1]}- اعتبار {trial['hours']} ساعت", rendered,
        )
    else:
        rendered = _TRIAL_BULLETS.sub("- جزئیات تست رایگان را در ربات بررسی کن و عددی اعلام نکن.", rendered)

    prices = _price_text(catalog, handles["Ravens_robot"])
    newline = "\r\n" if "\r\n" in raw else "\n"
    prices = prices.replace("\n", newline)
    rendered, replacements = _PRICE_BLOCK.subn(lambda _: prices + newline * 2, rendered, count=1)
    return rendered if replacements else rendered + newline * 2 + prices


def price_allowlist(catalog):
    """Numbers the model may state: catalog prices/volumes plus fixed policy numbers."""
    values = {1, 7, 24, 25}
    volumes = {1}
    if not _valid_catalog(catalog):
        return values, volumes
    for plan in catalog["plans"]:
        values.update((plan["gb"], plan["days"], plan["toman"]))
        volumes.add(plan["gb"])
    trial = catalog.get("trial")
    if isinstance(trial, dict) and all(_positive_int(trial.get(key)) for key in ("gb", "hours")):
        values.update((trial["gb"], trial["hours"]))
        volumes.add(trial["gb"])
    custom = catalog.get("custom")
    if isinstance(custom, dict):
        first, last, max_gb = (custom.get(key) for key in ("min_days", "max_days", "max_gb"))
        if all(map(_positive_int, (first, last, max_gb))) and first <= last:
            values.update(range(first, last + 1))
            volumes.update(range(1, max_gb + 1))
            prices = custom.get("prices")
            if isinstance(prices, list):
                for week in prices:
                    if isinstance(week, list):
                        values.update(amount for amount in week if _positive_int(amount))
    return values, volumes


def _parse_setting(key, value):
    if key in ("ai_new_enabled", "ai_thinking", "ai_cache_enabled", "ai_cache_renew"):
        if type(value) in (bool, int, str) and value in (0, 1, "0", "1"):
            return value in (1, "1")
    elif key == "ai_send_mode":
        if value in ("suggest", "auto"):
            return value
    elif key == "ai_model":
        if isinstance(value, str) and 0 < len(value.strip()) <= 120:
            return value.strip()
    elif key in ("ai_monthly_cap", "ai_daily_cap") and type(value) in (float, int, str):
        try:
            cap = float(value)
        except (ValueError, OverflowError):
            pass
        else:
            if math.isfinite(cap) and cap >= 0:
                return cap
    raise ai.AIError("مقدار تنظیم هوش مصنوعی معتبر نیست.")


@dataclass
class GenerateResult:
    reply: str
    no_reply: bool
    model: str
    prompt_version: str
    usage: dict
    cost_usd: float
    cached: bool
    elapsed_s: float
    request_id: str | None


class Service:
    def __init__(self, store, *, key_path=None, base_url=ai.BASE_URL, timeout=90, now_fn=None,
                 client_factory=None, catalog_path=None, prompt_path=None, fixed_key=None,
                 model_override=None, pricing=None, max_output_tokens=None, force_enabled=False,
                 ignore_budget=False, use_cache=True, thinking_override=None):
        self.store = store
        self.key_path = key_path
        self.base_url = base_url
        self.timeout = timeout
        self.now_fn = time.time if now_fn is None else now_fn
        self.client_factory = client_factory
        self.catalog_path = catalog_path
        self.prompt_path = _PROMPT_PATH if prompt_path is None else Path(prompt_path)
        self.fixed_key = fixed_key
        self.model_override = model_override
        self.pricing = pricing
        self.max_output_tokens = max_output_tokens
        self.force_enabled = force_enabled
        self.ignore_budget = ignore_budget
        self.use_cache = use_cache
        self.thinking_override = thinking_override
        self._request_lock = asyncio.Lock()

    async def settings(self) -> dict:
        settings = {}
        for name, key in _SETTING_KEYS.items():
            default = SERVICE_DEFAULTS[key]
            value = await self.store.get(key, default)
            try:
                settings[name] = _parse_setting(key, value)
            except ai.AIError:
                settings[name] = _parse_setting(key, default)
        if self.model_override:
            settings["model"] = self.model_override
        if self.thinking_override is not None:
            settings["thinking"] = bool(self.thinking_override)
        if not self.use_cache:
            settings["cache_enabled"] = False
            settings["cache_renew"] = False
        return settings

    async def set_setting(self, name, value):
        key = _SETTING_KEYS.get(name, name)
        value = _parse_setting(key, value)
        await self.store.set(key, str(int(value)) if isinstance(value, bool) else str(value))

    async def set_business_setting(self, business_id, field, value):
        if field in ("ai_enabled", "continue_enabled"):
            valid = type(value) in (bool, int) and value in (0, 1)
        elif field == "lead_type":
            valid = value in ("sale", "reseller")
        elif field == "reply_mode":
            valid = value in ("g", "p")
        else:
            valid = False
        if not valid:
            raise ai.AIError("مقدار تنظیم هوش مصنوعی معتبر نیست.")
        changed = await self.store.ex(
            f"UPDATE lead_ai_businesses SET {field}=? WHERE id=? AND enabled=1", (value, business_id),
        )
        if not changed.rowcount:
            raise ai.AIError("این کمپین دیگر فعال نیست.")

    async def set_business_template(self, business_id, raw):
        if raw is not None:
            _validate_template(raw)
        async with self._request_lock:
            with self.store._lock, self.store._conn:
                business = self.store._conn.execute(
                    "SELECT prompt_template FROM lead_ai_businesses WHERE id=? AND enabled=1", (business_id,),
                ).fetchone()
                if business is None:
                    raise ai.AIError("این کمپین دیگر فعال نیست.")
                previous = business["prompt_template"]
                if previous == raw:
                    return
                self.store._conn.execute(
                    "UPDATE lead_ai_businesses SET prompt_template=? WHERE id=?", (raw, business_id),
                )
                if previous:
                    self.store._conn.execute(
                        "UPDATE ai_cache SET state='stale' WHERE prompt_version IN "
                        "(SELECT prompt_version FROM ai_business_prompt_versions WHERE template_sha256=?)",
                        (hashlib.sha256(previous.encode()).hexdigest(),),
                    )

    async def template(self) -> str:
        raw = await self.store.get("ai_prompt_template")
        if not raw:
            try:
                raw = self.prompt_path.read_bytes().decode("utf-8")
            except (OSError, ValueError):
                raise ai.AIError("خواندن قالب پرامپت ممکن نشد.") from None
        if not raw.strip():
            raise ai.AIError("قالب پرامپت خالی است.")
        return raw

    def _catalog(self):
        catalog = None
        if self.catalog_path is not None:
            try:
                catalog = load_catalog(self.catalog_path)
            except ai.AIError:
                # The rendered fallback prevents quoting unconfirmed prices.
                pass
        return catalog

    async def system_prompt(self) -> tuple[str, str]:
        rendered = render_system_prompt(await self.template(), self._catalog())
        version = hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:12]
        active = await ai.active_prompt(self.store)
        if active is None or active["version"] != version:
            await ai.save_prompt(self.store, rendered)
        return rendered, version

    async def set_template(self, raw: str) -> None:
        _validate_template(raw)
        catalog = self._catalog()
        try:
            previous = await self.template()
        except ai.AIError:
            previous = None
        snapshot = None
        if previous is not None and previous != raw:
            rendered = render_system_prompt(previous, catalog)
            snapshot = (hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:12], previous)
        await ai.save_prompt(
            self.store, render_system_prompt(raw, catalog), template=raw, previous_template=snapshot,
        )

    async def key(self) -> str:
        if self.fixed_key:
            return self.fixed_key
        if self.key_path is None:
            raise ai.AIError("کلید API ثبت نشده است.")
        return ai.read_key(self.key_path)

    def key_exists(self) -> bool:
        if self.fixed_key:
            return True
        if self.key_path is None:
            return False
        try:
            ai.read_key(self.key_path)
        except ai.AIError:
            return False
        return True

    def _request_date(self, now):
        if now is None and self.now_fn is time.time:
            return self.now_fn(), self.store.local_day()
        epoch = self.now_fn() if now is None else now
        local = datetime.fromtimestamp(epoch, timezone.utc) + timedelta(hours=self.store.tz_offset)
        return epoch, local.date().isoformat()

    async def _budget_allows(self, settings, day):
        return await ai.budget_allows(self.store, settings["daily_cap"], settings["monthly_cap"], day, day[:7])

    async def _request(self, api_key, payload, version, *, purpose, epoch, day):
        model = payload["model"]
        started = time.monotonic()
        try:
            if self.client_factory is None:
                client = ai.VeniceClient(api_key, model=model, base_url=self.base_url, timeout=self.timeout)
            else:
                client = self.client_factory(api_key, model, self.base_url, self.timeout)
            response = await client.chat(payload)
        except ai.AIError:
            raise
        except Exception:
            raise ai.AIError("درخواست API ناموفق بود.") from None
        elapsed = time.monotonic() - started

        if not isinstance(response, dict):
            raise ai.AIError("ساختار پاسخ API معتبر نیست.")
        request_id = response.get("id")
        if not isinstance(request_id, str):
            request_id = None
        usage = ai.parse_usage(response.get("usage"))
        cost = ai.cost_usd(
            usage["prompt_tokens"], usage["completion_tokens"], usage["cache_read_tokens"],
            usage["cache_write_5m_tokens"], usage["cache_write_1h_tokens"], pricing=self.pricing,
        )
        if "usage" in response or purpose == "cache_renew":
            await ai.record_usage(
                self.store, day=day, month=day[:7], prompt_version=version, model=model,
                request_id=request_id, purpose=purpose, usage=usage, cost=cost,
            )
        if response.get("error"):
            raise ai.AIError("درخواست API ناموفق بود.")
        if "prompt_cache_key" in payload:
            await ai.note_cache(
                self.store, payload["prompt_cache_key"], model, version, now_epoch=epoch, ttl_seconds=_CACHE_TTL_SECONDS,
            )
        return response, usage, cost, elapsed, request_id

    async def generate(self, *, lead_type, message_type, message, conversation=(), recent_responses=(),
                       now=None, force=False, prompt_template=None) -> GenerateResult:
        async with self._request_lock:
            settings = await self.settings()
            if not (settings["enabled"] or force or self.force_enabled):
                raise ai.AIError("هوش مصنوعی خاموش است.")
            epoch, day = self._request_date(now)
            if not self.ignore_budget and not await self._budget_allows(settings, day):
                raise ai.AIError("سقف هزینهٔ هوش مصنوعی پر شده است.")
            model = settings["model"]
            if ai.looks_like_injection(message):
                return GenerateResult(ai.NO_REPLY, True, model, "", ai.parse_usage(None), 0.0, False, 0.0, None)

            if prompt_template:
                catalog = self._catalog()
                rendered = render_system_prompt(prompt_template, catalog)
                version = await ai.ensure_prompt(self.store, rendered, template=prompt_template)
            else:
                rendered, version = await self.system_prompt()
                catalog = self._catalog()
            user_data = ai.build_user_payload(lead_type, message_type, message, conversation, recent_responses)
            payload = ai.build_payload(
                model, rendered, user_data, thinking=settings["thinking"], prompt_version=version,
                cache=settings["cache_enabled"],
                max_output_tokens=self.max_output_tokens or (4096 if settings["thinking"] else 300),
            )
            api_key = await self.key()
            handles = _catalog_handles(catalog or {}).values()
            total_usage = ai.parse_usage(None)
            total_cost = total_elapsed = 0.0
            for attempt in range(2):
                response, usage, cost, elapsed, request_id = await self._request(
                    api_key, payload, version, purpose="reply", epoch=epoch, day=day,
                )
                for field, count in usage.items():
                    total_usage[field] += count
                total_cost += cost
                total_elapsed += elapsed
                reply, _ = ai.extract_reply(response)
                try:
                    reply = ai.validate_reply(reply, secrets=(api_key,), system_text=rendered, handles=handles)
                except (ai.InvalidReplyCharacters, ai.LatinOpening) as error:
                    if attempt:
                        raise
                    if isinstance(error, ai.LatinOpening):
                        correction = {
                            "role": "user",
                            "content": (
                                "پاسخ قبلی با حرف انگلیسی شروع شده بود. دوباره فقط متن پاسخ را بنویس. "
                                "اولین حرف پاسخ را فارسی بگذار و نام ربات یا برنامه را وسط جمله بیاور."
                            ),
                        }
                        payload = {**payload, "messages": [*payload["messages"], correction]}
                else:
                    break
        if reply != ai.NO_REPLY:
            allowed, volumes = price_allowlist(catalog)
            ai.check_price_claims(reply, allowed, volumes)
        return GenerateResult(reply, reply == ai.NO_REPLY, model, version, total_usage, total_cost,
                              total_usage["cache_read_tokens"] > 0, total_elapsed, request_id)

    def validate_draft(self, body: str) -> str:
        """Re-check a stored draft against the current catalog before any send."""
        catalog = self._catalog()
        body = ai.normalize_reply_text(body, handles=_catalog_handles(catalog or {}).values())
        ai.check_reply_opening(body)
        allowed, volumes = price_allowlist(catalog)
        ai.check_price_claims(body, allowed, volumes)
        return body

    async def renew_due(self, now=None) -> list[str]:
        renewed = []
        async with self._request_lock:
            epoch, day = self._request_date(now)
            for row in await ai.cache_due(self.store, epoch):
                settings = await self.settings()
                if not (settings["enabled"] and settings["cache_enabled"] and settings["cache_renew"]):
                    break
                version = row["prompt_version"]
                cached = await self.store.q(
                    "SELECT p.body FROM ai_cache c LEFT JOIN ai_prompts p ON p.version=c.prompt_version "
                    "WHERE c.key=? AND c.prompt_version=? AND c.state='active'", (row["key"], version),
                )
                if not cached:
                    continue
                body = cached[0]["body"]
                if body is None:
                    await self.store.ex(
                        "UPDATE ai_cache SET state='stale' WHERE key=? AND prompt_version=?",
                        (row["key"], version),
                    )
                    continue
                if row["model"] != settings["model"]:
                    continue
                if not await self._budget_allows(settings, day):
                    break
                try:
                    api_key = await self.key()
                except ai.AIError:
                    break

                payload = ai.build_payload(
                    row["model"], body, ".", thinking=False, max_output_tokens=1, prompt_version=version,
                )
                payload["prompt_cache_key"] = row["key"]
                await self._request(api_key, payload, version, purpose="cache_renew", epoch=epoch, day=day)
                renewed.append(row["key"])
        return renewed

    async def test_connection(self, sample_message="سلام، قیمت کانفیگ ۳۰ گیگ چنده؟", *,
                              force=False, prompt_template=None, lead_type="sale") -> str:
        result = await self.generate(
            lead_type=lead_type, message_type="initial", message=sample_message, force=force,
            prompt_template=prompt_template,
        )
        return result.reply
