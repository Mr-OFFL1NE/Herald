"""Persian lead patterns: what people really type, and what only looks like it.

Every sentence here is written for the test. Group exports are user data and stay out of the repository.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import herald


# -- messages that must reach the team --------------------------------------

ASKS = (
    "نیاز به کانفیگ دارم",
    "نیاز فوری به یه فیلترشکن دارم",
    "نیازمند فیلترشکن خوبم",
    "فیلترشکن لازم دارم فوری",
    "یه وی پی ان لازممه برا گوشی مامانم",
    "بچه ها فیلترشکن خوب چی دارید؟",
    "فیلترشکن خوب چی‌دارید",
    "کسی فیلترشکن سالم سراغ داره؟",
    "کی وی پی ان خوب داره بهم بده",
    "دنبال یه کانفیگ خوب میگردم",
    "دنبال فیلترشکنم کسی هست؟",
    "دنبال وی پی انیم که قطع نشه",
    "یه فیلترشکن معرفی کنید که با ایرانسل جواب بده",
    "وی پی ان چی پیشنهاد میدید؟",
    "برای اندروید چه فیلترشکنی خوبه؟",
    "فیلترشکن کدوم بهتره الان؟",
    "بهترین وی پی ان الان چیه؟",
    "از کجا کانفیگ بخرم؟",
    "کانفیگ از کی بخریم مطمئن باشه",
    "خریدار کانفیگ هستم",
    "کانفیگ یه ماهه میخرم",
    "کانفیگ پولی دارید؟",
    "قیمت کانفیگ یک ماهه چنده؟",
    "وی پی ان ماهی چند؟",
    "کسی فروشنده وی پی ان مطمئن میشناسه؟",
    "میشه یه وی پی ان بهم معرفی کنید",
    "علی یه فیلترشکن برا کال بگو",
    "یه وی پی ان خوب بگید دیگه",
    "فیلترشکن خوب بگین دانلود کنم ممنون",
    "چه وی پی انی استفاده میکنید؟",
    "وی پی ان شما چیه؟",
    "فیلترشکنتون چیه انقدر خوب وصلید",
    "یه فیلترشکن که وصل شه 🥲",
    "یه وی پی ان که قطع نشه بگید",
    "کانفیگ v2ray میخوام برای آیفون",
    "سرور ویتوری کسی داره؟",
    "کانفیگ وایرگارد میخوام",
    "فیلترشکن",
    "فیلترشکن خوب",
    "سلام بچه ها فیلترشکن",
    "داری وی پی ان؟",
    "واسه یوتیوب فیلترشکن میخوایم",
    "برای گیم آیپی ثابت دارید؟",
    "ممنون میشم یه نفر فیلترشکن معرفی کنه",
    "فیلترشکن قبلیم تموم شد یکی دیگه میخوام",
    "پولی نمیخوام یه فیلترشکن رایگان معرفی کنید",
)

FREE_AND_TRIAL = (
    ("کانفیگ رایگان میخوام", "free"),
    ("کسی کانفیگ مجانی داره بفرسته؟", "free"),
    ("یکی یه کانفیگ بده", "free"),
    ("یه فیلترشکن بفرستید لطفا", "free"),
    ("کانفیگ تست دارید؟", "trial"),
    ("کانفیگ میخوام اول تست کنم بعد بخرم", "trial"),
)

PROXY_ASKS = (
    "پروکسی میخوام",
    "پروکسی لازمم",
    "پروکسی",
    "پروکسی خوب",
    "کسی پروکسی داره؟",
    "پروکسی دارید",
    "یه پروکسی قوی بفرستید",
    "پروکسی میفرستید؟",
    "پروکسی میدین لطفا",
    "کانال پروکسی خوب سراغ دارین؟",
    "پروکسی همراه اول کی داره",
    "یکی پروکسی بده نتم داغونه",
    "گروه پروکسی نداره؟",
    "پروکسی به درد بخور لطفا",
    "فقط پروکسی میخوام",
    "کانفیگ نمیخوام یه پروکسی خوب بدید",
)

MISSPELLED = (
    "فیلترشکم خوب کسی داره؟",
    "فیلترشگن خوب معرفی کنید",
    "فلیترشکن میخوام",
    "فیتلرشکن خوب دارید؟",
    "فیل ترشکن قوی میخوام",
    "فیلتر شکون خوب کی داره",
    "کانفینگ وی توری دارید؟",
    "کافینگ میخوام کسی داره",
    "کنفیگ میخوام",
    "کامفیگ خوب دارین؟",
    "کانفیق میخوام",
    "پورکسی میخوام",
    "پرکسی دارید؟",
    "پروگسی بدین",
    "پروکثی میخوام",
    "پروسکی دارید؟",
    "وی پیان خوب میخوام",
    "ویپی ان خوب دارید",
    "وی پی ن میخوام",
    "نپستر خوب کسی داره؟",
    "فیلترشکن مخام",
    "فیلترشکن مخوام بچه ها",
    "پروکسی مبخام",
    "کانفیگ میخوم",
    "فیلترشکن میخوامممممم",
    "پروکسییییییی میخوااااام",
    "پروکسییییی",
    "پروکسی میخامم",
    "فیلترشکن دارع کسی؟",
    "وی پی ان خوب کی دارع",
    "کسی پروکسی ندا ره؟",
    "فیلترشکن کیداره",
    "کسییییی فیلترشکن داره",
    "ﻓﯿﻠﺘﺮﺷﮑﻦ میخوام",
    "فـیـلـتـرشـکـن میخوام",
    "كانفيگ ميخوام",
)

FINGLISH = (
    "filtershekan mikham",
    "filter shekan khob darin?",
    "kasi vpn dare?",
    "vpn khoob moarefi konid",
    "proxy mikham",
    "proxi darid?",
    "ye proxy befrestid lotfan",
    "config mikham bacheha",
    "kanfig v2ray darid?",
    "vpn lazem daram",
    "filtershekanam vasl nemishe",
    "vpn kar nemikone",
    "ba chi vaslid?",
    "anyone have a good vpn?",
    "need a vpn",
)

COMPLAINTS = (
    "فیلترشکنم وصل نمیشه",
    "فیلترشکنم کار نمیکنه چیکار کنم",
    "وی پی انم قطع شده",
    "وی پی انم بالا نمیاد",
    "وی پی انم گوهه",
    "وی پی انم درست کار نکرده چند روزه",
    "کانفیگم خرابه",
    "کانفیگ من کار نمیکنه 🥲",
    "فیلترشکن من وصل نمیشه نمیدونم چرا",
    "فیلترشکنم هم نمیاد",
    "پروکسیام همه ریده",
    "پروکسیای من کار نمیکنن برا شمام اینطوره؟",
    "فیلترم نمیاد",
    "فیلترم کار نمیکنه",
    "فیلترم قطعه لعنتی",
    "با پروکسی وصل نمیشه",
    "با فیلتر اصلا نمیاد",
    "نه با فیلتر وصل میشم نه با پروکسی، وصل نمیشم اصلا",
    "وی پی ان هم وصل نمیشه",
    "الان که کلا فیلترشکن کارنمیکنه",
    "پروکسیا معمولا وصل نمیشن",
    "بیشتر وقتا با پروکسی وصل نمیشه",
    "vpn وصل نمیشه",
    "چرا کانفیگا وصل نمیشن",
    "چرا پروکسی جواب نمیده",
    "فیلترشکن وصل نمی شه",
    "هیچ فیلترشکنی وصل نمیشه رو ایرانسلم",
    "کلا برای من وصل نمیشه چه با وی پی ان چه با پروکسی",
    "مال من بدون فیلترشکن قطع میشه",
    "وی پی ان همه قطع شده یا فقط برا منه؟",
    "گوگلم بدون وی پی ان کار نمیکنه",
)

APP_COMPLAINTS = (
    "اینستام بالا نمیاد",
    "منم اینستام بالا نمیاد 😭",
    "یه هفته‌ست اینستام باز نمیشه",
    "اینستا من باز نمیشه",
    "تلگرام وصل نمیشه برام",
    "تلگرامم اصلا وصل نمیشه",
    "یوتیوبم لود نمیشه",
    "یوتیوب برای من باز نمیشه",
    "واتساپم کار نمیکنه",
    "کال برام بالا نمیاد چرا",
    "چت جی پی تی کار نمیکنه",
)

CONNECTED_WITH = (
    "با چی وصلید؟",
    "باچی وصلی",
    "با چی میاین کال",
    "با کدوم فیلترشکن وصل میشید",
    "بچه ها فیلتر شما هم وصل میشه؟",
    "فیلترشکن شما کار میکنه؟",
    "چه جوری وصلی انقدر راحت، با چی وصلی؟",
)

# Requests the first version of these rules dropped although the previous ruleset reported them.
GLUED_AND_LOOSE_ASKS = (
    "Vpnمیخوام واسه لپ تاپم",
    "vpnمعرفی کنید برا آیپدم",
    "بچه ها vpnمعرفی کنید لطفا",
    "رفقا\u200c\u200cکانفیگ دارین؟",
    "همگیفیلتر شکن قوی سراغ دارین؟",
    "یه فیلترشکن خوب معرفی میکنی",
    "کانفیگ مطمئن رو از کجا میخرید",
    "کانفیگ دو ماهه چند میگیرین",
    "از چه وی پی انی استفاده میکنین؟",
    "رو لپ تاپ از چه وی پی ان استفاده میکنی؟",
    "آیپی ثابت آلمان دارید یا فقط آیپی ثابت هس؟",
    "اکسپرس میخوام",
    "کانفیگگگگگ بفرستین واسه تبلتم",
)

LOOSE_COMPLAINTS = (
    "وسط جلسه فیلتر شکنم قطع شد",
    "از عصر وی پی انم قطع",
    "کانفیگم سر کلاس قط میشه",
    "رو تبلت وی پی انم روشن نمیشه",
    "پروکسیم وصل نمیکنه دیگه",
    "کانفیگم ضعیفه شبا",
    "باپروکسیم وصل نمیشه تبلتم",
    "تلگرام\u200cوفیلتر  شکنم وصل نمیشه",
    "کانفیگم تموم شد وسط مسابقه",
)

LOOSE_CONNECTED_WITH = (
    "با چی وصلی پس تو",
    "رفقا با چی وصلییییییین",
    "با چی وصلید امشب",
    "تو خونه با چی وصل هستی",
    "شماها با چه وصل هستین",
    "تو با چی وصلی سارا جان",
    "با چی وصلی شما، فیلترشکن یا پروکسی؟",
    "تو با چی انقدر انلاینی",
    "با چی وصل میشید آخه",
    "با کدوم فیلترشکن میرید کال؟",
    "شبا با چه وی پی انی میرید کال؟",
)

LONG_ADS = (
    "🛍 فروشگاه ستاره، همراه همیشگی شما\n🚀 کانفیگ پرسرعت v2ray با تست رایگان برای همهٔ اپراتورها\n"
    "💳 پرداخت آسان با درگاه و کارت بانکی، بدون معطلی و با پشتیبانی واقعی در تمام ساعات شبانه‌روز\n"
    "👉 برای دریافت کانفیگ تست وارد ربات شوید و دکمهٔ شروع را بزنید",
    "خدمات موبایل ستاره\nتعمیر گوشی و تبلت\nوی پی ان با پشتیبانی هر روزه\nنصب برنامه و انتقال اطلاعات\n"
    "از قطعی خسته شدی؟\nبا کمترین قیمت، ماهانه و سه ماهه، تک کاربر و چند کاربر\n"
    "کیفیت و سرعت را با خیال راحت به ما بسپارید\nجهت سفارش به آیدی زیر مراجعه کنید",
    "چرا اینستاگرامت هر چند روز یک بار از دسترس خارج میشه؟ چون با VPN رایگان هر دقیقه آی‌پی عوض میکنی.\n"
    "🛡 با ستاره همیشه یک آی‌پی ثابت و اختصاصی داری\n📌 ده‌ها کشور مختلف، بدون محدودیت سرعت\n"
    "تست رایگان و خرید سریع:\n🤖 @example_bot",
    "نیاز به کانفیگ سریع و پایدار داری؟ همین حالا میتونی از رباتمون بگیری\nبرای اینکه خیالت راحت باشه قبل از خرید "
    "یک اکانت تست هم آماده کردیم تا سرعت و کیفیت رو روی خط خودت ببینی و بعد تصمیم بگیری ✅",
)

# -- messages the team must not be bothered with ----------------------------

SELLERS = (
    "فیلترشکن میخوای بیا پیوی",
    "فیلترشکن میخواهی؟",
    "کانفیگ میخوایی قیمت مناسب",
    "کانفیگ نمیخوایی",
    "کانفیگ کسی نمیخواد",
    "کسی وی پی ان نمیخوان ارزون پرسرعت",
    "هیچکس کانفیگ پرسرعت نمیخواد؟",
    "کانفیگ کسی نیاز نداره",
    "کسی وی پی ان خاس بگه",
    "کسی فیلترشکن خواست پیام بده",
    "سلام، فیلترشکن و کانفیگ رایگان خواستی پیغام بده",
    "کانفیگ رایگان خواستید بگید بفرستم",
    "بیاید ازم وی پی ان بخرید میخوام گوشی بخرم",
    "میشه ازم فیلترشکن بخری",
    "فیلترشکنت تموم شد بیا ازم بخر",
    "کانفیگ بگیرم برات؟",
    "یه کانفیگ مفت گیر آوردم کی میخواد؟",
    "یکیو میشناسم کانفیگ داره میخوای بهت معرفی کنم؟",
    "یوقت کانفیگ نیاز داشتید لینک بیومه میتونید تهیه کنید",
    "وارد ربات بشید لینکش تو بیوم هست، کانفیگ رایگان میگیرید",
    "یه فیلترشکن پیدا کردم کانفیگ رایگان میده لینکشو گذاشتم بیوگرافی",
    "کانفیگ دارم از یک گیگ تا نامحدود قیمت مناسب",
    "من vpn فروشم پنلمو تازه راه انداختم حمایت کنید",
    "هرکی فیلترشکن میخواد من دارم",
    "یه سرور رایگان میخوام بدم به اولین نفری که پیوی بده",
    "سرعت بهتر از سرویس ما پیدا کنی جایزه داری، کانفیگ با کیفیت",
    "فروش کانفیگ تک کاربره و دو کاربره، پشتیبانی کامل",
    "فروش ویژه کانفیگ ۲۰ گیگ ۶۰ تومن",
    "وی پی ان نامحدود یک ماهه ۱۴۰ هزار تومن تست هم دارد",
    "ویتوری نامحدود یه ماهه ۱۳۰ تمن تست هم داره",
    "۱۰ گیگ وی پی ان ۶۵ ت",
    "کانفیگ ۳۰ گیگ ۹۰ تومن موجود شد",
    "پنل نمایندگی موجوده، کانفیگ گیگی ۳ تومن",
    "فیلترشکن پرسرعت مناسب اندروید و ios با بهترین سرعت، تست رایگان داریم",
    "کانفیگ میفروشم ارزون",
    "برای خرید کانفیگ پیام بدید",
    "فیلترشکن داریم بیاید پی",
    "عضو کانال ما بشید هر روز کانفیگ جدید",
    "کانفیگ با تخفیف ویژه، کد تخفیف تو کانالمون",
    "دنبال یه VPN پرسرعت و مطمئنی؟ پیام بده ۵ گیگ کانفیگ رایگان هدیه بگیر",
    "دوستان کسی به وی پی ان قوی نیازمند هست؟ ۳۰ گیگ ۱۲۹ هزار تومن",
    "کانفینگ با قیمت مناسب پیوی، تست رایگان یک گیگ",
)

BOTS = (
    "⫸ کاربر گرامی ◂ قفل لینک (پروکسی) در گروه فعال است و به همین دلیل پیام شما حذف شد.",
    "کاربر گرامی برای ارسال پیام و دریافت پروکسی باید عضو کانال باشید",
    "💎تمامی اعضای گروه سریعاً در گروه حاضر و فعال باشید : سارا 🟢 VPN 🟢 کسی 🟢 داره",
    "تیم ملی برد و صعود کرد، چرا کسی باور نداره؟\n\nپروکسی | پروکسی | پروکسی | پروکسی",
    "وقتی ازش پرسیدن چرا اومدی چی گفت؟\nPROXY 𓏺 PROXY 𓏺 PROXY 𓏺 PROXY",
    "همراه اول | ایرانسل\nپروکسی | پروکسی | پروکسی\nپروکسی | پروکسی | پروکسی\nخبر فوری: کی برنده میشه؟",
    "کلمه پروکسی رو دایرکت بفرست ارسال می‌شود",
    "یه پروکسی میخوام\nمنو به یه رل مهربون و پولدار وصل کنه 😂",
    "ثبت لینک در لینکدونی پربازدید فقط ۸۰ هزار تومان، بایو رو ببین",
    "بدون نیاز به فیلترشکن وارد سایت شو و جایزه بگیر",
)

SMALL_TALK = (
    "با پروکسی اومدم",
    "با فیلترشکن وصلم",
    "حله وی پی ان وصل کنم میام",
    "وایسا فیلترشکنمو روشن کنم",
    "فیلترشکنم خاموشه",
    "فیلترشکنم حرف نداره",
    "بستگی به فیلترشکن داره",
    "نه همه وی پی ان ها اینجورن ربطی به نت نداره",
    "وی پی ان باید خاموش باشه؟",
    "فیلترشکن زدی؟",
    "فیلترشکن وصل نکردی؟",
    "مگه فیلترشکن نداری؟",
    "پروکسی فرق داره",
    "پروکسیتو عوض کن",
    "فیلترشکن بزن درست میشه",
    "با پروکسی وصل نمیشه وی پی ان بزن",
    "با پروکسی وصل نمیشه باید فیلتر بزنی",
    "وی پی انت خرابه",
    "فیلترشکنت وصل نمیشه؟",
    "بچه ها وی پی ان شمام وصل نمیشه؟",
    "مشتری زنگ زده میگه کانفیگ کار نمیکنه",
    "الهی فیلترشکنتون قطع بشه",
    "قدیما ده سال منتظر هم میموندن الان تا فیلترشکن قطع میشه طرف رفته",
    "بچه ها با فیلترشکن بیاید کال",
    "فک کن کانفیگ بفروشی",
    "فیلترشکن نمیخوام مرسی",
    "وی پی ان لازم ندارم",
    "گفتی پروکسی بدین منم فرستادم بلاکم کردی",
    "بیکاری نشستی دنبال فیلترشکن میگردی",
    "ببخش پیامتو ندیدم، کانفیگ من قطع شده بود",
    "میترسم کانفیگم تموم شه",
    "با فیلترشکن خوب وصلم",
)

UNRELATED = (
    "سلام",
    "خوبی؟ چه خبر",
    "چی پیشنهاد میدی؟",
    "کدوم خوبه؟",
    "چه حوصله ای داری",
    "کی میاد بریم بیرون؟",
    "امشب شام چی بخوریم، چی پیشنهاد میدید؟",
    "یه گوشی خوب معرفی کنید",
    "کدوم گوشی خوبه بخرم؟",
    "اینستا داری؟",
    "کسی اکانت اینستا میخره؟",
    "اکانت تلگرامم کار نمیکنه ریپورت شده",
    "ربات تلگرام کار نمیکنه",
    "نت ملی شد همه چی قطعه",
    "نتم ضعیفه",
    "ماشینم کار نمیکنه",
    "ساعتم کار نمیکنه برام",
    "در خونه باز نمیشه",
    "ببینم چی جواب میده",
    "این بچه از صبح کار میکنه",
    "چی کار میکنه اونجا",
    "با چی وصلی با رعد و برق 😂",
    "ساکسیفون دوست دارم کسی داره؟",
    "فیلتر سیگار کسی داره؟",
    "فیلتر روغن ماشین از کجا بخرم؟",
    "یه فیلتر عکس خوب معرفی کنید",
    "اینستا فیلترم کرده",
    "کانفیگ مودم کسی بلده؟",
    "کانفیگ سیستم گیمینگ معرفی کنید",
    "ساخت کانفیگ روتر چجوریه؟",
    "تو دو هفته ۴۰ گیگ نت مصرف کردم",
    "الان ۶ گیگ یه ماهه گرفتم",
    "۱۵ گیگ اینترنت خریدم یک ماهه، یه هفته‌ای تموم شد",
    "یه هارد ۵۱۲ گیگ میخوام بخرم",
    "برو پایین ۱۰ گیگ سی روزه رو بزن",
    "سیم کارت ایرانسل کی داره؟",
    "تلگرام پریمیوم سه ماهه چنده؟",
    "مودمم کار نمیکنه",
    "از علی اکسپرس خرید کردی؟ کسی داره؟",
    "می خوام بخوابم",
    "دنبال کار میگردم کسی سراغ داره؟",
    "انقدر از دستش عصبانیم که دیگه تلگرامو پاک کردم",
)

# Short answers to a VPN message: they mean nothing alone and everything in that thread.
REPLIES = (
    "چی پیشنهاد میدی؟",
    "چی پیشنهاد میدین",
    "کدوم خوبه؟",
    "کدومش بهتره؟",
    "کدومو بگیرم؟",
    "چی خوبه؟",
    "قیمتش؟",
    "قیمتش چنده؟",
    "چند؟",
    "چنده",
    "از کجا بگیرم؟",
    "چطوری بخرم؟",
    "چجوری بگیرم",
    "منم میخوام",
    "به منم بده",
    "برا منم بفرست",
    "واسه منم بفرستید لطفا",
    "داری؟",
    "دارید",
    "لینکشو بده",
    "اسمش چیه؟",
    "تست میدی؟",
    "تست داره؟",
)
NOT_REPLY_REQUESTS = ("مرسی", "😂😂", "آره دیگه", "خوبه", "چی میگی", "کدوم گوشی خوبه؟", "من رفتم", "نمیخوام", "چرا؟")


class LeadPatternTests(unittest.TestCase):
    def assert_reported(self, texts, categories=None):
        for text in texts:
            with self.subTest(text=text):
                verdict = herald.classify_lead(text)
                self.assertTrue(verdict.report, (verdict.category, verdict.reasons, verdict.normalized))
                if categories:
                    self.assertIn(verdict.category, categories)

    def assert_ignored(self, texts, categories=("irrelevant", "seller")):
        for text in texts:
            with self.subTest(text=text):
                verdict = herald.classify_lead(text)
                self.assertFalse(verdict.report, (verdict.category, verdict.topic, verdict.reasons, verdict.normalized))
                self.assertIn(verdict.category, categories)

    # -- people ------------------------------------------------------------

    def test_requests_and_indirect_requests_are_leads(self):
        self.assert_reported(ASKS)

    def test_free_and_trial_requests_keep_their_category(self):
        for text, category in FREE_AND_TRIAL:
            self.assert_reported((text,), (category,))

    def test_proxy_requests_stay_in_the_proxy_category(self):
        self.assert_reported(PROXY_ASKS, ("proxy",))

    def test_misspelled_and_stretched_requests_are_leads(self):
        self.assert_reported(MISSPELLED)

    def test_finglish_and_english_requests_are_leads(self):
        self.assert_reported(FINGLISH)

    def test_vpn_and_proxy_complaints_are_connectivity_leads(self):
        # "connectivity" matters: the switch that mutes proxy requests must not mute a buyer whose proxy died.
        self.assert_reported(COMPLAINTS, ("connectivity",))

    def test_own_blocked_app_is_a_connectivity_lead(self):
        self.assert_reported(APP_COMPLAINTS, ("connectivity",))

    def test_asking_how_others_connect_is_a_lead(self):
        self.assert_reported(CONNECTED_WITH)

    def test_glued_words_and_loose_wording_are_still_leads(self):
        self.assert_reported(GLUED_AND_LOOSE_ASKS)
        self.assert_reported(LOOSE_COMPLAINTS, ("connectivity",))
        self.assert_reported(LOOSE_CONNECTED_WITH)

    def test_a_long_request_is_not_mistaken_for_an_ad(self):
        self.assert_reported((
            "سلام دوستان خوبید؟ من چند روزه درگیر نتم و هر برنامه‌ای که نصب کردم بعد از چند دقیقه از کار افتاد، هم رو وای فای "
            "خونه هم رو ایرانسل. دو تا هم از دوستام گرفتم ولی بازم فایده نداشت و کارم مونده زمین. کسی فیلترشکن خوب سراغ داره که "
            "برای کار روزانه مناسب باشه و زیاد گرون نباشه؟",
        ))

    def test_a_request_scores_above_a_bare_complaint(self):
        request = herald.classify_lead("یه فیلترشکن خوب معرفی کنید")
        own = herald.classify_lead("فیلترشکنم وصل نمیشه")
        general = herald.classify_lead("وی پی ان هم وصل نمیشه")
        self.assertGreater(request.score, own.score)
        self.assertGreater(own.score, general.score)
        self.assertGreaterEqual(general.score, herald.LEAD_REPORT_MIN)

    # -- noise ---------------------------------------------------------------

    def test_sellers_are_never_leads(self):
        self.assert_ignored(SELLERS)

    def test_clear_offers_are_labelled_seller(self):
        self.assert_ignored(SELLERS[:22], ("seller",))

    def test_long_ads_are_labelled_seller(self):
        self.assert_ignored(LONG_ADS, ("seller",))

    def test_bots_channel_footers_and_copied_jokes_are_ignored(self):
        self.assert_ignored(BOTS)

    def test_talk_about_vpns_is_ignored(self):
        self.assert_ignored(SMALL_TALK)

    def test_unrelated_messages_are_ignored(self):
        self.assert_ignored(UNRELATED, ("irrelevant",))

    def test_forwarded_and_bot_messages_are_ignored(self):
        for flag in ("from_channel", "forwarded_channel", "via_bot", "buttons", "forwarded"):
            for text in ("فیلترشکن میخوام", "وی پی انم وصل نمیشه", "اینستام بالا نمیاد"):
                with self.subTest(flag=flag, text=text):
                    self.assertFalse(herald.classify_lead(text, {flag: True}).report)

    # -- replies to a VPN message --------------------------------------------

    def test_short_replies_need_a_vpn_message_to_be_leads(self):
        for text in REPLIES:
            with self.subTest(text=text):
                self.assertFalse(herald.classify_lead(text).report)
                self.assertTrue(herald.REPLY_REQUEST_RE.fullmatch(herald.normalize_lead_text(text)))
                self.assertTrue(herald.classify_lead(text, vpn_context=True).report)
        for text in NOT_REPLY_REQUESTS:
            with self.subTest(text=text):
                self.assertFalse(herald.REPLY_REQUEST_RE.fullmatch(herald.normalize_lead_text(text)))

    # -- building blocks -----------------------------------------------------

    def test_vpn_subject(self):
        for text in ("فیلترشکن", "فیلتر شکن", "وی‌پی‌ان", "V P N نه vpn", "کانفینگ", "پروکسی", "پراکسی", "proxi",
                     "filter shekan", "ویتوری", "وی تو ری", "وایرگارد", "هیدیفای", "نپسترنت", "آیپی ثابت",
                     "فیلترم نمیاد", "با فیلتر میام کال", "یه فیلتر خوب بدید", "پروکسی و فیلتر بفرستید"):
            with self.subTest(text=text):
                self.assertTrue(herald.vpn_subject(herald.normalize_lead_text(text)))
        for text in ("سلام", "فیلتر سیگار", "فیلتر عکس", "سایت فیلتر شده", "ساکسیفون", "کانفیگ مودم", "کنفرانس",
                     "اینستا فیلترم کرد", "پست اکسپرس", "پروژه", "کافه", "علی اکسپرس"):
            with self.subTest(text=text):
                self.assertFalse(herald.vpn_subject(herald.normalize_lead_text(text)))

    def test_asks_to_buy(self):
        for text in ("کانفیگ میخوام", "کانفیگ میخوایم", "کانفیگ مخام", "کسی داره؟", "معرفی کنید", "چی پیشنهاد میدی؟",
                     "کدوم خوبه؟", "از کجا بخرم", "لازم دارم", "نیاز به کانفیگ دارم", "وی پی ان بگید",
                     "پروکسی میفرستید", "mikham", "vpn darid"):
            with self.subTest(text=text):
                self.assertTrue(herald.asks_to_buy(herald.normalize_lead_text(text)))
        for text in ("با پروکسی اومدم", "فیلترشکنم خاموشه", "بهش بگو بیاد", "سلام خوبی", "رفتم خونه"):
            with self.subTest(text=text):
                self.assertFalse(herald.asks_to_buy(herald.normalize_lead_text(text)))

    def test_normalization_repairs_spelling_without_touching_real_words(self):
        for text, expected in (
            ("می‌خوامممم", "میخوام"),
            ("وصل نمی شه", "وصل نمیشه"),
            ("پروکسیییییی", "پروکسی"),
            ("کانفینگ", "کانفیگ"),
            ("پراکسی", "پروکسی"),
            ("دارع", "داره"),
            ("کیداره", "کی داره"),
            ("باچی وصلی", "با چی وصلی"),
            ("شروع موضوع قطع سریع جمع", "شروع موضوع قطع سریع جمع"),
            ("ممنون مقرر جایی تنهایی", "ممنون مقرر جایی تنهایی"),
            ("free coffee", "free coffee"),
        ):
            with self.subTest(text=text):
                self.assertEqual(herald.normalize_lead_text(text), expected)

    def test_long_noise_is_classified_quickly(self):
        import time
        for text in ("پروکسی " * 300, "کسی " * 400, "فیلترشکن کسی یه " * 100, "می خوام " * 200, "با چی " * 300):
            started = time.perf_counter()
            herald.classify_lead(text)
            self.assertLess(time.perf_counter() - started, 0.5)


class ReplyRadarTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = herald.Store(Path(temp.name) / "leads.db")
        self.addCleanup(self.store.close)
        account_id = await self.store.add_account("One")
        cfg = herald.Config()
        cfg.admin_ids = []
        settings = herald.Settings(self.store, cfg)
        await settings.load()
        self.poster = herald.Poster(AsyncMock(), self.store, cfg, settings, account_id=account_id)
        self.sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="خریدار", last_name=""))

    async def reply(self, msg_id, text, parent):
        await self.poster._radar(-1000, SimpleNamespace(
            id=msg_id, sender_id=100 + msg_id, message=text, reply_to=SimpleNamespace(reply_to_msg_id=77),
            get_reply_message=AsyncMock(return_value=SimpleNamespace(message=parent)),
        ), self.sender)
        return await self.store.lead(-1000, msg_id)

    async def test_which_one_is_good_is_a_lead_only_under_a_vpn_message(self):
        lead = await self.reply(1, "کدوم خوبه؟", "من چند تا فیلترشکن دارم")
        self.assertEqual(lead["category"], "ad_reply")
        lead = await self.reply(2, "چی پیشنهاد میدی؟", "کانفیگ همه مدل هست")
        self.assertEqual(lead["category"], "ad_reply")
        self.assertIsNone(await self.reply(3, "کدوم خوبه؟", "دو تا گوشی دارم"))
        self.assertIsNone(await self.reply(4, "مرسی", "من چند تا فیلترشکن دارم"))


if __name__ == "__main__":
    unittest.main()
