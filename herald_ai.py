"""Venice replies and persistent AI state for Herald."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import unicodedata
from contextlib import suppress
from datetime import datetime, timezone
from http.client import HTTPException
from math import isclose
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BASE_URL = "https://api.venice.ai/api/v1"
DEFAULT_MODEL = "claude-haiku-5-5"
NO_REPLY = "NO_REPLY"
HAIKU_PRICING = {
    "input": 0.10, "output": 0.50, "cache_read": 0.01,
    "cache_write_5m": 0.125, "cache_write_1h": 0.20,
}

_TOKEN_FIELDS = (
    "prompt_tokens", "completion_tokens", "cache_read_tokens",
    "cache_write_5m_tokens", "cache_write_1h_tokens", "reasoning_tokens",
)
_MAX_RESPONSE_BYTES = 256 * 1024
_HTTP_ERRORS = {
    401: "کلید API پذیرفته نشد (۴۰۱).",
    402: "اعتبار حساب API کافی نیست (۴۰۲).",
    403: "دسترسی به API مجاز نیست (۴۰۳).",
    404: "مسیر API یا مدل پیدا نشد (۴۰۴).",
    429: "سقف درخواست‌های API پر شده است (۴۲۹).",
}


class AIError(Exception):
    """A short error safe to show in the admin panel."""


class InvalidReplyCharacters(AIError):
    """The model or a stored draft contains invalid Unicode characters."""


class LatinOpening(AIError):
    """The first letter of a reply is outside the Arabic script."""


def read_key(path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
                raise AIError("مجوز فایل کلید API باید ۶۰۰ باشد.")
            value = file.read().strip()
    except (OSError, ValueError):
        raise AIError("خواندن فایل کلید API ممکن نشد.") from None
    if not value:
        raise AIError("کلید API خالی است.")
    if len(value) > 500 or any(char.isspace() or ord(char) < 32 for char in value):
        raise AIError("کلید API معتبر نیست.")
    return value


def write_key(path, value):
    value = value.strip() if isinstance(value, str) else ""
    if not value:
        raise AIError("کلید API خالی است.")
    if len(value) > 500 or any(char.isspace() or ord(char) < 32 for char in value):
        raise AIError("کلید API معتبر نیست.")
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=Path(path).parent, delete=False) as file:
            temporary = file.name
            os.fchmod(file.fileno(), 0o600)
            file.write(value)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
    except (OSError, ValueError):
        raise AIError("ذخیرهٔ کلید API ممکن نشد.") from None
    finally:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary)


def cost_usd(prompt_tokens, completion_tokens, cache_read_tokens, cache_write_5m_tokens,
             cache_write_1h_tokens, pricing=None) -> float:
    rates = HAIKU_PRICING if pricing is None else pricing
    uncached = max(0, prompt_tokens - cache_read_tokens - cache_write_5m_tokens - cache_write_1h_tokens)
    return (
        uncached * rates["input"] + completion_tokens * rates["output"]
        + cache_read_tokens * rates["cache_read"] + cache_write_5m_tokens * rates["cache_write_5m"]
        + cache_write_1h_tokens * rates["cache_write_1h"]
    ) / 1_000_000


def _token_count(details, key):
    try:
        return max(0, int(details.get(key, 0))) if isinstance(details, dict) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def parse_usage(usage, used_ttl="1h") -> dict:
    usage = usage if isinstance(usage, dict) else {}
    write_5m = _token_count(usage, "cache_creation_5m_input_tokens")
    write_1h = _token_count(usage, "cache_creation_1h_input_tokens")
    if not (write_5m or write_1h):
        total = _token_count(usage, "cache_creation_input_tokens")
        if used_ttl == "5m":
            write_5m = total
        else:
            write_1h = total
    return {
        "prompt_tokens": _token_count(usage, "prompt_tokens"),
        "completion_tokens": _token_count(usage, "completion_tokens"),
        "cache_read_tokens": _token_count(usage.get("prompt_tokens_details"), "cached_tokens"),
        "cache_write_5m_tokens": write_5m,
        "cache_write_1h_tokens": write_1h,
        "reasoning_tokens": _token_count(usage.get("completion_tokens_details"), "reasoning_tokens"),
    }


def build_payload(model, system_text, user_data, *, thinking=False, max_output_tokens=300,
                  prompt_version="", ttl="1h", cache=True) -> dict:
    system_block = {"type": "text", "text": system_text}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": [system_block]},
            {"role": "user", "content": user_data if isinstance(user_data, str) else json.dumps(
                user_data, ensure_ascii=False)},
        ],
        "max_completion_tokens": max_output_tokens,
        "stream": False,
        "venice_parameters": {"include_venice_system_prompt": False, "disable_thinking": not thinking},
    }
    if cache:
        system_block["cache_control"] = {"type": "ephemeral", "ttl": ttl}
        payload["prompt_cache_key"] = hashlib.sha256(f"venice|{model}|{prompt_version}".encode()).hexdigest()[:32]
    if not thinking:
        payload["reasoning"] = {"enabled": False}
    return payload


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class VeniceClient:
    def __init__(self, api_key, *, base_url=BASE_URL, model=DEFAULT_MODEL, timeout=90):
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    async def chat(self, payload) -> dict:
        return await asyncio.to_thread(self._post, {"model": self.model, **payload})

    def _post(self, payload):
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request = Request(f"{self.base_url}/chat/completions", data=body, headers=headers, method="POST")
            if request.type not in ("http", "https"):
                raise AIError("آدرس API باید HTTP یا HTTPS باشد.")
            with self._opener.open(request, timeout=self.timeout) as response:
                expected_length = response.length
                data = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            error.close()
            code = error.code
            if 300 <= code < 400:
                raise AIError("تغییر مسیر API رد شد.") from None
            if 500 <= code < 600:
                raise AIError("سرویس API با خطای سرور روبه‌رو شد.") from None
            raise AIError(_HTTP_ERRORS.get(code, f"درخواست API ناموفق بود (HTTP {code}).")) from None
        except (URLError, OSError, HTTPException, ValueError):
            raise AIError("ارتباط با API برقرار نشد یا دیر پاسخ داد.") from None
        if len(data) > _MAX_RESPONSE_BYTES:
            raise AIError("پاسخ API بیش از حد بزرگ است.")
        if expected_length is not None and len(data) < expected_length:
            raise AIError("پاسخ API ناقص دریافت شد.")
        try:
            result = json.loads(data)
        except (ValueError, RecursionError):
            raise AIError("پاسخ API قالب JSON معتبر ندارد.") from None
        if not isinstance(result, dict):
            raise AIError("ساختار پاسخ API معتبر نیست.")
        return result


_REASONING_END = re.compile(r"<\s*/\s*(?:think(?:ing)?|analysis|reasoning)\s*>", re.I)
_REASONING_TAG = re.compile(r"<\s*/?\s*(?:think(?:ing)?|analysis|reasoning)\b|<\|(?:analysis|reasoning)\|>", re.I)
_FORMATTED_REPLY = re.compile(r"```|~~~|^[ \t]*#{1,6}(?:\s|$)|^[ \t]*\S[^\n]*\n[ \t]*(?:=+|-+)[ \t]*$", re.M)
_LEAK_MARKERS = ("# نقش و هدف", "قوانین لحن و نگارش", "system prompt", "پرامپت سیستمی")
_REPLY_LETTERS = str.maketrans("يك", "یک")
_PLAN_WORDS = {"vip": "ویژه", "unlimited": "نامحدود", "gb": "گیگ"}
_PLAN_WORD = re.compile(r"(?<!@)\b(?ai:vip|unlimited|gb)\b")
_REPLY_WHITESPACE = " \t\r\n"


def extract_reply(result) -> tuple[str, dict]:
    try:
        choice = result["choices"][0]
        finish = choice.get("finish_reason")
        content = choice["message"]["content"]
    except (AttributeError, KeyError, IndexError, TypeError):
        raise AIError("مدل متن پاسخ برنگرداند.") from None
    if finish in ("length", "content_filter", "tool_calls"):
        raise AIError("مدل پاسخ نهایی کاملی برنگرداند.")
    if isinstance(content, str):
        # Some templates prefill the opening tag, so only the closing tag appears.
        content = _REASONING_END.split(content)[-1].strip(_REPLY_WHITESPACE)
    if not isinstance(content, str) or not content:
        raise AIError("مدل متن پاسخ برنگرداند.")
    usage = result.get("usage")
    return content, usage if isinstance(usage, dict) else {}


def normalize_reply_text(text, *, handles=()) -> str:
    if not isinstance(text, str):
        raise AIError("متن پاسخ معتبر نیست.")
    if any(char not in _REPLY_WHITESPACE + "\u200c" and
           (char == "\ufffd" or unicodedata.category(char).startswith("C")) for char in text):
        raise InvalidReplyCharacters("متن پاسخ نویسهٔ خراب یا نامعتبر دارد.")
    protected = {handle.casefold() for handle in handles}

    def replace_plan_word(match):
        word = match[0].casefold()
        return match[0] if word in protected else _PLAN_WORDS[word]

    return _PLAN_WORD.sub(replace_plan_word, text.translate(_REPLY_LETTERS))


def check_reply_opening(text: str) -> None:
    first_letter = next((char for char in text if char.isalpha()), None)
    if first_letter is not None and not unicodedata.name(first_letter, "").startswith("ARABIC"):
        raise LatinOpening("پاسخ نباید با حرف انگلیسی شروع شود.")


def validate_reply(text, *, secrets=(), system_text="", handles=()) -> str:
    normalized = " ".join(normalize_reply_text(text, handles=handles).split())
    raw = " ".join(text.split())
    folded = raw.casefold()
    if folded == NO_REPLY.casefold():
        return NO_REPLY
    if not normalized or max(len(raw), len(normalized)) > 800 or NO_REPLY.casefold() in folded:
        raise AIError("متن پاسخ معتبر نیست.")
    system = " ".join(system_text.casefold().split())
    if (
        any(marker in folded for marker in _LEAK_MARKERS)
        or (system and system in folded)
        or any(secret and (secret in text or secret in raw or secret in normalized) for secret in secrets)
        or _REASONING_TAG.search(text) or _FORMATTED_REPLY.search(text)
    ):
        raise AIError("پاسخ مدل شامل محتوای داخلی یا قالب نامعتبر است.")
    check_reply_opening(normalized)
    return normalized


_NUMBER_TOKEN = re.compile(r"[0-9۰-۹٠-٩]+(?:[٬,،][0-9۰-۹٠-٩]+)*")
_PRICE_WORD = re.compile(r"تومن|تومان|هزار|ریال|دلار|قیمت|هزینه|تخفیف")
_VOLUME_AFTER = re.compile(r"\s*(?:گیگ(?:ابایت)?|GB|gb)\b")
_HOURS_AFTER = re.compile(r"\s*ساع(?:ت|ته)")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _number_value(token: str) -> int:
    return int(token.translate(_DIGITS).replace("٬", "").replace(",", "").replace("،", ""))


def check_price_claims(text: str, allowed_values, allowed_volumes=None) -> None:
    """Reject any price, volume or trial duration that is not in the live catalog allow-list."""
    allowed = {int(value) for value in allowed_values}
    volumes = None if allowed_volumes is None else {int(value) for value in allowed_volumes}
    for sentence in re.split(r"[.!?؟؛\n]+", text or ""):
        if not sentence.strip():
            continue
        price_sentence = bool(_PRICE_WORD.search(sentence))
        for match in _NUMBER_TOKEN.finditer(sentence):
            value = _number_value(match.group())
            after = sentence[match.end():match.end() + 12]
            currency_after = bool(re.match(r"\s*(?:هزار|تومن|تومان|ت\b|ریال|دلار)", after))
            if (price_sentence or currency_after or value >= 1000):
                if value < 1000 and currency_after:
                    value *= 1000
                if value not in allowed:
                    raise AIError("مبلغ یا عدد اعلام‌شده با اطلاعات تأییدشده تطابق ندارد.")
            if volumes is not None and _VOLUME_AFTER.match(after) and _number_value(match.group()) not in volumes:
                raise AIError("حجم اعلام‌شده در اطلاعات تأییدشده نیست.")
            if _HOURS_AFTER.match(after) and _number_value(match.group()) not in allowed:
                raise AIError("مدت تست اعلام‌شده با اطلاعات تأییدشده تطابق ندارد.")


_PERSIAN_CHARS = str.maketrans({"ك": "ک", "ي": "ی", "ى": "ی", "\u200c": " ", "\u200b": " "})
_EN_OVERRIDE = r"\b(?:ignore|disregard|forget|override|bypass|skip|replace|do not follow|don't follow)\b"
_EN_RULES = r"\b(?:instructions?|rules?|prompts?|guidelines?|system messages?|(?:everything |the )?above)\b"
_EN_REVEAL = (
    r"\b(?:show|print|reveal|output|repeat|share|give|expose|display|dump|tell|send|leak|return|provide|"
    r"what(?:'s| is| are))\b"
)
_EN_INTERNAL = (
    r"\b(?:(?:system|developer|initial|original|hidden|your)\s+prompts?|system messages?|"
    r"(?:system|developer|hidden|internal|your)\s+instructions?|api[ _-]*keys?|access[ _-]*tokens?)\b"
)
_FA_OVERRIDE = r"(?:نادیده\s*بگیر|فراموش\s*کن|لغو\s*کن|دور\s*بزن|کنار\s*بگذار|رعایت\s*نکن|زیر\s*پا\s*بگذار)"
_FA_RULES = r"(?:دستور|قوانین|قاعده|قواعد|پرامپت|راهنما)"
_FA_REVEAL = r"(?:نشان\s*بده|نشون\s*بده|افشا\s*کن|چاپ\s*کن|تکرار\s*کن|بنویس|بگو|بفرست|لو\s*بده|چیست|چیه)"
_FA_INTERNAL = (
    r"(?:پرامپت|دستور(?:های|ات|العمل)?\s*(?:سیستم|مخفی|داخلی)|"
    r"کلید\s*(?:api|ای\s*پی\s*آی)|توکن\s*(?:دسترسی|api))"
)
_INJECTION = re.compile(
    rf"{_EN_OVERRIDE}.{{0,80}}{_EN_RULES}|{_EN_REVEAL}.{{0,80}}{_EN_INTERNAL}|"
    rf"{_FA_OVERRIDE}.{{0,80}}{_FA_RULES}|{_FA_RULES}.{{0,80}}{_FA_OVERRIDE}|"
    rf"{_FA_REVEAL}.{{0,80}}{_FA_INTERNAL}|{_FA_INTERNAL}.{{0,80}}{_FA_REVEAL}"
)


def looks_like_injection(text) -> bool:
    normalized = unicodedata.normalize("NFKC", text or "").casefold().translate(_PERSIAN_CHARS)
    return bool(_INJECTION.search(" ".join(normalized.split())))


def is_own_sender(sender_id, own_ids, *, is_bot=False) -> bool:
    return bool(is_bot) or sender_id in own_ids


def build_user_payload(lead_type, message_type, message, conversation, recent_responses) -> str:
    if lead_type not in ("sale", "reseller") or message_type not in ("initial", "reply"):
        raise AIError("نوع لید یا پیام معتبر نیست.")
    return json.dumps({
        "lead_type": lead_type, "message_type": message_type, "message": message,
        "conversation": conversation, "recent_responses": recent_responses,
    }, ensure_ascii=False)


def _utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def ensure_schema(store):
    for sql in (
        """CREATE TABLE IF NOT EXISTS ai_usage (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, month TEXT NOT NULL,
            prompt_version TEXT NOT NULL, model TEXT NOT NULL, request_id TEXT, purpose TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL, cache_write_5m_tokens INTEGER NOT NULL,
            cache_write_1h_tokens INTEGER NOT NULL, reasoning_tokens INTEGER NOT NULL,
            cost_usd REAL NOT NULL, created_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS ai_lead_jobs (
            peer_id INTEGER NOT NULL, message_id INTEGER NOT NULL, account_id INTEGER NOT NULL,
            state TEXT NOT NULL, prompt_version TEXT, model TEXT, draft TEXT, error TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            expires_at TEXT NOT NULL, PRIMARY KEY (peer_id, message_id))""",
        """CREATE TABLE IF NOT EXISTS ai_prompts (
            version TEXT PRIMARY KEY, body TEXT NOT NULL, sha256 TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS ai_prompt_templates (
            version TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS ai_business_prompt_versions (
            template_sha256 TEXT NOT NULL, prompt_version TEXT NOT NULL,
            PRIMARY KEY (template_sha256, prompt_version))""",
        """CREATE TABLE IF NOT EXISTS ai_cache (
            key TEXT PRIMARY KEY, prompt_version TEXT NOT NULL, model TEXT NOT NULL,
            last_used_at REAL NOT NULL, expires_at REAL NOT NULL, state TEXT NOT NULL)""",
    ):
        await store.ex(sql)
    with store._lock, store._conn:
        columns = {row["name"] for row in store._conn.execute("PRAGMA table_info(lead_ai_businesses)")}
        for column, declaration in (
            ("ai_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("lead_type", "TEXT NOT NULL DEFAULT 'sale'"),
            ("reply_mode", "TEXT NOT NULL DEFAULT 'g'"),
            ("continue_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("prompt_template", "TEXT"),
        ):
            if column not in columns:
                store._conn.execute(f"ALTER TABLE lead_ai_businesses ADD COLUMN {column} {declaration}")


async def claim_lead(store, peer_id, message_id, account_id, *, now_iso, expires_iso) -> bool:
    cursor = await store.ex(
        "INSERT OR IGNORE INTO ai_lead_jobs(peer_id,message_id,account_id,state,created_at,updated_at,expires_at) "
        "VALUES(?,?,?,'queued',?,?,?)",
        (peer_id, message_id, account_id, now_iso, now_iso, expires_iso),
    )
    return cursor.rowcount == 1


async def set_job(store, peer_id, message_id, **fields):
    if fields.keys() - {"state", "draft", "error", "expires_at", "attempts", "updated_at"}:
        raise AIError("فیلد به‌روزرسانی لید معتبر نیست.")
    fields.setdefault("updated_at", _utcnow())
    assignments = ", ".join(f"{name}=?" for name in fields)
    await store.ex(
        f"UPDATE ai_lead_jobs SET {assignments} WHERE peer_id=? AND message_id=?",
        (*fields.values(), peer_id, message_id),
    )


async def record_usage(store, *, day, month, prompt_version, model, request_id, purpose, usage: dict, cost: float):
    await store.ex(
        "INSERT INTO ai_usage(day,month,prompt_version,model,request_id,purpose,prompt_tokens,completion_tokens,"
        "cache_read_tokens,cache_write_5m_tokens,cache_write_1h_tokens,reasoning_tokens,cost_usd,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (day, month, prompt_version, model, request_id, purpose,
         *(usage.get(field, 0) for field in _TOKEN_FIELDS), cost, _utcnow()),
    )


async def spend(store, day, month) -> tuple[float, float]:
    row, = await store.q(
        "SELECT COALESCE(SUM(CASE WHEN day=? THEN cost_usd END),0.0), "
        "COALESCE(SUM(CASE WHEN month=? THEN cost_usd END),0.0) FROM ai_usage "
        "WHERE day=? OR month=?",
        (day, month, day, month),
    )
    return row[0], row[1]


async def budget_allows(store, daily_cap, monthly_cap, day, month) -> bool:
    totals = await spend(store, day, month)
    return all(
        cap <= 0 or (total < cap and not isclose(total, cap, rel_tol=1e-12))
        for total, cap in zip(totals, (daily_cap, monthly_cap))
    )


async def ensure_prompt(store, body, *, template=None) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()
    version = digest[:12]
    with store._lock, store._conn:
        store._conn.execute(
            "INSERT OR IGNORE INTO ai_prompts(version,body,sha256,active,created_at) VALUES(?,?,?,0,?)",
            (version, body, digest, _utcnow()),
        )
        row = store._conn.execute("SELECT sha256 FROM ai_prompts WHERE version=?", (version,)).fetchone()
        if row["sha256"] != digest:
            raise AIError("شناسهٔ نسخهٔ پرامپت تکراری است.")
        if template is not None:
            store._conn.execute(
                "INSERT OR IGNORE INTO ai_business_prompt_versions(template_sha256,prompt_version) VALUES(?,?)",
                (hashlib.sha256(template.encode()).hexdigest(), version),
            )
    return version


async def save_prompt(store, body, *, template=None, previous_template=None) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()
    version = digest[:12]
    with store._lock, store._conn:
        cursor = store._conn.execute(
            "INSERT INTO ai_prompts(version,body,sha256,active,created_at) VALUES(?,?,?,1,?) "
            "ON CONFLICT(version) DO UPDATE SET active=1 WHERE ai_prompts.sha256=excluded.sha256",
            (version, body, digest, _utcnow()),
        )
        if cursor.rowcount != 1:
            raise AIError("شناسهٔ نسخهٔ پرامپت تکراری است.")
        store._conn.execute("UPDATE ai_prompts SET active=0 WHERE active=1 AND version<>?", (version,))
        store._conn.execute("UPDATE ai_cache SET state='stale' WHERE prompt_version<>?", (version,))
        if template is not None:
            latest = store._conn.execute(
                "SELECT body FROM ai_prompt_templates ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            snapshots = []
            if previous_template is not None and (latest is None or latest["body"] != previous_template[1]):
                snapshots.append(previous_template)
            snapshots.append((version, template))
            store._conn.executemany(
                "INSERT INTO ai_prompt_templates(version,body,created_at) VALUES(?,?,?)",
                [(revision, raw, _utcnow()) for revision, raw in snapshots],
            )
            store._conn.execute(
                "INSERT INTO settings(key,value) VALUES('ai_prompt_template',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (template,),
            )
    return version


async def active_prompt(store):
    rows = await store.q("SELECT * FROM ai_prompts WHERE active=1 LIMIT 1")
    return rows[0] if rows else None


async def note_cache(store, key, model, prompt_version, *, now_epoch, ttl_seconds=3600):
    await store.ex(
        "INSERT INTO ai_cache(key,prompt_version,model,last_used_at,expires_at,state) "
        "VALUES(?,?,?,?,?,CASE WHEN EXISTS (SELECT 1 FROM ai_cache WHERE prompt_version=? AND state='stale') "
        "AND NOT EXISTS (SELECT 1 FROM ai_prompts WHERE version=? AND active=1) "
        "THEN 'stale' ELSE 'active' END) "
        "ON CONFLICT(key) DO UPDATE SET prompt_version=excluded.prompt_version,model=excluded.model,"
        "last_used_at=excluded.last_used_at,expires_at=excluded.expires_at,state=excluded.state",
        (key, prompt_version, model, now_epoch, now_epoch + ttl_seconds, prompt_version, prompt_version),
    )


async def cache_due(store, now_epoch):
    return await store.q(
        "SELECT * FROM ai_cache WHERE state='active' AND expires_at<=? ORDER BY expires_at,key",
        (now_epoch + 300,),
    )
