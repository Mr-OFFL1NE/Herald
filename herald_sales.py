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
PREBUY_TRIAL = re.compile(r"قبل(?:\s+از)?\s+خرید\b.{0,30}(?:تست|امتحان)|(?:تست|امتحان).{0,30}\bقبل(?:\s+از)?\s+خرید\b")
FREE = re.compile(r"رایگان|مجانی|مفتی|\bfree\b")
FREE_CHOICE = re.compile(
    r"(?:(?:خب|من|البته|حتما|قطعا|مسلما|مسلمن|معلومه(?: که)?)\s+)*"
    r"(?:(?:گزینه(?:ی| ی)?|همون|همان|فقط)\s+)?(?:رایگان|مجانی|مفتی|free)"
    r"(?:\s+(?:لطفا|مرسی|ممنون|البته|حتما|قطعا|مسلما|مسلمن|معلومه))*"
)
SUPPORT = re.compile(r"وصل\s*(?:نمی|نشد)|قطع\s*(?:شده|میشه|میشم)|کار\s*نمی|پشتیبانی|خطا|ارور|کانفیگم|سرویسم|پرداخت کردم|برگشت پول|استرداد")
OTHER_PROVIDER = re.compile(r"(?:یه|یک|سرویس|ربات|فروشنده|جای)\s+(?:جای\s+)?دیگه|از غیر ریون")
REPLACEMENT = re.compile(r"جایگزین|یه\s+(?:فیلترشکن|کانفیگ|vpn)\s+(?:دیگه|جدید)|چی بخرم")
SELLER_SEARCH = re.compile(r"(?:کسی|کی|دنبال).{0,30}فروشنده|فروشنده.{0,70}(?:میشناس|میشناسید|سراغ|معرفی)|\b(?:any|find)\b.{0,20}\b(?:seller|vendor)s?\b")
PAID_REQUEST = re.compile(r"\b(?:خرید|بخرم|میخرم|خریدارم|بخریم|پولی|بفروشه|بفروشید)\b")
GIVE_REQUEST = re.compile(r"\b(?:بده|بدید|بدین|بدن|بفرست|بفرسته|بفرستین|بفرستید|بفرستن)\b")
OFFERING = re.compile(r"\bبیا(?:ید|ین)?\s+.{0,30}(?:بدم|بفرستم|معرفی کنم)|\b(?:بدم|بفرستم)\b.*(?:خوای|میخوای)|کانال\s+(?:ما|خودم)")
PRIVATE_ASK = re.compile(r"\b(?:اگه|اگر)\s+داری\b|\b(?:میتونی|میشه)\s+(?:برام\s+)?(?:بفرستی|بدی)\b")
PUBLIC_ASK = re.compile(r"\b(?:دوستان|رفقا|بچهها|کسی|هرکی|یکی|شما)\b")
OWN_SERVICE = re.compile(r"خریدم|خریداری کردم|اشتراک(?:م| گرفتم)|کانفیگم|سرویسم|پرداخت کردم|تهیه کردم")
PROXY_REQUEST = re.compile(r"میخوا|میخا|لازم|نیاز|لطفا|بد(?:ه|ید|ین|ن)\b|بفرست|از کجا|سراغ|پیشنهاد|معرفی|"
                           r"\bدار(?:ین|ید|ی)\b|\b(?:کسی|کی|یکی)\s+.{0,70}\bدار(?:ه|ن)\b")
