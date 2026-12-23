# میزبان پروکسی (سرور خانگی)

این پوشه اسکریپت‌های لازم برای ساخت و بازسازی میزبان پروکسی را دارد. xray فقط روی همین میزبان (سرور خانگی، پشت استارلینک) اجرا می‌شود؛ روی سرور Herald (۲۱۲) هیچ xray نصب نمی‌شود.

## اجزا
- `herald-proxy-apply`: اسکریپت کمکی (`/usr/local/bin/herald-proxy-apply`) که یک outbound را در `/usr/local/etc/xray/config.json` عوض می‌کند و xray را ری‌استارت می‌کند. ورودی JSON از stdin: `{"port": 20001, "vless_url": "vless://..."}`. فقط پورت‌های 20001–20012، فقط vless با سرور غیرمحلی، با بکاپ و برگشت خودکار در صورت خطای restart.
- `build_proxies.py`: خواندن inboundهای socks کانفیگ xray و ساخت `proxies.json`:

```bash
sudo python3 deploy/proxy-host/build_proxies.py --output /tmp/proxies.json
sudo python3 deploy/proxy-host/build_proxies.py --install root@212.100.171.80:/root/herald/proxies.json
```

خروجی حاوی رمز است؛ اسکریپت آن را چاپ نمی‌کند، مجوز فایل ۶۰۰ می‌گذارد و نسخهٔ موقت روی سرور را اتمیک جایگزین می‌کند. برای بازسازی `proxies.json` روی ۲۱۲ همین دستور `--install` کافی است (نیاز به کلید/known_hosts برای root@212).

## نصب مجدد از صفر (خلاصه)
1. نصب xray با اسکریپت رسمی (`bash -c "$(curl -L https://github.com/XTLS/Xray-install/raw/main/install-release.sh)" @ install`) و فعال‌سازی `systemctl enable --now xray`.
2. در `/usr/local/etc/xray/config.json` (مجوز ۶۰۰) ۱۲ inbound از نوع `socks` روی `127.0.0.1` پورت‌های `20001`..`20012` با `auth: password` و کاربر/رمز تصادفی بسازید؛ برای هر پورت یک outbound از نوع `vless` با تگ `out-200NN` و یک `freedom` با تگ `direct`؛ `routing.rules` هر `in-200NN` را به `out-200NN` وصل کند؛ `log: {"loglevel":"warning","access":"none"}`. یک نمونه از خروجی کانفیگ روی سرور فعلی: `/usr/local/etc/xray/config.json`.
3. کلید تونل: روی میزبان `ssh-keygen -t ed25519 -f ~/.ssh/herald-proxy-tunnel`؛ کلید عمومی را روی ۲۱۲ در `/root/.ssh/authorized_keys` با `restrict,port-forwarding,permitlisten="127.0.0.1:20001"` تا `20012` ثبت کنید (یا `permitlisten="127.0.0.1:*"` محدود به همان کلید). `GatewayPorts no` روی ۲۱۲ کافی است.
4. سرویس systemd تونل (`herald-proxy-tunnel`) با autossh:
   `autossh -M 0 -N -T -i ~/.ssh/herald-proxy-tunnel -o IdentitiesOnly=yes -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -R 127.0.0.1:20001:127.0.0.1:20001 ... -R 127.0.0.1:20012:127.0.0.1:20012 root@212.100.171.80` با `Restart=always`.
5. نصب helper: `sudo install -m 755 deploy/proxy-host/herald-proxy-apply /usr/local/bin/herald-proxy-apply`. دسترسی از ۲۱۲: روی ۲۱۲ کلید `/root/.ssh/herald-home-proxy` بسازید و کلید عمومی را در `~/.ssh/authorized_keys` همین میزبان با `restrict,from="127.0.0.1",command="sudo -n /usr/local/bin/herald-proxy-apply"` ثبت کنید (کاربر mmlosi باید `sudo -n` برای همین دستور داشته باشد). اتصال از ۲۱۲ از طریق تونل موجود `127.0.0.1:2222` به sshd میزبان است.
6. `sudo python3 deploy/proxy-host/build_proxies.py --install root@212.100.171.80:/root/herald/proxies.json` و سپس روی ۲۱۲ تست هر پورت با `curl --socks5-hostname user:pass@127.0.0.1:200NN https://api.ipify.org`.
7. ری‌استارت: `sudo systemctl restart xray herald-proxy-tunnel`؛ مستندات زندهٔ پورت‌ها و IPها در `/root/herald/PROXY.md` روی ۲۱۲.

نکته: هر `apply` کل xray را چند ثانیه ری‌استارت می‌کند؛ کد Herald پنجرهٔ مهلت `PROXY_RESTART_GRACE` (۹۰ ثانیه) دارد تا این قطعی کوتاه باعث بن/سوئیچ زنجیره‌ای نشود.
