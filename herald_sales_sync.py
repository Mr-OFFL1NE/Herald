"""Read Raven's public offer and match confirmed purchases to Herald reviews."""

from __future__ import annotations

import argparse
import ast
import json
import os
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
            WHERE state='sent' AND sales_topic IN ('interest','price','objection','buy','free','trial')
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--herald-db", type=Path, required=True)
    parser.add_argument("--paid-bot", required=True)
    parser.add_argument("--free-bot", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--catalog-only", action="store_true")
    args = parser.parse_args()
    for handle in (args.paid_bot, args.free_bot, args.channel):
        if not HANDLE.fullmatch(handle):
            parser.error("Expected a verified Telegram username")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data = active_catalog()
    trial = trial_from_bot() if data.pop("trial_enabled") else None
    save_catalog(args.catalog, dict(data, checked_at=now, trial=trial, paid_bot=args.paid_bot,
                                   free_bot=args.free_bot, channel=args.channel))
    if args.catalog_only:
        print(f"Raven catalog synced: {len(data['plans'])} plans")
        return
    with closing(sqlite3.connect(f"{args.herald_db.resolve().as_uri()}?mode=rw", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        enrolled, paid = sync_outcomes(db, now)
    print(f"Raven catalog synced: {len(data['plans'])} plans; eligible first replies: {enrolled}; verified purchases: {paid}")


if __name__ == "__main__":
    main()
