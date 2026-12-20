"""Read Raven's public offer and match confirmed purchases to Herald reviews."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from herald_sales import HANDLE, WINDOW_DAYS


def postgres(query: str) -> list | dict:
    result = subprocess.run(
        ["docker", "exec", "-i", "rebecca_postgres", "sh", "-c",
         'PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=15000" '
         'exec psql -X -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
        input=query, capture_output=True, check=True, text=True, timeout=30,
    )
    return json.loads(result.stdout)


def active_catalog() -> dict:
    return postgres("""
        SELECT json_build_object(
            'buy_enabled', COALESCE((SELECT is_enabled FROM feature_settings
                WHERE tenant_id IS NULL AND key='buy_service'), true),
            'trial_enabled', COALESCE((SELECT is_enabled FROM feature_settings
                WHERE tenant_id IS NULL AND key='free_test'), true),
            'reseller_example', (SELECT json_build_object('gb', 30, 'days', 30,
                'cost', (round((30*day.num_value + tier.num_value)/1000)*1000)::int,
                'retail', p.price::int)
                FROM public.pricing_rules AS day, public.pricing_rules AS tier, public.pricing_rules AS volume, plans p
                WHERE day.key='price_per_day' AND day.num_value>0 AND tier.key='gb_tier2_price' AND tier.num_value>0
                AND volume.key='gb_tier2_limit' AND volume.num_value=30
                AND p.tenant_id IS NULL AND p.is_active AND NOT p.is_points_plan
                AND p.data_limit_gb=30 AND p.duration_days=30
                AND p.price>(round((30*day.num_value + tier.num_value)/1000)*1000)
                ORDER BY p.price,p.id LIMIT 1),
            'plans', COALESCE((SELECT json_agg(json_build_object(
                'gb', data_limit_gb::int, 'days', duration_days, 'toman', price::int)
                ORDER BY sort_order, price, id) FROM plans
                WHERE tenant_id IS NULL AND is_active AND NOT is_points_plan
                    AND data_limit_gb >= 0 AND duration_days > 0 AND price > 0), '[]'::json))
    """)


def trial_from_bot() -> dict[str, int]:
    source = subprocess.check_output(
        ["docker", "exec", "rebecca_bot", "cat", "/app/bot/services/free_test.py"], text=True, timeout=10,
    )
    constants = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"EXPIRE_HOURS", "DATA_LIMIT_MB"}:
                    constants[target.id] = node.value.value
    mb, hours = constants["DATA_LIMIT_MB"], constants["EXPIRE_HOURS"]
    if not (isinstance(mb, int) and mb > 0 and mb % 1024 == 0 and isinstance(hours, int) and hours > 0):
        raise ValueError("Unsupported free-test parameters")
    return {"gb": mb // 1024, "hours": hours}


def custom_from_bot() -> dict | None:
    # Run the same quote as the signed Raven Mini App, inside its installed code.
    # Only public totals and the selectable integer range leave the container.
    script = """
import asyncio
import json
from bot.keyboards import main_menu_kb
from bot.services import pricing
from config.settings import settings
from database.engine import AsyncSessionLocal
from database.tenant_ctx import tenant_context

async def main():
    if not settings.WEBHOOK_BASE:
        return None
    async with tenant_context(None):
        button = next((b.text.split(' ', 1)[-1] for row in main_menu_kb().inline_keyboard for b in row if b.web_app), None)
        if not button:
            return None
        async with AsyncSessionLocal() as session:
            rules = await pricing.load_rules(session)
            low, high, max_gb = (int(rules[k]) for k in ('min_days','max_days','max_volume_gb'))
            if not (1 <= low <= high <= 365 and 1 <= max_gb <= 500):
                raise ValueError('Unsupported Raven slider range')
            amounts = []
            for days in range(low, high+1):
                row = [await pricing.quote(session, gb, days) for gb in range(1, max_gb+1)]
                amounts.append([q['price'] if q['ok'] else None for q in row])
            return dict(button=button, min_days=low, max_days=high, max_gb=max_gb, prices=amounts)

