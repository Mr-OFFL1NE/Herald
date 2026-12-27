#!/usr/bin/env bash
# =========================================================================
#  Herald — نصب امن نسخهٔ جدید و برگشت به نسخهٔ قبل
#
#  نصب (داخل پوشهٔ نسخهٔ جدید؛ مسیر، پوشهٔ ربات روی سرور است):
#     bash herald_update.sh /root/herald
#  برگشت به نسخهٔ قبل (داخل پوشهٔ ربات):
#     bash herald_update.sh --rollback
#
#  نصب: بکاپ کد، ‎.env و دیتابیس ← تست نسخهٔ جدید روی کپی دیتابیس ← نصب و
#  ری‌استارت ← اگر ربات بالا نیامد، برگشت خودکار.
#  برگشت فقط کد را عوض می‌کند. دیتابیس، ‎.env و نشست اکانت‌ها دست نمی‌خورند.
#
#  اگر اسم سرویس herald باشد، محدودیت‌های systemd (‏deploy/herald.service.d)
#  هم نصب می‌شوند. ‎--rollback به آن‌ها دست نمی‌زند.
#
#  متغیرهای اختیاری: SERVICE (اسم سرویس)، PYTHON (پایتون ربات)، VERIFY_SECONDS
# =========================================================================
set -Eeuo pipefail
umask 077  # backups hold .env and the database

CODE=(herald.py herald_ai.py herald_ai_service.py herald_ai_panel.py herald_ai_prompt.txt herald_app.py herald_board.py herald_buyers.py herald_sales.py herald_sales_playbook.json herald_sales_sync.py requirements.txt)
TOOL=herald_update.sh
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERIFY_SECONDS="${VERIFY_SECONDS:-30}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"  # the tests use another folder

ok()   { printf '  ✓ %s\n' "$*"; }
info() { printf '  • %s\n' "$*"; }
warn() { printf '  ! %s\n' "$*"; }
die()  { printf '\n  ✗ %s\n\n' "$*" >&2; exit 1; }

