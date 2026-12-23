#!/usr/bin/env python3
"""Write proxies.json for Herald from the SOCKS inbounds of the local xray config.

The result holds passwords: it gets mode 600 and is never printed.
Run it as your own user; sudo is only used to read the config when that is needed."""
import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

CONFIG = "/usr/local/etc/xray/config.json"
PORTS = range(20001, 20013)


def read_config(path: str) -> dict:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except PermissionError:
        text = subprocess.run(["sudo", "cat", path], stdout=subprocess.PIPE, text=True, check=True).stdout
    return json.loads(text)


def proxy_urls(config: dict) -> list[str]:
    """One URL for each port, in port order. An incomplete list is refused: Herald takes the
    proxy away from an account when its port is missing."""
    found = {}
    for inbound in config.get("inbounds", []):
        port, settings = inbound.get("port"), inbound.get("settings") or {}
        if (inbound.get("protocol") != "socks" or inbound.get("listen") != "127.0.0.1" or port not in PORTS
                or settings.get("auth") != "password" or not settings.get("accounts")):
            continue
        account = settings["accounts"][0]
        found[port] = f"socks5://{quote(account['user'], safe='')}:{quote(account['pass'], safe='')}@127.0.0.1:{port}"
    missing = [str(port) for port in PORTS if port not in found]
    if missing:
        raise ValueError("no SOCKS inbound with a password on 127.0.0.1 for port " + ", ".join(missing))
    return [found[port] for port in PORTS]


def write_private(path: Path, urls: list[str]) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".proxies-")  # mkstemp gives mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(urls, file, indent=1)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def install(path: Path, target: str) -> None:
    host, _, remote = target.partition(":")
    if not host or host.startswith("-") or not remote:
        raise ValueError("--install needs user@host:/path/proxies.json")
    # Copy beside the target first: Herald may read the file at any moment.
    subprocess.run(["scp", "-q", "-p", str(path), f"{target}.new"], check=True)
    new, final = shlex.quote(remote + ".new"), shlex.quote(remote)
    subprocess.run(["ssh", host, f"chmod 600 {new} && mv -f {new} {final}"], check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build proxies.json from the xray config.")
    parser.add_argument("--config", default=CONFIG)
    parser.add_argument("--output", help="file to write (default: proxies.json, or none with --install)")
    parser.add_argument("--install", metavar="USER@HOST:PATH", help="also copy the file to the server with scp")
    args = parser.parse_args(argv)
    try:
        urls = proxy_urls(read_config(args.config))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(args.output or (Path(folder) / "proxies.json" if args.install else "proxies.json"))
            write_private(path, urls)
            if args.install:
                install(path, args.install)
    except json.JSONDecodeError:
        print("error: the config is not valid JSON", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as error:
        # only our own ValueError texts are known to hold no secret
        print("error:", error if type(error) is ValueError else type(error).__name__, file=sys.stderr)
        return 1
    print(f"{len(urls)} proxies written" + (" and installed" if args.install else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