JARVIS = re.compile(r"(?:^|\W)(?:جارویس|jarvis(?:vpn_robot)?)(?:\W|$)")
LINK_REQUEST = re.compile(r"(?:^|\s)(?:لینک|ایدی|ادرس)(?:\s|$)")
RENEW = re.compile(r"تمدید|تموم شد|تمام شد|منقضی|انقضا")
OBJECTION = re.compile(r"گرون|گران|ارزون|ارزان|مطمئن|اعتماد|تضمین|کلاهبرداری|نمیارزه")
QUALITY = re.compile(r"بدون\s+قطعی|پایدار|پر\s?سرعت|مطمئن|کیفیت|اعتماد")
DECLINE = re.compile(r"(?:^|\s)(?:نمیخوام|نمیخام|نمیخواهم|لازم ندارم|نمیخرم|نمیخریم|پیام نده|مزاحم نشو|بیخیال|نمیخاد|فعلا نه|نه ممنون|صرف نظر)(?:[?\s]|$)")
UNRELATED = re.compile(r"(?:^|\W)(?:چت جی پی تی|chatgpt|openai|پرمیوم|پریمیوم|ایفون|ایپد|دلار|طلا|مسکن|گوشی دست دوم|ماشین)(?:\W|$)")
GIGABYTES = re.compile(r"(?<!\d)([0-9]{1,4})\s*(?:گیگ(?:ابایت)?|gb)\b")
VOLUME_NAME = re.compile(r"نامحدود|unlimited")
DEVICE = re.compile(r"(?:^|\s)(?:اندروید(?:ه|ی)?|اندروئید|android|ios|ایفون|ویندوز|windows|لینوکس|مک)(?:[\s?]|$)")
CONNECTION_TEST = re.compile(r"(?:کار\s*میکنه|وصل\s*میشه|جواب\s*میده)")
AFFIRMATIVE = re.compile(r"(?:اره|آره|بله|هستم|اوکی|باشه|خب|حتما|درسته)(?:\s+(?:لطفا|ممنون))?[? ]*\Z")
CHECKOUT = re.compile(r"(?:از کجا|چطوری|چجوری|چطور|نحوه|لینک|روش)\s+(?:میشه\s+|میتونم\s+)?(?:بخر|بگیر|خرید|پرداخت)|(?:مرحله|نحوه|روش)\s+پرداخت")
SHORT_VPN_REQUEST = re.compile(r"(?:vpn|وی\s?پی\s?ان|ویپیان|فیلتر\s?شکن|کانفیگ|کانفیک|پرو?کسی|پراکسی|proxy)[? ]*\Z")
RESELLER_INTENT = re.compile(
    r"فروشنده\s?(?:ام|هستم)|فروشنده\s+(?:vpn|وی\s?پی\s?ان|ویپیان|کانفیگ|فیلتر\s?شکن)\s+(?:ام|هستم)"
    r"|\bمیفروش(?:م|یم|یمش|مش)\b"
    r"|(?:خرید|قیمت|سرویس|کانفیگ|فروش)\s+عمده|همکاری\s+با\s+(?:فروشنده|همکار|موبایل)"
    r"|تعرفه\s+همکاری|درخواست\s+نمایندگی|پنل\s+نمایندگی|برای\s+مشتری(?:ام|هام|های\s+من)|\breseller\b|\bi (?:sell|resell)\b"
)
RESELLER_FOLLOWUP = re.compile(r"عمده|نمایندگی|همکاری|تعرفه|پرداخت|قیمت|چند(?:ه|\s)|چطوری|چجوری|از کجا|چقدر")
RESELLER_TOPICS = frozenset({"reseller", "reseller_active", "reseller_start", "reseller_growth"})
RESELLER_NEW = re.compile(r"تازه|شروع نکردم|میخوام (?:فروش رو )?شروع|اولین فروش|تجربه ندارم|از صفر|سودش چقد")
RESELLER_GROWTH = re.compile(r"زیر\s?نماینده|زیر\s?نمایندگی|گسترش فروش|گسترش شبکه|نماینده بگیرم|شبکه فروش")
RESELLER_ACTIVE = re.compile(r"مشتری\s?دارم|مشتریام|مشتریهام|مشتریهای من|میگیرم|دارم میفروشم|میفروشم|تعرفه|عمده|ربات اختصاصی")
PRIORITIES = {"buy": 40, "price": 40, "value": 40, "budget": 40, "lowest": 40, "compare": 35,
              "reseller_terms": 35, "reseller_bot": 35, "reseller_discover": 30, "reseller_margin": 30,
              "reseller_active": 35, "reseller": 30, "reseller_start": 30,
              "reseller_growth": 30, "trial": 25, "interest": 20, "connect": 20, "objection": 20, "support": 15, "support_check": 10,
              "free": 5, "proxy": 5}
