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
MAX_TURNS = 6
DM_THREAD_HOURS = 48
PLAYBOOK_PATH = Path(__file__).with_name("herald_sales_playbook.json")
HANDLE = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}\Z")
BUYING = re.compile(r"خرید|بخر|بفروش|فروشند|اشتراک|(?:^|\s)پلن|قیمت|چند\s*(?:تومن|تومان|گیگ)|چنده|(?:^|\s)گیگ(?:\s|$)")
REQUEST = re.compile(r"خرید|بخر|بفروش|معرفی|پیشنهاد|لازم|نیاز|میخوا|میخا|میخام|دارین|دارید|داره\b|بدین|بدید|بده|میفروش|چنده|قیمت|میگیر|میشه (?:بگیر|بخر)|دنبال|از کجا|خواهش|لطفا|کسی.*(?:سراغ|شناس)|[?؟]")
RAVEN = re.compile(r"(?:^|\W)(?:ریون|ریونز|ravens?(?:_robot)?)(?:\W|$)")
PRICE = re.compile(r"قیمت|چنده|چقدر(?:ه| است)|چند (?:تومن|تومان)|تعرفه|هزینه|price")
TRIAL = re.compile(r"تست|امتحان|آزمایش|ازمایشی|trial")
FREE = re.compile(r"رایگان|مجانی|مفتی|\bfree\b")
SUPPORT = re.compile(r"(?:قطع|وصل)\s*(?:نمی|نم|شد|شده)|کار\s*نمی|قطعی|پشتیبانی|پیگیری|خطا|ارور|کانفیگم|سرویسم|پرداخت کردم|رسید|پس\s*دادن|برگشت پول|استرداد")
RENEW = re.compile(r"تمدید|تموم شد|تمام شد|منقضی|انقضا")
OBJECTION = re.compile(r"گرون|گران|ارزون|ارزان|مطمئن|اعتماد|تضمین|کلاهبرداری|نمیارزه")
DECLINE = re.compile(r"(?:^|\s)(?:نمیخوام|نمیخام|نمیخواهم|لازم ندارم|نمیخرم|نمیخریم|پیام نده|مزاحم نشو|بیخیال|نمیخاد|فعلا نه|نه ممنون|صرف نظر)(?:[?\s]|$)")
UNRELATED = re.compile(r"(?:^|\W)(?:چت جی پی تی|chatgpt|openai|پرمیوم|پریمیوم|ایفون|ایپد|دلار|طلا|مسکن|گوشی دست دوم|ماشین)(?:\W|$)")
GIGABYTES = re.compile(r"(?<!\d)([0-9]{1,4})\s*(?:گیگ(?:ابایت)?|gb)\b")
VOLUME_NAME = re.compile(r"نامحدود|unlimited")
DEVICE = re.compile(r"(?:^|\s)(?:اندروید(?:ه|ی)?|اندروئید|android|ios|ایفون|ویندوز|windows|لینوکس|مک)(?:[\s?]|$)")
CONNECTION_TEST = re.compile(r"(?:کار\s*میکنه|وصل\s*میشه|جواب\s*میده)")
AFFIRMATIVE = re.compile(r"(?:اره|آره|بله|هستم|اوکی|باشه|خب|حتما|درسته)(?:\s+(?:لطفا|ممنون))?[? ]*\Z")
CHECKOUT = re.compile(r"(?:از کجا|چطوری|چجوری|چطور|نحوه|لینک|روش)\s+(?:میشه\s+|میتونم\s+)?(?:بخر|بگیر|خرید|پرداخت)|(?:مرحله|نحوه|روش)\s+پرداخت")
SHORT_VPN_REQUEST = re.compile(r"(?:vpn|وی\s?پی\s?ان|ویپیان|فیلتر\s?شکن|کانفیگ|کانفیک|پرو?کسی|پراکسی|proxy)[? ]*\Z")
FOLLOWUP_WORDS = frozenset("""
    سلام میشه اگه اگر قبلا قبلی ببخشید لطفا ممنون یه یک چند چقدر چقدره چجوری چطوری چطور چطورش از کجا
    قیمت قیمتش قیمتتون چنده قیمتشو تومن تومان هزینه هزینهش تعرفه چقد میشه میدید میدی میدین میگیرم بگید بگی
    پلن پلنا پلنها پلنش اشتراک حجم حجمش مصرف گیگ گیگابایت gb روز روزه ماه ماهه ماهانه سال ساله یکماهه
    خودم من برام برای رو به در را و یا هم این همین اون همون شما شماها داره دارید دارین هست است باشه بفرست بفرستین
    بفرستید بهم بگیر بگیرم بگیریم بخر بخرم بخریم خرید میخوام میخام میخا میخواهم میتونم بتونم فقط نیاز لازم دارم
    تست امتحان آزمایش ازمایش آزمایشی ازمایشی رایگان مجانی محدود نامحدود ارزان ارزون گرون گران گرونه گرونتر
    ارزانتر ارزونتر مطمئن اعتماد تضمین قابل کلاهبرداری نمیارزه کمتر بیشتر مناسب گزینه کدوم کدام پیشنهاد معرفی
    روش مرحله نحوه پرداخت کنم کنیم کارت کارتی ریالی ارزی پول میدم بدم لینک ربات تمدید کنم دو سه چهار پنج شش
    اندروید اندروئید android ios ایفون ویندوز windows لینوکس مک گوشی دستگاه تا نفر نفره گیم بازی
    بله اره آره حتما خب درسته اوکی هستم الان امروز لطف نصف کامل توضیح بگو ببینم خریدش پلنتون
    اول بعد قیمتت تومنه گوشیام گوشیم اندرویده اندرویدی دارن اینترنت ایرانسل همراه اول رایتل وایفای وای فای
    روی کار میکنه وصل جواب میده بشه میشه
""".split())
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(value: int) -> str:
    return f"{value:,}".replace(",", "٬").translate(FA_DIGITS)


