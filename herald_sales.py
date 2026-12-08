"""Product-grounded Raven replies. The model picks copy; code supplies facts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


WINDOW_DAYS = 7
MIN_PER_APPROACH = 20
PLAYBOOK_PATH = Path(__file__).with_name("herald_sales_playbook.json")
HANDLE = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}\Z")
BUYING = re.compile(r"خرید|بخر|بفروش|فروشند|اشتراک|(?:^|\s)پلن|قیمت|چند\s*(?:تومن|تومان|گیگ)|چنده|(?:^|\s)گیگ(?:\s|$)")
REQUEST = re.compile(r"خرید|بخر|بفروش|معرفی|پیشنهاد|لازم|نیاز|میخوا|میخا|میخام|دارین|دارید|داره\b|بدین|بدید|بده|میفروش|چنده|قیمت|میگیر|میشه (?:بگیر|بخر)|دنبال|از کجا|خواهش|کسی.*(?:سراغ|شناس)|[?؟]")
PRICE = re.compile(r"قیمت|چنده|چقدر(?:ه| است)|چند (?:تومن|تومان)|تعرفه|هزینه|price")
CHANNEL_REQUEST = re.compile(r"کانال(?:تون|تان)|کانال\s+(?:خودتون|رسمی|خودت|وی\s?پی\s?ان|ویپیان|فیلترشکن)|لینک کانال")
TRIAL = re.compile(r"تست|امتحان|آزمایش|ازمایشی|trial")
FREE = re.compile(r"رایگان|مجانی|مفتی|\bfree\b")
SUPPORT = re.compile(r"(?:قطع|وصل)\s*(?:نمی|نم|شد|شده)|کار\s*نمی|قطعی|پشتیبانی|پیگیری|خطا|ارور|نصب|راه\s*اندازی|کانفیگم|سرویسم|پرداخت کردم|رسید|پس\s*دادن|برگشت پول|استرداد")
RENEW = re.compile(r"تمدید|تموم شد|تمام شد|منقضی|انقضا")
OBJECTION = re.compile(r"گرون|گران|ارزون|ارزان|مطمئن|اعتماد|تضمین|کلاهبرداری|نمیارزه")
DECLINE = re.compile(r"(?:^|\s)(?:نمیخوام|نمیخام|نمیخواهم|لازم ندارم|نمیخرم|نمیخریم|پیام نده|مزاحم نشو|بیخیال|نمیخاد)(?:\s|$)")
ROUTING_REQUEST = re.compile(r"صرف (?:نظر|نظر کردم)|(?:^|\s)(?:چت جی پی تی|chatgpt|openai|اکانت پرمیوم)(?:\s|$)")
GIGABYTES = re.compile(r"(?<!\d)([0-9]{1,4})\s*(?:گیگ(?:ابایت)?|gb)\b")
VOLUME_NAME = re.compile(r"نامحدود|unlimited")
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(value: int) -> str:
    return f"{value:,}".replace(",", "٬").translate(FA_DIGITS)


def intent(text: str, *, group: bool, vpn: bool, only_proxy: bool, known_thread: bool = False) -> str | None:
    if not text or ROUTING_REQUEST.search(text):
        return None
    if DECLINE.search(text):
        return None if group else "decline"
    if only_proxy:
        return None if group else "proxy"
    if group and (not vpn or not REQUEST.search(text)):
        return None
    if CHANNEL_REQUEST.search(text) and (not group or not BUYING.search(text)):
        return "channel"
    relevant_dm = not group and any(pattern.search(text) for pattern in (SUPPORT, RENEW, TRIAL, PRICE, FREE))
    if not (vpn or BUYING.search(text) or known_thread or relevant_dm):
        if not group and re.fullmatch(r"(?:سلام|درود|وقت بخیر)(?:\s+خوبی)?[? ]*", text):
            return "greeting"
        return None
    if SUPPORT.search(text):
        return "support"
    if RENEW.search(text):
        return "renew"
    if TRIAL.search(text):
        return "trial"
    if FREE.search(text):
        return "free"
    if OBJECTION.search(text):
        return "objection"
    if PRICE.search(text) or GIGABYTES.search(text):
        return "price"
    if BUYING.search(text):
        return "buy"
    return "interest" if REQUEST.search(text) else None


@dataclass(frozen=True)
class Plan:
    gb: int
    days: int
    toman: int

    def label(self) -> str:
        volume = f"{fa(self.gb)} گیگ" if self.gb else "مصرف منصفانه"
        return f"{volume}، {fa(self.days)} روز، {fa(self.toman)} تومان"


@dataclass(frozen=True)
class Offer:
    topic: str
    approach: str
    version: str
    options: tuple[str, ...]
    guidance: tuple[str, ...]


def wilson(paid: int, total: int) -> tuple[float, float]:
    z = 1.96
    rate = paid / total
    width = z * math.sqrt((rate * (1 - rate) + z * z / (4 * total)) / total)
    centre = rate + z * z / (2 * total)
    scale = 1 + z * z / total
    return (centre - width) / scale, (centre + width) / scale


def select_approach(choices: tuple[str, ...], buyer: int, topic: str,
                    results: dict[str, tuple[int, int]]) -> str:
    digest = hashlib.sha256(f"raven-v1:{topic}:{buyer}".encode()).digest()
    random_choice = choices[int.from_bytes(digest[:4], "big") % len(choices)]
    if len(choices) < 2 or digest[4] < 51:  # Keep a comparison group after promotion.
        return random_choice
    if any(results.get(choice, (0, 0))[1] < MIN_PER_APPROACH for choice in choices):
        return random_choice
    bounds = {choice: wilson(*results[choice]) for choice in choices}
    best = max(choices, key=lambda choice: bounds[choice][0])
    return best if bounds[best][0] > max(bounds[other][1] for other in choices if other != best) else random_choice


class SalesDesk:
    def __init__(self, path: str):
        self.path = Path(path)

    def catalog(self) -> dict[str, Any]:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not HANDLE.fullmatch(data["paid_bot"]):
            raise ValueError("Invalid paid bot username")
        return data

    @staticmethod
    def approaches(topic: str) -> tuple[str, ...]:
        if topic in {"interest", "objection", "price"}:
            return ("direct", "next_step")
        return ("standard",)

    def allowed_links(self, body: str) -> str:
        catalog = self.catalog()
        for handle in (catalog["paid_bot"], catalog.get("free_bot"), catalog.get("channel")):
            if handle and HANDLE.fullmatch(handle):
                body = re.sub(rf"(?<!\w)@{re.escape(handle)}(?!\w)", "", body, flags=re.I)
        return body

    def offer(self, topic: str, approach: str, request: str, *, links: bool) -> Offer:
        data = self.catalog()
        playbook = json.loads(PLAYBOOK_PATH.read_text(encoding="utf-8"))
        card = playbook["cards"][topic]
        guidance = tuple(playbook["principles"]) + tuple(card["guidance"])
        approved = datetime.fromisoformat(data["checked_at"])
        fresh = datetime.now(timezone.utc) - approved <= timedelta(hours=4)
        plans = tuple(Plan(p["gb"], p["days"], p["toman"]) for p in data["plans"]) if fresh else ()

        def display(handle: str) -> str:
            return f"@{handle}" if links else f"«{handle}»"

        buy = display(data["paid_bot"])
        free = display(data["free_bot"]) if HANDLE.fullmatch(data.get("free_bot", "")) else buy
        channel = display(data["channel"]) if HANDLE.fullmatch(data.get("channel", "")) else buy
        volume = GIGABYTES.search(request)
        wants_unlimited = bool(VOLUME_NAME.search(request))
        matching = [p for p in plans if (volume and p.gb == int(volume[1])) or (wants_unlimited and p.gb == 0)]
        all_plans = "، ".join(f"{fa(p.gb)} گیگ {fa(p.toman)} تومان" if p.gb else p.label() for p in plans)
        if plans and len({p.days for p in plans}) == 1:
            all_plans = f"پلن‌های {fa(plans[0].days)} روزه: {all_plans}"
        elif plans:
            all_plans = "، ".join(p.label() for p in plans)
        if matching:
            prices = "، ".join(p.label() for p in matching)
        elif volume or wants_unlimited:
            prices = ("برای این حجم قیمت ثبت‌شده‌ای ندارم. " if volume else "برای مصرف بدون سقف قیمت ثبت‌شده‌ای ندارم. ")
            if plans:
                prices += all_plans
            else:
                prices += f"پلن‌های به‌روز را در {buy} ببین."
        else:
            prices = all_plans or f"قیمت‌های به‌روز در بخش خرید سرویسِ {buy} نمایش داده می‌شن"
        trial_data = data.get("trial") if fresh else None
        trial = (f"برای امتحان اتصال، تست {fa(trial_data['hours'])} ساعته با {fa(trial_data['gb'])} گیگ حجم در {buy} هست."
                 if trial_data else f"برای بررسی امکان تست، داخل {buy} پیام بده.")
        formats = {"buy": buy, "free": free, "channel": channel, "trial": trial, "prices": prices.rstrip(".؟")}
        versions = {key: data.get(key) for key in ("paid_bot", "free_bot", "channel", "plans", "trial", "buy_enabled")}
        digest = hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()[:16]
        version = f"{digest}:{int(fresh)}"
        if not data.get("buy_enabled", True) and topic in {"interest", "price", "buy", "objection"}:
            path = f"خرید سرویس فعلاً در دسترس نیست. برای اطلاع از وضعیت، داخل {buy} پیام بده."
            return Offer(topic, "standard", version, (path,), guidance)
        templates = card["copy"].get(approach) or next(iter(card["copy"].values()))
        return Offer(topic, approach, version, tuple(template.format_map(formats) for template in templates), guidance)