FACT_TOKEN = re.compile(r"@[A-Za-z][A-Za-z0-9_]{4,31}|«(?:[A-Za-z][A-Za-z0-9_]{4,31}|ریون|جارویس|کانال ریون|پشتیبانی|پنل تحت وب|خرید از کیف پول|خرید سرویس|تست رایگان|درخواست نمایندگی|سرویس‌های من|تمدید سرویس)»")
LOCKED_TOKEN = re.compile(r"\[F[1-9][0-9]*\]")
CLAIM = re.compile(r"ضمانت|تضمین|همیشه|بدون قطعی|تحویل فوری|فعال شده|موجودی|تخفیف|نامحدود|بیو(?:م|ی)|تست رایگان")
STYLE_PHRASES = ("اگه", "رو", "تومن", "برات", "می‌تونی", "میتونی", "بزن", "بگیر", "به کارت میاد", "همون‌جا", "بگو", "دمت گرم", "مرسی", "حتماً", "اوکی", "یه", "الان", "راحت", "اول", "داداش", "رفیق")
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
    عمده عمدهتون همکاری همکار تعرفه نمایندگی درخواست پنل مشتریام مشتریهام چندتا میفروشین
""".split())
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(value: int) -> str:
    return f"{value:,}".replace(",", "٬").translate(FA_DIGITS)


def style_profile(replies: list[str]) -> str:
    if not replies:
        return ""
    selected = [phrase for phrase in STYLE_PHRASES if any(re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) for text in replies)]
    average = sum(len(text.split()) for text in replies) // len(replies)
    terms = f"عبارت‌های رایج ادمین: {', '.join(selected[:10])}." if selected else ""
    return f"ریتم پیام‌های ادمین حدود {max(1, average)} کلمه است. {terms} فقط جایی که طبیعی است از این سبک استفاده کن."


def lock_reply_facts(body: str) -> tuple[str, dict[str, str]]:
    facts: dict[str, str] = {}

    def lock(text: str) -> str:
        key = f"[F{len(facts) + 1}]"
        facts[key] = text
        return key

    parts = re.split(r"(?<=[.!؟?])\s+", body)
    for index, part in enumerate(parts):
        if re.search(r"\d", part):
            parts[index] = lock(part)
        else:
            parts[index] = FACT_TOKEN.sub(lambda match: lock(match[0]), part)
    return " ".join(parts), facts


def restore_reply_facts(rewrite: str, facts: dict[str, str]) -> str | None:
    rewrite = rewrite.strip()
    if not rewrite or len(rewrite) > 540 or LOCKED_TOKEN.findall(rewrite) != list(facts):
        return None
    style = LOCKED_TOKEN.sub("", rewrite)
    style = re.sub(r"\bVPN\b", "", style)
    if re.search(r"[A-Za-z\d@#<>\[\]{}:/\\]", style) or CLAIM.search(style) or re.search(r"تومن|تومان|گیگ|ساعته|روزه", style):
        return None
    if not re.search(r"[آ-ی]", style):
        return None
    return LOCKED_TOKEN.sub(lambda match: facts[match[0]], rewrite)


def addressed_elsewhere(text: str) -> bool:
    return bool(not PUBLIC_ASK.search(text) and (text.startswith("@") or PRIVATE_ASK.search(text)
                or re.search(r"\bداری\b.{0,30}(?:بفرستی|بدی)\b", text)))


NUMBERS = {"یه": 1, "یک": 1, "دو": 2, "سه": 3, "چهار": 4, "پنج": 5, "شش": 6, "شیش": 6, "هفت": 7,
           "هشت": 8, "نه": 9, "ده": 10, "پانزده": 15, "بیست": 20, "سی": 30, "چهل": 40, "پنجاه": 50,
           "شصت": 60, "هفتاد": 70, "هشتاد": 80, "نود": 90, "صد": 100, "دویست": 200}
NUMBER = r"(?:[0-9]{1,9}|" + "|".join(sorted(NUMBERS, key=len, reverse=True)) + r")"
GB = re.compile(rf"(?<![\w.])({NUMBER})\s*(?:گیگ(?:ابایت)?|gb)\b")
DURATION = re.compile(rf"(?<![\w.])({NUMBER})\s*(روز(?:ه)?|هفته(?:ای)?|ماه(?:ه)?)\b")
FRACTIONAL_SELECTION = re.compile(r"\d+\.\d+\s*(?:گیگ|gb|روز|هفته|ماه)")
DAILY_USAGE = re.compile(rf"(?:روزی|هر روز)\s+(?:حدود(?:ا)?\s+)?({NUMBER})\s*گیگ\b")
BUDGET = re.compile(r"(?:بودج(?:ه|م)\s*(?:حدودا?\s*)?|\b(?:با|تا|زیر|حداکثر)\s+)(\d{1,9})(?:\s*(هزار))?\s*(?:تومن|تومان|ت\b)")
LOWEST = re.compile(r"ارزو[ن]?ترین|ارزانترین|کمترین مبلغ|حداقل (?:مبلغ|قیمت|پرداخت|هزینه)|پایینترین قیمت")
ONLY_PROXY = re.compile(r"فقط\s+(?:یه\s+)?(?:پروکسی|پراکسی|proxy)|کانفیگ\s+(?:نه|نمیخوام|نمیخام)|کانفیگ\s+نمیخوام")
NO_LEAD = re.compile(r"^(?:فک\s+کن|فکر\s+کن|فرض\s+کن)\b")
TRIED = re.compile(r"(?:تست|امتحان)\s+(?:کردم|کردیم|گرفتم)|تستش\s+کردم")
QUALITY_TEST = re.compile(r"\bپینگ(?:ش|تون)?\b|مال شما (?:کار میکنه|وصل میشه)|روی خط.{0,20}(?:کار میکنه|وصل میشه)")
MULTI_DEVICE = re.compile(r"همزمان|دوتایی.{0,25}استفاده|(?:چند|دو|سه)\s+کاربره")
IS_URGENT = re.compile(r"(?:همین|واسه|برای|تا|فقط)\s+امشب")
UNCLEAR_END = re.compile(r"تا\s+(?:اخر|پایان)\s+هفته")
COMPARE = re.compile(r"همین حجم.{0,25}(?:ارزونتر|ارزانتر)|(?:یه جا|جای دیگه).{0,35}(?:ارزونتر|ارزانتر)")
RESELLER_DISCOVERY = re.compile(r"(?:خودم|من)\s+ربات فروش|همکاری با شما چه فایده|تامینکننده دوم")
RESELLER_COST = re.compile(r"قیمت تامین|هزینه تامین|تعرفه همکاری|تعرفه عمده|نرخ عمده")
RESELLER_MARGIN = re.compile(r"از هر فروش|سودش چقد|چند تومن.{0,20}(?:میمونه|می مونه)|حاشیه سود")
RESELLER_BOT = re.compile(r"ربات\s+(?:خودم|اختصاصی|فروش خودم)")
PAYMENT_PROBLEM = re.compile(r"پول\s+زدم|پرداخت کردم|پول دادم|سرویس(?:م)?\s+(?:نیومده|نیامده)")
JARVIS_JOIN = re.compile(r"عضو|عضویت|کانال|اسپانسر")
PURCHASE_TOPICS = frozenset({"price", "budget", "lowest", "value", "buy", "compare"})
SUPPLIER_TOPICS = frozenset({"reseller_discover", "reseller_terms", "reseller_margin", "reseller_bot"})


def as_number(token: str) -> int:
    return int(token) if token.isdecimal() else NUMBERS[token]


@dataclass(frozen=True)
class Need:
    gb: int | None = None
    days: int | None = None
    budget: int | None = None

    @classmethod
    def from_text(cls, text: str) -> Need:
        duration = DURATION.findall(text.partition("چرا باید")[0])
        days = None
        if duration:
            value, unit = duration[-1]
            days = as_number(value) * (7 if unit.startswith("هفته") else 30 if unit.startswith("ماه") else 1)
        if days is None and IS_URGENT.search(text):
            days = 1
        elif not days and ("ماهانه" in text or "ماه قبل" in text):
            days = 30
        quantities = GB.findall(text)
        gb = as_number(quantities[-1]) if quantities else None
        rate = DAILY_USAGE.search(text)
        if days and rate:
            gb = days * as_number(rate[1])
        amount = BUDGET.search(text)
        budget = int(amount[1]) * (1000 if amount[2] else 1) if amount else None
        return cls(gb, days, budget)

    @classmethod
    def in_conversation(cls, texts: list[str], current: str) -> Need:
        gb = days = budget = None
        for text in (*texts, current):
            part = cls.from_text(text)
            gb = part.gb if part.gb is not None else gb
            if part.days is not None or UNCLEAR_END.search(text):
                days = part.days
            budget = part.budget if part.budget is not None else budget
        return cls(gb, days, budget)


def decision(text: str, *, vpn: bool, only_proxy: bool, previous_reply: str = "", unrelated: bool = False,
             previous_topic: str = "", direct: bool = False) -> str | None:
    if not text or NO_LEAD.search(text) or (unrelated and not vpn):
        return None
    if DECLINE.search(text):
        return "decline" if direct and previous_topic else None
    if ONLY_PROXY.search(text) and (only_proxy or re.search(r"پروکسی|پراکسی|proxy", text)):
        return "proxy_only" if direct else None
    if JARVIS.search(text) and JARVIS_JOIN.search(text):
        return "jarvis_join"
    if OFFERING.search(text):
        return None
    need = Need.from_text(text)
    reseller = previous_topic in RESELLER_TOPICS or previous_topic in SUPPLIER_TOPICS
    if RESELLER_GROWTH.search(text) and (reseller or "نماینده" in text or "نمایندگی" in text):
        return "reseller_growth"
    if RESELLER_MARGIN.search(text):
        return "reseller_margin"
    if RESELLER_DISCOVERY.search(text):
        return "reseller_discover"
    if RESELLER_COST.search(text):
        return "reseller_terms"
    if RESELLER_BOT.search(text) and (reseller or RESELLER_NEW.search(text) or "نمایندگی" in text):
        return "reseller_bot"
    if RESELLER_INTENT.search(text) and (reseller or vpn or "نمایندگی" in text) and "عمده" in text:
        return "reseller_active"
    if reseller and RESELLER_NEW.search(text):
        return "reseller_start"
    if reseller and (need.gb is not None or need.days is not None):
        return "reseller_terms"
    if PAYMENT_PROBLEM.search(text):
        if RAVEN.search(text):
            return "support"
        return None if OTHER_PROVIDER.search(text) else "support_check"
    if MULTI_DEVICE.search(text) and (vpn or direct or "استفاده" in text):
        return "devices"
    if RENEW.search(text) and (vpn or direct or "اشتراک" in text or "سرویس" in text):
        return "renew"
    if FREE.fullmatch(text.strip(" ?")) or (FREE.search(text) and re.search(r"میخوا|میخا", text) and not TRIAL.search(text)):
        return "free"
    if (
        direct and previous_topic in ("interest", "choice", "connect") and FREE_CHOICE.fullmatch(text.strip(" ?!."))
        and FREE.search(previous_reply) and (previous_topic == "connect" or " یا " in previous_reply)
        and re.search(r"خرید|پولی", previous_reply)
    ):
        return "free"
    if LOWEST.search(text):
        return "lowest"
    if FRACTIONAL_SELECTION.search(text):
        return "price"
    if COMPARE.search(text):
        return "compare"
    if previous_topic == "compare" and AFFIRMATIVE.fullmatch(text):
        return "price"
    if need.budget is not None or "بودجه" in text:
        return "budget"
    if CHECKOUT.search(text) and (need.gb is not None or need.days is not None or previous_topic in PURCHASE_TOPICS):
        return "buy"
    if PREBUY_TRIAL.search(text) and not TRIED.search(text):
        return "trial"
    if QUALITY_TEST.search(text) and not TRIED.search(text):
        if not re.search(r"\bپینگ(?:ش|تون)?\b", text):
            return "trial"
        if vpn or direct or re.search(r"چند|چقد|چطوره|چطور میشه", text):
            return "ping"
    concrete_need = need.gb is not None or (need.days is not None and (vpn or direct or IS_URGENT.search(text) or PAID_REQUEST.search(text)))
    if (concrete_need or (direct and UNCLEAR_END.search(text))) and not re.search(r"بسته\s+اینترنت|اینترنت\s+سیمکارت", text):
        return "budget" if previous_topic == "budget" and need.gb is None else "price"
    if TRIED.search(text):
        return "buy" if re.search(r"خوب|اوکی|جواب داد|وصل شد", text) else None
    if previous_topic in PURCHASE_TOPICS and (PRICE.search(text) or UNCLEAR_END.search(text)):
        return "price"
    if OBJECTION.search(text) and previous_topic:
        return "objection"
    if vpn and (re.search(r"معرفی\s*کن|میخوام|دارین|دارید", text) or SHORT_VPN_REQUEST.fullmatch(text)):
        if not (PAID_REQUEST.search(text) or FREE.search(text) or GIVE_REQUEST.search(text) or TRIAL.search(text) or SUPPORT.search(text) or only_proxy):
            return "interest"
    return intent(text, vpn=vpn, only_proxy=only_proxy, previous_reply=previous_reply,
                  unrelated=unrelated, previous_topic=previous_topic)


def intent(text: str, *, vpn: bool, only_proxy: bool, previous_reply: str = "", unrelated: bool = False,
           previous_topic: str = "") -> str | None:
    if not text or DECLINE.search(text) or (unrelated and not vpn):
        return None
    raven = bool(RAVEN.search(text))
    request = bool(REQUEST.search(text) or SHORT_VPN_REQUEST.fullmatch(text) or GIVE_REQUEST.search(text))
    if (OFFERING.search(text) or text.startswith("مگه ")) and not PAID_REQUEST.search(text):
        return None
    if JARVIS.search(text) and (LINK_REQUEST.search(text) or JARVIS.fullmatch(text)):
        return "proxy"
    if only_proxy:
        return "proxy" if PROXY_REQUEST.search(text) or SHORT_VPN_REQUEST.fullmatch(text) else None
    explicit = vpn or raven
    reseller = previous_topic in RESELLER_TOPICS or RESELLER_INTENT.search(text) and (
        explicit or any(term in text for term in ("نمایندگی", "تعرفه همکاری", "کانفیگ عمده"))
    )
    if reseller:
        if RESELLER_GROWTH.search(text):
            return "reseller_growth"
        if RESELLER_NEW.search(text):
            return "reseller_start"
        if previous_topic in RESELLER_TOPICS:
            return "reseller_active" if RESELLER_ACTIVE.search(text) or RESELLER_FOLLOWUP.search(text) else None
        return "reseller_active" if CHECKOUT.search(text) or LINK_REQUEST.search(text) else "reseller"
    if previous_topic == "support_check" and raven and not REPLACEMENT.search(text):
        return "support"
    if SUPPORT.search(text):
        if REPLACEMENT.search(text):
            return "interest" if explicit or previous_reply else None
        if raven:
            return "support"
        if vpn and GIVE_REQUEST.search(text) and not OWN_SERVICE.search(text):
            return "interest" if PAID_REQUEST.search(text) else "free"
        if explicit and OWN_SERVICE.search(text) and not OTHER_PROVIDER.search(text) and previous_topic != "support_check":
            return "support_check"
        return None
    if raven and (LINK_REQUEST.search(text) or RAVEN.fullmatch(text)):
        return "buy"
    if PREBUY_TRIAL.search(text):
        return "trial"
    if GIGABYTES.search(text) and PRICE.search(text) and not unrelated and not re.search(r"بسته\s+اینترنت|اینترنت\s+سیمکارت", text):
        return "value" if QUALITY.search(text) else "price"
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
    if TRIAL.search(text) and (request or previous_reply or explicit):
        return "trial"
    paid = PAID_REQUEST.search(text) or SELLER_SEARCH.search(text)
    if (FREE.search(text) or (GIVE_REQUEST.search(text) and not paid)) and (explicit or (previous_reply and request)):
        return "free"
    if PRICE.search(text) or GIGABYTES.search(text):
        return "price"
    if paid and (OBJECTION.search(text) or QUALITY.search(text)):
        return "value"
    if OBJECTION.search(text) or QUALITY.search(text):
        return "objection" if request or previous_reply else None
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
    custom: bool = False

    def label(self) -> str:
        volume = f"{fa(self.gb)} گیگ" if self.gb else "مصرف منصفانه"
        return f"{volume} برای {fa(self.days)} روز می‌شه {fa(self.toman)} تومن"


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
        if topic in {"price"}:
            return ("direct", "next_step")
        return ("standard",)

    def allowed_links(self, body: str) -> str:
        catalog = self.catalog()
        for handle in (catalog["paid_bot"], catalog.get("free_bot"), catalog.get("channel")):
            if handle and HANDLE.fullmatch(handle):
                body = re.sub(rf"(?<!\w)@{re.escape(handle)}(?!\w)", "", body, flags=re.I)
        return body

    @staticmethod
    def custom_plans(custom: dict) -> list[Plan]:
        return [Plan(gb, days, amount, True) for days, row in enumerate(custom["prices"], custom["min_days"])
                for gb, amount in enumerate(row, 1) if type(amount) is int and amount > 0]

    @staticmethod
    def quote_text(topic: str, need: Need, buy: str, custom: dict | None, fresh: bool, plans: tuple[Plan, ...]) -> str:
        button = f"«{custom['button']}» توی {buy}" if custom else buy
        custom_options = SalesDesk.custom_plans(custom) if custom and fresh else []
        if topic == "lowest":
            if not custom_options:
                return f"قیمت گزینه‌های فروش رو توی {button} می‌بینی."
            cheapest = min((*plans, *custom_options), key=lambda p: (p.toman, p.days, p.gb, not p.custom))
            path = button if cheapest.custom else f"«خرید سرویس» توی {buy}"
            volume = f"{fa(cheapest.gb)} گیگ" if cheapest.gb else "پلن مصرف منصفانه"
            return f"ارزون‌ترین گزینه الان {volume} برای {fa(cheapest.days)} روزه و {fa(cheapest.toman)} تومنه. از {path} می‌تونی بگیری."
        if need.days is not None and custom and fresh and not custom["min_days"] <= need.days <= custom["max_days"]:
            if not any(p.days == need.days and (need.gb is None or p.gb == need.gb) for p in plans):
                limit = "حداقل" if need.days < custom["min_days"] else "حداکثر"
                bound = custom["min_days"] if limit == "حداقل" else custom["max_days"]
                return f"{limit} مدت خرید دلخواه توی {buy} الان {fa(bound)} روزه."
        if topic == "budget":
            if need.budget is None:
                return "حدوداً چقدر بودجه داری؟"
            if need.days is None:
                return "برای چند روز می‌خوای؟"
            if not fresh or not custom_options:
                return f"برای {fa(need.days)} روز، قیمت حجم‌های مختلف رو توی {button} چک کن."
            options = [p for p in (*plans, *custom_options) if p.days == need.days and p.gb and p.toman <= need.budget]
            if not options:
                return f"برای {fa(need.days)} روز، گزینه‌ای توی این بودجه پیدا نکردم."
            best = max(options, key=lambda p: (p.gb, -p.toman, p.custom))
            return f"برای {fa(best.days)} روز، {fa(best.gb)} گیگ توی بودجه‌ت جا می‌شه و {fa(best.toman)} تومنه."
        if need.gb is None and need.days is None:
            return "چند گیگ و برای چند روز لازم داری؟"
        if need.days is None:
            return "برای چند روز می‌خوای؟"
        if need.gb is None:
            return f"برای این {fa(need.days)} روز حدوداً چند گیگ لازم داری؟"
        matching = next((p for p in custom_options if p.gb == need.gb and p.days == need.days), None)
        if matching is None:
            matching = min((p for p in plans if p.gb == need.gb and p.days == need.days), key=lambda p: p.toman, default=None)
        if not matching:
            if custom and fresh and need.gb > custom["max_gb"]:
                return f"خرید دلخواه توی {buy} تا {fa(custom['max_gb'])} گیگه. گزینه‌های حجیم‌تر رو از «خرید سرویس» ببین."
            return f"توی {button} حجم {fa(need.gb)} گیگ و مدت {fa(need.days)} روز رو انتخاب کن تا مبلغ رو ببینی."
        if topic == "buy":
            if matching.custom:
                return f"توی {button} حجم {fa(need.gb)} گیگ و مدت {fa(need.days)} روز رو بزن، بعد «خرید از کیف پول» رو انتخاب کن."
            return f"توی «خرید سرویس» {buy} پلن {fa(need.gb)} گیگ {fa(need.days)} روزه رو بزن."
        path = button if matching.custom else f"«خرید سرویس» توی {buy}"
        return f"{matching.label()}. از {path} می‌تونی همونو بگیری."

    def offer(self, topic: str, approach: str, request: str, *, links: bool, need: Need | None = None) -> Offer:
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
        free = display(data["free_bot"]) if HANDLE.fullmatch(data.get("free_bot") or "") else "«جارویس»"
        channel = display(data["channel"]) if HANDLE.fullmatch(data.get("channel") or "") else buy
        volume = GIGABYTES.search(request)
        wants_unlimited = bool(VOLUME_NAME.search(request))
        matching = [p for p in plans if (volume and p.gb == int(volume[1])) or (wants_unlimited and p.gb == 0)]
        if plans and all(p.gb and p.days == plans[0].days for p in plans):
            items = "، ".join(f"{fa(p.gb)} گیگ {fa(p.toman)} تومن" for p in plans)
            all_plans = f"این پلن‌ها همه {fa(plans[0].days)} روزه‌ان. {items}"
        else:
            all_plans = "، ".join(p.label() for p in plans)
        if topic == "value" and plans and not (volume or wants_unlimited):
            prices = min(plans, key=lambda p: p.toman).label()
        elif matching:
            prices = "، ".join(p.label() for p in matching)
        elif volume or wants_unlimited:
            prices = ("قیمت این حجم رو اینجا ندارم. " if volume else "قیمت پلن بدون سقف رو اینجا ندارم. ")
            if plans:
                prices += all_plans
            else:
                prices += f"پلن‌های الان رو توی {buy} ببین."
        else:
            prices = all_plans or f"قیمت‌های الان رو از بخش «خرید سرویس» توی {buy} ببین"
        trial_data = data.get("trial") if fresh else None
        trial = (f"توی {buy} «تست رایگان» رو بزن و روی همون اینترنتی که استفاده می‌کنی امتحانش کن."
                 if trial_data else f"برای وضعیت تست از {buy} بپرس.")
        example = data.get("reseller_example") if fresh else None
        margin = "سود اولین فروش به قیمت فروش خودت و هزینهٔ تأمین توی پنل بستگی داره."
        if example:
            margin = (f"مثلاً {fa(example['gb'])} گیگ {fa(example['days'])} روزه با هزینهٔ تأمین {fa(example['cost'])} تومن، "
                      f"اگه {fa(example['retail'])} تومن بفروشی، {fa(example['retail'] - example['cost'])} تومن اختلاف داره، قبل از هزینه‌های دیگه.")
        custom = data.get("custom")
        need = need or Need.from_text(request)
        formats = {"buy": buy, "free": free, "channel": channel, "trial": trial, "prices": prices.rstrip(".؟"),
                   "example": margin, "buy_hint": "", "free_hint": ""}
        versions = {key: data.get(key) for key in ("paid_bot", "free_bot", "channel", "plans", "trial", "buy_enabled", "reseller_example", "custom")}
        versions["playbook"] = playbook.get("version")
        digest = hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()[:16]
        version = f"{digest}:{int(fresh)}"
        if not data.get("buy_enabled", True) and topic in (PURCHASE_TOPICS | {"interest", "objection"}):
            path = f"فعلاً خرید سرویس بسته‌ست. اگه خواستی پیگیری کنی، توی {buy} پیام بده."
            return Offer(topic, "standard", version, (path,), guidance)
        if (topic in {"price", "budget", "lowest"} and not wants_unlimited) or (topic == "buy" and need.gb and need.days):
            if FRACTIONAL_SELECTION.search(request):
                path = f"«{custom['button']}» توی {buy}" if custom else buy
                body = f"توی {path} حجم و مدت با عدد کامل انتخاب می‌شن. چند گیگ کامل و برای چند روز لازم داری؟"
            else:
                body = self.quote_text(topic, need, buy, custom, fresh, plans)
            return Offer(topic, approach, version, (body,), guidance)
        if topic == "objection" and (need.days or need.gb):
            question = "بودجه‌ت حدوداً چقدره؟" if need.days and need.gb else (
                "برای چند روز می‌خوای؟" if need.gb else "حدوداً چند گیگ لازم داری؟"
            )
            return Offer(topic, approach, version, (question,), guidance)
        if topic == "compare" and need.gb and Need.from_text(request).days:
            body = self.quote_text("price", need, buy, custom, fresh, plans)
            return Offer(topic, approach, version, (body,), guidance)
        if topic == "reseller_terms" and example and (need.gb, need.days) == (example["gb"], example["days"]):
            body = f"برای {fa(need.gb)} گیگ {fa(need.days)} روزه، هزینهٔ تأمین فعلی {fa(example['cost'])} تومنه."
            return Offer(topic, approach, version, (body,), guidance)
        if topic == "connect" and not data.get("buy_enabled", True):
            return Offer(topic, "standard", version, (f"یه کانفیگ رایگان از {free} بگیر و روی همین نت امتحانش کن.",), guidance)
        templates = card["copy"].get(approach) or next(iter(card["copy"].values()))
        return Offer(topic, approach, version, tuple(template.format_map(formats) for template in templates), guidance)