def intent(text: str, *, vpn: bool, only_proxy: bool, previous_reply: str = "", unrelated: bool = False) -> str | None:
    if not text or DECLINE.search(text) or SUPPORT.search(text) or re.search(r"صرف نظر", text):
        return None
    request = bool(REQUEST.search(text) or SHORT_VPN_REQUEST.fullmatch(text))
    if only_proxy:
        return "proxy" if request else None
    explicit = vpn or bool(RAVEN.search(text))
    if not explicit and (not previous_reply or unrelated or UNRELATED.search(text)):
        # A device name by itself is useful when continuing a sales conversation.
        if previous_reply and DEVICE.fullmatch(text.rstrip("? ")):
            return "device"
        return None
    if not explicit:
        # A previous VPN reply disambiguates a short follow-up, not a new product question.
        words = re.findall(r"[^\W\d_]+|\d+", text)
        if any(not (word.isdecimal() or word in FOLLOWUP_WORDS) for word in words):
            return None
    if AFFIRMATIVE.fullmatch(text):
        question = previous_reply.rsplit(".", 1)[-1]
        if "؟" not in question and "?" not in question:
            return None
        if PRICE.search(question) and TRIAL.search(question):
            return "choice"
        if TRIAL.search(question):
            return "trial"
        if PRICE.search(question):
            return "price"
        return "volume" if re.search(r"حجم|مصرف", question) else None
    if RENEW.search(text):
        return "renew"
    if TRIAL.search(text) or (FREE.search(text) and (explicit or request)):
        return "trial"
    if OBJECTION.search(text):
        return "objection"
    if PRICE.search(text) or GIGABYTES.search(text):
        return "price"
    if CHECKOUT.search(text) or BUYING.search(text):
        return "buy"
    if DEVICE.search(text) or CONNECTION_TEST.search(text):
        return "device"
    return "interest" if explicit and request else None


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