print(json.dumps(asyncio.run(main()), ensure_ascii=False))
"""
    result = subprocess.run(["docker", "exec", "-i", "rebecca_bot", "python", "-"], input=script,
                            capture_output=True, check=True, text=True, timeout=30)
    return json.loads(result.stdout)


def save_catalog(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def enrolled_buyers(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("""
        SELECT id, sender_id, reviewed_at FROM (
            SELECT id, sender_id, reviewed_at,
                ROW_NUMBER() OVER (PARTITION BY sender_id ORDER BY reviewed_at, id) AS sequence
            FROM ai_reply_reviews
            WHERE state='sent' AND sales_topic IN ('interest','price','objection','buy','value','trial','budget','lowest','compare','ping')
                AND reviewed_at IS NOT NULL AND sender_id > 0
        ) WHERE sequence=1
    """).fetchall()


def first_confirmed_purchases(buyers: list[int]) -> list[dict]:
    if not buyers:
        return []
    ids = ",".join(str(int(buyer)) for buyer in buyers)
    return postgres(f"""
        WITH first_paid AS (
            SELECT DISTINCT ON (u.telegram_id) u.telegram_id AS buyer, p.id, p.confirmed_at
            FROM payments p JOIN users u ON u.id=p.user_id AND u.tenant_id IS NULL
            WHERE p.tenant_id IS NULL AND u.telegram_id IN ({ids}) AND p.plan_id IS NOT NULL
                AND p.amount>0 AND NOT COALESCE(p.is_renewal, false)
                AND p.status IN ('confirmed','auto_confirmed') AND p.confirmed_at IS NOT NULL
                AND EXISTS (SELECT 1 FROM user_services s WHERE s.tenant_id IS NULL
                    AND s.user_id=p.user_id AND s.plan_id=p.plan_id AND NOT COALESCE(s.is_points_service,false)
                    AND s.created_at BETWEEN p.created_at AND p.confirmed_at + interval '10 minutes')
            ORDER BY u.telegram_id,p.confirmed_at,p.id
        )
        SELECT COALESCE(json_agg(json_build_object('buyer',buyer,'payment_id',id,'paid_at',confirmed_at)), '[]'::json)
        FROM first_paid
    """)


def sync_outcomes(db: sqlite3.Connection, observed_at: str) -> tuple[int, int]:
    reviews = {row["sender_id"]: row for row in enrolled_buyers(db)}
    buyers = sorted(reviews)
    known_buyers = []
    matched = []
    for offset in range(0, len(buyers), 300):
        for payment in first_confirmed_purchases(buyers[offset:offset + 300]):
            review = reviews[payment["buyer"]]
            sent = datetime.fromisoformat(review["reviewed_at"])
            paid = datetime.fromisoformat(payment["paid_at"]).replace(tzinfo=timezone.utc)
            if sent <= paid <= sent + timedelta(days=WINDOW_DAYS):
                matched.append((review["id"], payment["payment_id"], paid.isoformat()))
            elif paid < sent:
                known_buyers.append((review["id"],))
    with db:
        db.execute("DELETE FROM ai_vpn_purchases")
        db.executemany("INSERT INTO ai_vpn_purchases (review_id,payment_id,paid_at) VALUES (?,?,?)", matched)
        db.execute("DELETE FROM ai_vpn_prior_customers")
        db.executemany("INSERT INTO ai_vpn_prior_customers (review_id) VALUES (?)", known_buyers)
        db.execute(
            "INSERT INTO settings (key,value) VALUES ('vpn_sales_observed_through',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (observed_at,),
        )
    return len(reviews), len(matched)


def sent_reviews(db: sqlite3.Connection, topics: tuple[str, ...]) -> dict[int, list[sqlite3.Row]]:
    keys = ",".join("?" for _ in topics)
    reviews: dict[int, list[sqlite3.Row]] = {}
    for row in db.execute(f"""SELECT id,sender_id,reviewed_at FROM ai_reply_reviews
        WHERE state='sent' AND sender_id>0 AND reviewed_at IS NOT NULL AND sales_topic IN ({keys})
        ORDER BY reviewed_at,id""", topics):
        reviews.setdefault(row["sender_id"], []).append(row)
    return reviews


def store_first_events(db: sqlite3.Connection, outcome: str, reviews: dict[int, list[sqlite3.Row]],
                       events: list[dict]) -> int:
    matched = []
    for event in events:
        first = datetime.fromisoformat(event["occurred_at"])
        if first.tzinfo is None:
            first = first.replace(tzinfo=timezone.utc)
        start = datetime.fromisoformat(event["started_at"]) if event.get("started_at") else first
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        for review in reviews.get(event["buyer"], ()):
            sent = datetime.fromisoformat(review["reviewed_at"])
            if sent <= start <= first <= sent + timedelta(days=WINDOW_DAYS):
                matched.append((review["id"], outcome, first.isoformat()))
                break
    with db:
        db.execute("DELETE FROM ai_vpn_funnel_events WHERE outcome=?", (outcome,))
        db.executemany("INSERT INTO ai_vpn_funnel_events(review_id,outcome,occurred_at) VALUES (?,?,?)", matched)
    return len(matched)


def first_jarvis_deliveries(path: Path, buyers: list[int]) -> list[dict]:
    if not buyers:
        return []
    events = []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as jarvis:
        jarvis.row_factory = sqlite3.Row
        for offset in range(0, len(buyers), 300):
            batch = buyers[offset:offset + 300]
            keys = ",".join("?" for _ in batch)
            events.extend(dict(row) for row in jarvis.execute(f"""
                SELECT d.telegram_id AS buyer, d.first_served_at AS occurred_at, u.created_at AS started_at
                FROM herald_config_deliveries d JOIN users u ON u.telegram_id=d.telegram_id
                WHERE u.created_at IS NOT NULL AND d.telegram_id IN ({keys})
            """, batch))
    return events


def first_reseller_sales(buyers: list[int]) -> list[dict]:
    if not buyers:
        return []
    ids = ",".join(str(int(buyer)) for buyer in buyers)
    tenants = postgres(f"""
        SELECT COALESCE(json_agg(json_build_object('buyer',owner_user_id,'schema',schema_name,'created_at',created_at)), '[]'::json)
        FROM public.tenants WHERE owner_user_id IN ({ids})
            AND to_regclass(format('%I.payments',schema_name)) IS NOT NULL
            AND to_regclass(format('%I.user_services',schema_name)) IS NOT NULL
    """)
    events: dict[int, dict] = {}
    for tenant in tenants:
        schema = tenant["schema"]
        if not re.fullmatch(r"tenant_[0-9]+", schema):
            continue
        result = postgres(f"""
            SELECT COALESCE(json_agg(paid.confirmed_at), '[]'::json)
            FROM (SELECT p.confirmed_at FROM {schema}.payments p
                WHERE p.amount>0 AND p.plan_id IS NOT NULL AND p.confirmed_at IS NOT NULL
                    AND NOT COALESCE(p.is_renewal,false)
                    AND COALESCE(to_jsonb(p)->>'status','confirmed') IN ('confirmed','auto_confirmed')
                    AND EXISTS (SELECT 1 FROM {schema}.user_services s WHERE s.user_id=p.user_id AND s.plan_id=p.plan_id
                        AND NOT COALESCE(s.is_points_service,false)
                        AND s.created_at BETWEEN p.created_at AND p.confirmed_at + interval '10 minutes')
                ORDER BY p.confirmed_at,p.id LIMIT 1) paid
        """)
        buyer = tenant["buyer"]
        if result and (buyer not in events or result[0] < events[buyer]["occurred_at"]):
            events[buyer] = {"buyer": buyer, "started_at": tenant["created_at"], "occurred_at": result[0]}
    return list(events.values())


def sync_funnel(db: sqlite3.Connection, jarvis_db: Path | None) -> tuple[int | None, int]:
    from herald_sales import RESELLER_TOPICS, SUPPLIER_TOPICS

    deliveries = None
    if jarvis_db is not None:
        leads = sent_reviews(db, ("free", "proxy"))
        deliveries = store_first_events(db, "jarvis_config", leads, first_jarvis_deliveries(jarvis_db, list(leads)))
    leads = sent_reviews(db, tuple(sorted(RESELLER_TOPICS | SUPPLIER_TOPICS)))
    sales = store_first_events(db, "reseller_sale", leads, first_reseller_sales(list(leads)))
    return deliveries, sales


def as_utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def referral_times(db: sqlite3.Connection, handles: dict[str, str], observed: datetime) -> dict:
    patterns = {}
    for bot, label in (("raven", "ریون"), ("jarvis", "جارویس")):
        handle = re.escape(handles[bot])
        patterns[bot] = re.compile(rf"(?<!\w){handle}(?!\w)|(?:توی|داخل|از|به|ربات|بات)\s+«?{label}(?!\w)", re.I)
    leads: dict[str, dict[int, set[datetime]]] = {name: {} for name in handles}
    # Group approvals appear in both ledgers. Repeated replies and sends from
    # different accounts are reduced to one recipient for each destination.
    for recipient, body, sent_at in db.execute("""
        SELECT sender_id,COALESCE(sent_body,draft),reviewed_at FROM ai_reply_reviews
        WHERE state='sent' AND sender_id>0 AND reviewed_at IS NOT NULL
        UNION ALL
        SELECT l.sender_id,r.body,r.created_at FROM lead_replies r JOIN vpn_leads l
          ON l.group_id=r.group_id AND l.msg_id=r.msg_id
        WHERE r.ok=1 AND l.sender_id>0
    """):
        if not body or not sent_at:
            continue
        try:
            sent = as_utc(sent_at)
        except (ValueError, TypeError):
            continue
        if sent > observed:
            continue
        for bot, token in patterns.items():
            if token.search(body):
                leads[bot].setdefault(recipient, set()).add(sent)
    return leads


def raven_registrations(buyers: list[int]) -> list[tuple[int, str]]:
    entries = []
    for offset in range(0, len(buyers), 300):
        ids = ",".join(str(int(buyer)) for buyer in buyers[offset:offset + 300])
        entries.extend(postgres(f"""
            SELECT COALESCE(json_agg(json_build_array(telegram_id, joined_at)), '[]'::json)
            FROM (SELECT telegram_id,MIN(joined_at) AS joined_at FROM public.users
                WHERE tenant_id IS NULL AND joined_at IS NOT NULL AND telegram_id IN ({ids}) GROUP BY telegram_id) reg
        """))
    return entries


def jarvis_registrations(path: Path, buyers: list[int]) -> list[tuple[int, str]]:
    entries = []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as jarvis:
        for offset in range(0, len(buyers), 300):
            batch = buyers[offset:offset + 300]
            keys = ",".join("?" for _ in batch)
            entries.extend(jarvis.execute(f"""
                SELECT telegram_id,created_at FROM users WHERE created_at IS NOT NULL AND telegram_id IN ({keys})
            """, batch))
    return entries


def save_acquisitions(db: sqlite3.Connection, destination: str, referrals: dict[int, set[datetime]],
                      registrations: list[tuple[int, str]], observed: datetime) -> int:
    first_joins: dict[int, datetime] = {}
    for buyer, timestamp in registrations:
        try:
            joined = as_utc(timestamp)
        except (ValueError, TypeError):
            continue
        if joined <= observed and (buyer not in first_joins or joined < first_joins[buyer]):
            first_joins[buyer] = joined
    result = []
    for buyer, sends in referrals.items():
        joined = first_joins.get(buyer)
        referral = max((sent for sent in sends if joined and sent <= joined <= sent + timedelta(days=WINDOW_DAYS)), default=None)
        result.append((destination, buyer, min(sends).isoformat(), referral.isoformat() if referral else None,
                       joined.isoformat() if referral else None))
    with db:
        db.execute("DELETE FROM ai_vpn_acquisitions WHERE destination=?", (destination,))
        db.executemany("INSERT INTO ai_vpn_acquisitions VALUES (?,?,?,?,?)", result)
        db.execute("INSERT INTO settings (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (f"vpn_acquisition_sync:{destination}", observed.isoformat()))
    return sum(row[-1] is not None for row in result)


def sync_acquisition(db: sqlite3.Connection, paid_bot: str, free_bot: str, jarvis_db: Path | None,
                     observed_at: str) -> dict[str, int]:
    observed = as_utc(observed_at)
    referrals = referral_times(db, {"raven": paid_bot, "jarvis": free_bot}, observed)
    sources = {"raven": raven_registrations}
    if jarvis_db is not None:
        sources["jarvis"] = lambda buyers: jarvis_registrations(jarvis_db, buyers)
    counts = {}
    for bot, registrations in sources.items():
        try:
            leads = referrals[bot]
            counts[bot] = save_acquisitions(db, bot, leads, registrations(list(leads)), observed)
        except (sqlite3.Error, subprocess.SubprocessError, OSError, ValueError) as exc:
            print(f"Acquisition sync unavailable for {bot}: {type(exc).__name__}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--herald-db", type=Path, required=True)
    parser.add_argument("--paid-bot", required=True)
    parser.add_argument("--free-bot", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--jarvis-db", type=Path, default=Path("/root/vr_bot/vr_bot.db"))
    parser.add_argument("--catalog-only", action="store_true")
    args = parser.parse_args()
    for handle in (args.paid_bot, args.free_bot, args.channel):
        if not HANDLE.fullmatch(handle):
            parser.error("Expected a verified Telegram username")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data = active_catalog()
    trial = trial_from_bot() if data.pop("trial_enabled") else None
    try:
        custom = custom_from_bot()
    except (subprocess.SubprocessError, ValueError, OSError) as exc:
        print(f"Raven custom quotes unavailable: {type(exc).__name__}")
        custom = None
    save_catalog(args.catalog, dict(data, checked_at=now, trial=trial, custom=custom, paid_bot=args.paid_bot,
                                   free_bot=args.free_bot, channel=args.channel))
    if args.catalog_only:
        print(f"Raven catalog synced: {len(data['plans'])} plans")
        return
    with closing(sqlite3.connect(f"{args.herald_db.resolve().as_uri()}?mode=rw", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        enrolled, paid = sync_outcomes(db, now)
        jarvis_db = args.jarvis_db if args.jarvis_db.is_file() else None
        deliveries, reseller_sales = sync_funnel(db, jarvis_db)
        acquisitions = sync_acquisition(db, args.paid_bot, args.free_bot, jarvis_db, now)
    print(f"Raven catalog synced: {len(data['plans'])} plans; eligible first replies: {enrolled}; verified purchases: {paid}; "
          f"Jarvis first downloads: {deliveries}; first reseller sales: {reseller_sales}")
    print(f"New registrations matched to Herald replies: {acquisitions}")


if __name__ == "__main__":
    main()