[[ "$VERIFY_SECONDS" =~ ^[0-9]+$ ]] || die "VERIFY_SECONDS باید عدد صحیح باشد (ثانیه). مثال: VERIFY_SECONDS=30"
VERIFY_SECONDS=$((10#$VERIFY_SECONDS))  # 08 is eight, not a broken octal number

MODE=install
if [[ "${1:-}" == --rollback ]]; then MODE=rollback; shift; fi
DIR="${1:-$PWD}"
[[ -f "$DIR/herald.py" ]] || die "herald.py در $DIR پیدا نشد. مسیر پوشهٔ ربات را بده."
DIR="$(cd "$DIR" && pwd)"

SUDO=""
if [[ $EUID -ne 0 ]] && command -v sudo >/dev/null; then SUDO=sudo; fi

# ---- the systemd service and the python it runs with --------------------
HAVE_SYSTEMD=0
if command -v systemctl >/dev/null; then
    if [[ -z "${SERVICE:-}" ]]; then
        mapfile -t found < <(grep -lF "$DIR/herald.py" /etc/systemd/system/*.service /lib/systemd/system/*.service 2>/dev/null || true)
        [[ ${#found[@]} -le 1 ]] || die "چند سرویس پیدا شد. اسمش را بده:  SERVICE=اسم bash $TOOL ..."
        SERVICE=herald
        [[ ${#found[@]} -eq 0 ]] || SERVICE="$(basename "${found[0]}" .service)"
        if $SUDO systemctl cat "$SERVICE" >/dev/null 2>&1; then HAVE_SYSTEMD=1; fi
    else
        $SUDO systemctl cat "$SERVICE" >/dev/null 2>&1 || die "سرویس $SERVICE پیدا نشد"
        HAVE_SYSTEMD=1
    fi
fi

put_files() {  # $1 = source folder, $2.. = names; each file is replaced atomically
    local from="$1" name; shift
    for name in "$@"; do
        [[ -f "$from/$name" ]] || continue
        if [[ -f "$DIR/$name" ]]; then cp -p "$DIR/$name" "$DIR/$name.tmp" || return 1; fi  # keeps owner and mode
        cat "$from/$name" > "$DIR/$name.tmp" || return 1
        mv -f "$DIR/$name.tmp" "$DIR/$name" || return 1
    done
}

# ---- systemd limits: deploy/herald.service.d/*.conf ---------------------
DROPINS="$SYSTEMD_DIR/herald.service.d"

put_dropins() {  # the files they replace are kept in $BK/systemd
    local file name
    [[ $HAVE_SYSTEMD -eq 1 && "${SERVICE%.service}" == herald ]] || return 0
    for file in "$SRC"/deploy/herald.service.d/*.conf; do
        [[ -f "$file" ]] || continue
        name="$(basename "$file")"
        ! cmp -s "$file" "$DROPINS/$name" || continue
        mkdir -p "$BK/systemd" || return 1
        if [[ -f "$DROPINS/$name" ]]; then cp -p "$DROPINS/$name" "$BK/systemd/$name" || return 1; fi
        $SUDO install -d -m 755 "$DROPINS" || return 1
        $SUDO install -m 644 "$file" "$DROPINS/$name" || return 1
        CHANGED_DROPINS+=("$name")
    done
    [[ ${#CHANGED_DROPINS[@]} -eq 0 ]] || $SUDO systemctl daemon-reload
}

restore_dropins() {
    local name
    [[ ${#CHANGED_DROPINS[@]} -gt 0 ]] || return 0
    for name in "${CHANGED_DROPINS[@]}"; do
        if [[ -f "$BK/systemd/$name" ]]; then
            $SUDO install -m 644 "$BK/systemd/$name" "$DROPINS/$name" || return 1
        else
            $SUDO rm -f "$DROPINS/$name" || return 1
        fi
    done
    $SUDO systemctl daemon-reload
}
CHANGED_DROPINS=()

START_TS=""
restart_and_verify() {
    local before after state i
    START_TS="$(date '+%Y-%m-%d %H:%M:%S')"
    # A manual restart may zero the counter. Zero it first, so that old crashes
    # do not make a healthy version look broken.
    $SUDO systemctl reset-failed "$SERVICE" 2>/dev/null || true
    before="$($SUDO systemctl show -p NRestarts --value "$SERVICE" || true)"
    $SUDO systemctl restart "$SERVICE" || return 1
    info "ربات ری‌استارت شد؛ $VERIFY_SECONDS ثانیه زیر نظرش دارم..."
    for ((i = 0; i < VERIFY_SECONDS; i++)); do
        sleep 1
        state="$($SUDO systemctl is-active "$SERVICE" || true)"
        [[ "$state" != failed && "$state" != inactive ]] || return 1
    done
    state="$($SUDO systemctl is-active "$SERVICE" || true)"
    after="$($SUDO systemctl show -p NRestarts --value "$SERVICE" || true)"
    [[ "$state" == active && "$after" == "$before" ]]  # a changed counter means it crashed
}

show_log() { $SUDO journalctl -u "$SERVICE" --since "$START_TS" --no-pager -n 40 2>/dev/null | sed 's/^/      /' || true; }

same_code() {  # is the code in folder $1 what is installed now?
    local name
    for name in "${CODE[@]}"; do
        [[ ! -f "$1/$name" ]] || cmp -s "$1/$name" "$DIR/$name" || return 1
    done
}

# ---- rollback -----------------------------------------------------------
if [[ "$MODE" == rollback ]]; then
    target=""
    for folder in "$DIR"/backups/version-*/; do  # sorted by date; the last one that differs wins
        if [[ -f "$folder/herald.py" ]] && ! same_code "$folder"; then target="${folder%/}"; fi
    done
    [[ -n "$target" ]] || die "نسخهٔ قبلی در $DIR/backups پیدا نشد. چیزی عوض نشد."
    put_files "$target" "${CODE[@]}" "$TOOL" || die "کپی فایل‌ها کامل نشد؛ دستور را دوباره اجرا کن."
    ok "کد به نسخهٔ $(basename "$target") برگشت"
    if [[ $HAVE_SYSTEMD -eq 0 ]]; then
        warn "سرویس پیدا نشد؛ ربات را خودت ری‌استارت کن."
    elif restart_and_verify; then
        ok "ربات با نسخهٔ قبلی روشن است"
    else
        show_log
        die "ربات بالا نیامد. لاگ بالا را ببین."
    fi
    info "دیتابیس دست نخورد. نسخهٔ آن زمانش اینجاست: $target/herald.db"
    exit 0
fi

# ---- install ------------------------------------------------------------
[[ "$SRC" != "$DIR" ]] || die "این پوشهٔ خود ربات است. اسکریپت را از پوشهٔ نسخهٔ جدید اجرا کن:  bash $TOOL $DIR"
for name in "${CODE[@]}"; do [[ -f "$SRC/$name" ]] || die "فایل $name کنار اسکریپت نیست."; done
if same_code "$SRC"; then ok "همین نسخه از قبل نصب است."; exit 0; fi

if [[ -z "${PYTHON:-}" && $HAVE_SYSTEMD -eq 1 ]]; then
    PYTHON="$($SUDO systemctl show -p ExecStart --value "$SERVICE" | grep -o 'path=[^ ;]*' | head -1 | cut -d= -f2 || true)"
    [[ "$(basename "${PYTHON:-x}")" == python* ]] || PYTHON=""
fi
for candidate in "$DIR/.venv/bin/python" "$DIR/venv/bin/python" "$(command -v python3 || true)"; do
    if [[ -z "${PYTHON:-}" && -x "$candidate" ]]; then PYTHON="$candidate"; fi
done
[[ -x "${PYTHON:-}" ]] || die "پایتون پیدا نشد. با PYTHON=/path/to/python اجرا کن."

# 1. backup (herald.py itself decides where the database is)
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
BK="$DIR/backups/version-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$DIR/backups"
mkdir "$BK"
for name in "${CODE[@]}" "$TOOL" .env; do
    [[ ! -f "$DIR/$name" ]] || cp -p "$DIR/$name" "$BK/$name"
done
for name in "${CODE[@]}" "$TOOL"; do cp "$SRC/$name" "$STAGE/$name"; done
[[ ! -f "$DIR/.env" ]] || cp "$DIR/.env" "$STAGE/.env"
if ! (cd "$DIR" && "$PYTHON" -B - "$STAGE" "$DIR" "$BK/herald.db") <<'PY'
import os, sqlite3, sys
stage, live, backup = sys.argv[1:]
sys.path.insert(0, stage)
import herald
herald.load_env()
source = os.path.join(live, os.getenv("DB_PATH") or "herald.db")
if not os.path.isfile(source):
    sys.exit(f"  دیتابیس پیدا نشد: {source}")
src, dst = sqlite3.connect(source), sqlite3.connect(backup)
src.backup(dst)  # consistent even while the bot is writing
if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
    sys.exit("  دیتابیس سالم نیست")
dst.close(); src.close()
os.environ["DB_PATH"] = source  # the default pool file is next to the database
cfg = herald.Config()
if cfg.proxy_enabled and not os.path.isfile(cfg.proxy_pool_file):
    print(f"  ! هشدار: پروکسی روشن است ولی {os.path.abspath(cfg.proxy_pool_file)} وجود ندارد.\n"
          "    تا وقتی این فایل ساخته نشود، هیچ اکانتی تبلیغ نمی‌فرستد (docs/proxies.md).\n"
          "    برای کار بدون پروکسی، PROXY_ENABLED=0 را در ‎.env بگذار.", file=sys.stderr)
PY
then
    rm -rf "$BK"
    die "بکاپ انجام نشد و چیزی عوض نشد. اگر کتابخانه‌ای کم است:  $PYTHON -m pip install -r $SRC/requirements.txt"
fi
ok "بکاپ: $BK"

# 2. the new version must upgrade a copy of the database and draw the panel
cp "$BK/herald.db" "$STAGE/test.db"
if ! (cd "$STAGE" && DB_PATH="$STAGE/test.db" "$PYTHON" -B - "$STAGE") <<'PY'
import asyncio, sys
sys.path.insert(0, sys.argv[1])
import herald
herald.load_env()
if not herald.TELEGRAM_READY:
    sys.exit("  کتابخانهٔ telethon نصب نیست")

async def main():
    cfg = herald.Config()
    store = herald.Store(cfg.db_path, cfg.tz_offset)
    try:
        settings = herald.Settings(store, cfg)
        await settings.load()
        manager = herald.Accounts(store, cfg, settings)  # nothing connects to Telegram here
        panel = herald.Control(herald.Bot(None), store, cfg, manager).panel
        for view in (await panel.v_home(), await panel.v_groups(0), await panel.v_texts(0), await panel.v_queue(),
                     await panel.v_settings(), await panel.v_accounts(), await panel.v_prune()):
            assert view.text
    finally:
        store.close()

asyncio.run(main())
PY
then
    rm -rf "$BK"
    die "تست نسخهٔ جدید رد شد و چیزی عوض نشد. اگر کتابخانه‌ای کم است:  $PYTHON -m pip install -r $SRC/requirements.txt"
fi
ok "نسخهٔ جدید روی کپی دیتابیس درست کار کرد"

# 3. install, watch, and go back by itself if the bot does not stay up
if ! put_files "$STAGE" "${CODE[@]}" "$TOOL"; then
    put_files "$BK" "${CODE[@]}" "$TOOL" || true
    die "کپی فایل‌ها کامل نشد؛ نسخهٔ قبلی برگردانده شد."
fi
ok "فایل‌ها نصب شد"
if ! put_dropins; then
    warn "محدودیت‌های systemd کامل نصب نشد؛ نصب ربات ادامه دارد. فایل‌ها: $SRC/deploy/herald.service.d"
elif [[ ${#CHANGED_DROPINS[@]} -gt 0 ]]; then
    ok "محدودیت‌های systemd نصب شد: $DROPINS"
fi
if [[ $HAVE_SYSTEMD -eq 0 ]]; then
    warn "سرویس پیدا نشد؛ ربات را خودت ری‌استارت کن."
elif ! restart_and_verify; then
    show_log
    warn "ربات با نسخهٔ جدید بالا نیامد؛ برگشت خودکار..."
    put_files "$BK" "${CODE[@]}" "$TOOL" || die "برگرداندن فایل‌ها کامل نشد. بکاپ: $BK"
    restore_dropins || warn "محدودیت‌های قبلی systemd برنگشت. $DROPINS را ببین."
    if restart_and_verify; then die "نسخهٔ قبلی برگشت و ربات روشن است. نسخهٔ جدید نصب نشد."; fi
    show_log
    die "ربات با نسخهٔ قبلی هم بالا نیامد. لاگ بالا را ببین. بکاپ: $BK"
else
    ok "ربات با نسخهٔ جدید روشن است"
fi
info "برگشت به نسخهٔ قبل:  cd $DIR && bash $TOOL --rollback"
