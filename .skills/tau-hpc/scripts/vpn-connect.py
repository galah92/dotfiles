#!/usr/bin/env python3
"""Connect to TAU GlobalProtect VPN (pure-HTTP SAML auth + split tunnel).

Examples:
  vpn-connect.py --status   Check tunnel, split routes, and uptime / 24h cutoff
  vpn-connect.py 123456     Connect using a 6-digit MFA code

TAU's GlobalProtect gateway ends tunnels after 24 hours and disables reusable
portal auth cookies, so every reconnect requires a fresh 6-digit OTP.
Credentials: TAU_USERNAME / TAU_PASSWORD env vars, falling back to ~/.config/tau-hpc/env.
Exit status: 0 if connected, nonzero otherwise.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import html
from html.parser import HTMLParser
import http.cookiejar
import os
from pathlib import Path
import re
import shlex
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

VPN_HOST = "vpn.tau.ac.il"
PRELOGIN_URL = f"https://{VPN_HOST}/ssl-vpn/prelogin.esp"
TAU_ROUTE_IPS = ("132.66.242.133", "132.67.132.36")
GATEWAY_SESSION_TTL = 24 * 3600
VPNC_SCRIPTS = ("/usr/share/vpnc-scripts/vpnc-script", "/etc/vpnc/vpnc-script")


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return (base if base.is_dir() else Path.home() / ".cache") / "tau-vpn"


def get_creds() -> tuple[str | None, str | None]:
    user, pw = os.environ.get("TAU_USERNAME"), os.environ.get("TAU_PASSWORD")
    if not pw and (home := os.environ.get("HOME")):
        env_file = Path(home) / ".config/tau-hpc/env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k, val = k.removeprefix("export ").strip(), (shlex.split(v)[0] if v.strip() else "")
                    if k == "TAU_USERNAME" and not user:
                        user = val
                    elif k == "TAU_PASSWORD" and not pw:
                        pw = val
    return user, pw


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "form":
            self._cur = {"action": a.get("action", ""), "method": (a.get("method") or "GET").upper(), "inputs": []}
            self.forms.append(self._cur)
        elif tag.lower() == "input" and self._cur is not None:
            self._cur["inputs"].append({"type": (a.get("type") or "text").lower(), "name": a.get("name", ""), "value": a.get("value", "")})

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form":
            self._cur = None


def parse_forms(body: str) -> list[dict]:
    p = _FormParser()
    p.feed(body)
    return p.forms


def extract_cred(headers: dict[str, str], body: str, fallback_user: str) -> tuple[str, str] | None:
    h = {k.lower(): v.strip() for k, v in headers.items() if v}
    if cookie := h.get("prelogin-cookie"):
        return h.get("saml-username") or fallback_user, cookie
    if m := re.search(r'globalprotectcallback:(?://)?([^\s"<>\']+)', body):
        raw = html.unescape(m.group(1))
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            xml = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode()
            tag = lambda n: html.unescape(x.group(1)) if (x := re.search(rf"<{n}>([^<]+)</{n}>", xml)) else None
            u, p = tag("saml-username"), tag("prelogin-cookie")
            if u and p:
                return u, p
    return None


def saml_auth(username: str, password: str, otp: str) -> tuple[str, str]:
    ctx = ssl.create_default_context()
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), urllib.request.HTTPSHandler(context=ctx))
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]

    def fetch(url: str, data: dict[str, str] | bytes | None = None, hdrs: dict[str, str] | None = None) -> tuple[str, dict[str, str], str]:
        payload = urllib.parse.urlencode(data).encode() if isinstance(data, dict) else data
        with opener.open(urllib.request.Request(url, data=payload, headers=hdrs or {}), timeout=25) as r:
            return r.geturl(), dict(r.headers.items()), r.read().decode("utf-8", "replace")

    def submit(base: str, form: dict, extra: dict[str, str] | None = None) -> tuple[str, dict[str, str], str]:
        fields = {i["name"]: i["value"] for i in form["inputs"] if i["name"]} | (extra or {})
        action = urllib.parse.urljoin(base, html.unescape(form["action"]))
        if form["method"] == "POST":
            return fetch(action, fields)
        qs = urllib.parse.urlencode(fields)
        return fetch(f"{action}{'&' if '?' in action else '?'}{qs}" if qs else action)

    def follow(url: str, hdrs: dict[str, str], body: str) -> tuple[str, dict[str, str], str, tuple[str, str] | None]:
        for _ in range(10):
            if cred := extract_cred(hdrs, body, username):
                return url, hdrs, body, cred
            forms = parse_forms(body)
            saml_form = next((f for f in forms if any(i["name"] in {"SAMLRequest", "SAMLResponse"} for i in f["inputs"])), None)
            if saml_form:
                url, hdrs, body = submit(url, saml_form)
                continue
            if len(forms) == 1 and not [i for i in forms[0]["inputs"] if i["type"] not in {"hidden", "submit", "button", "image"}] and "submit()" in body:
                url, hdrs, body = submit(url, forms[0])
                continue
            if m := re.search(r"""(?:(?:window|top|self|parent|document)\.)?location(?:\.href)?\s*=\s*['"]([^'"]+)['"]|location\.replace\(\s*['"]([^'"]+)['"]\s*\)""", body):
                target = html.unescape(m.group(1) or m.group(2))
                if not target.startswith("javascript:"):
                    url, hdrs, body = fetch(urllib.parse.urljoin(url, target))
                    continue
            if m := re.search(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url=([^"\'>\s]+)', body, re.I):
                url, hdrs, body = fetch(urllib.parse.urljoin(url, html.unescape(m.group(1))))
                continue
            break
        return url, hdrs, body, extract_cred(hdrs, body, username)

    # 1. Prelogin -> SAMLRequest POST to nidp
    _, _, xml_text = fetch(PRELOGIN_URL, b"tmp=tmp&clientVer=4100&clientos=Linux", {"User-Agent": "PAN GlobalProtect"})
    saml_b64 = (ET.fromstring(xml_text).findtext("saml-request") or "").strip()
    if not saml_b64:
        raise SystemExit("[-] GlobalProtect prelogin returned no saml-request")
    url, hdrs, body = submit(PRELOGIN_URL, parse_forms(base64.b64decode(saml_b64).decode("utf-8", "replace"))[0])
    url, hdrs, body, cred = follow(url, hdrs, body)
    if cred:
        return cred

    # 2. IdP chooser -> TAUGoogleAuthenticator
    if m := re.search(r'href="([^"]*id=TAUGoogleAuthenticator[^"]*)"', body, re.I):
        url, hdrs, body = fetch(urllib.parse.urljoin(url, html.unescape(m.group(1))))
        url, hdrs, body, cred = follow(url, hdrs, body)
        if cred:
            return cred

    # 3. Username + password
    login_form = next((f for f in parse_forms(body) if any(i["type"] == "password" for i in f["inputs"])), None)
    if not login_form:
        raise SystemExit(f"[-] Expected login form at {url}")
    u_field = next(i["name"] for i in login_form["inputs"] if i["name"] == "Ecom_User_ID" or (i["type"] == "text" and i["name"]))
    p_field = next(i["name"] for i in login_form["inputs"] if i["type"] == "password" and i["name"])
    url, hdrs, body = submit(url, login_form, {u_field: username, p_field: password})
    if "Login failed" in body:
        raise SystemExit("[-] TAU IdP rejected username/password")
    url, hdrs, body, cred = follow(url, hdrs, body)
    if cred:
        return cred

    # 4. OTP (gtoken) -> SAMLResponse POST back to GlobalProtect ACS
    otp_pair = next(((f, i["name"]) for f in parse_forms(body) for i in f["inputs"] if i["name"] == "gtoken" or (i["type"] in {"text", "tel", "number"} and i["name"] not in {"", "Ecom_User_ID"})), None)
    if not otp_pair:
        raise SystemExit(f"[-] Expected OTP form at {url}")
    url, hdrs, body = submit(url, otp_pair[0], {otp_pair[1]: otp})
    if "Login failed" in body or ("Invalid" in body and "SAMLResponse" not in body):
        raise SystemExit("[-] TAU IdP rejected OTP (expired or incorrect?)")
    url, hdrs, body, cred = follow(url, hdrs, body)
    if not cred:
        raise SystemExit(
            f"[-] No GlobalProtect prelogin-cookie found after SAML flow (ended at {url}) "
            "(OTP likely expired, already used, or IdP session timed out — request a fresh 6-digit OTP)"
        )
    return cred


def tunnel_healthy() -> bool:
    if subprocess.run(["ip", "addr", "show", "tun0"], capture_output=True).returncode != 0:
        return False
    return all(
        (r := subprocess.run(["ip", "route", "get", ip], capture_output=True, text=True)).returncode == 0
        and " dev tun0 " in f" {r.stdout} "
        for ip in TAU_ROUTE_IPS
    )


def openconnect_pid() -> int | None:
    with contextlib.suppress(OSError, ValueError):
        pid = int((state_dir() / "openconnect.pid").read_text().strip())
        os.kill(pid, 0)
        return pid
    r = subprocess.run(["pgrep", "-xo", "openconnect"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip().isdigit():
        return int(r.stdout.strip())
    return None


def tunnel_age_seconds() -> float | None:
    pid = openconnect_pid()
    candidates = [Path(f"/proc/{pid}")] if pid is not None else []
    candidates.append(state_dir() / "openconnect.pid")
    for p in candidates:
        with contextlib.suppress(OSError):
            return max(0.0, time.time() - p.stat().st_mtime)
    return None


def format_duration(seconds: float) -> str:
    mins = int(round(max(0.0, seconds) / 60))
    if mins < 60:
        return f"{mins}m"
    hours, rem_mins = divmod(mins, 60)
    return f"{hours}h{rem_mins:02d}m" if rem_mins else f"{hours}h"


def split_tunnel_cmd() -> str:
    vpnc = next((p for p in VPNC_SCRIPTS if os.path.isfile(p) and os.access(p, os.X_OK)), None)
    if not vpnc:
        raise SystemExit(f"[-] vpnc-script not found in {', '.join(VPNC_SCRIPTS)}")
    routes = [("132.66.0.0", "255.255.0.0", "16"), ("132.67.0.0", "255.255.0.0", "16")]
    for host in os.environ.get("TAU_EXTRA_VPN_HOSTS", "").split():
        with contextlib.suppress(socket.gaierror):
            for ip in sorted({info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)}):
                routes.append((ip, "255.255.255.255", "32"))
    env = [f"CISCO_SPLIT_INC={len(routes)}"]
    for i, (addr, mask, masklen) in enumerate(routes):
        env.append(f"CISCO_SPLIT_INC_{i}_ADDR={addr} CISCO_SPLIT_INC_{i}_MASK={mask} CISCO_SPLIT_INC_{i}_MASKLEN={masklen}")
    return f"{' '.join(env)} exec {shlex.quote(vpnc)}"


def connect_vpn(username: str, cookie: str) -> bool:
    cmd = [
        "sudo", "openconnect", "--protocol=gp", f"--user={username}",
        "--usergroup=gateway:prelogin-cookie", "--passwd-on-stdin", "--background",
        "--reconnect-timeout=3600", "--force-dpd=30",
        f"--pid-file={state_dir() / 'openconnect.pid'}", "--syslog",
        "--script", split_tunnel_cmd(), VPN_HOST,
    ]
    with contextlib.suppress(subprocess.TimeoutExpired):
        res = subprocess.run(cmd, input=cookie + "\n", capture_output=True, text=True, timeout=45)
        if res.returncode != 0:
            print(f"[i] openconnect rejected gateway:prelogin-cookie (exit {res.returncode})")
    for _ in range(15):
        if tunnel_healthy():
            return True
        time.sleep(1)
    if openconnect_pid() is not None:
        print("[i] openconnect is still retrying; not starting another tunnel")
    return False


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--status", action="store_true", help="print VPN status and uptime (exit 0 if healthy)")
    p.add_argument("otp", nargs="?", help="6-digit TAU Google Authenticator code")
    args = p.parse_args()

    if args.status:
        if tunnel_healthy():
            age = tunnel_age_seconds()
            timing = ""
            if age is not None:
                rem = GATEWAY_SESSION_TTL - age
                left = f"~{format_duration(rem)} until 24h cutoff" if rem > 0 else "past 24h cutoff"
                timing = f" (up {format_duration(age)}, {left})"
            print(f"[+] TAU VPN connected: tun0 and both split routes are active{timing}")
            raise SystemExit(0)
        if openconnect_pid() is not None:
            print("[i] openconnect running; waiting on tun0/routes")
        else:
            print("[-] TAU VPN disconnected (fresh 6-digit OTP required; TAU gateway sessions expire after 24h)")
        raise SystemExit(1)

    d = state_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (d / "connect.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("[-] Another TAU VPN connection attempt is already running")

        if tunnel_healthy():
            print("[+] Existing shared TAU VPN tunnel is healthy; no authentication needed")
            return
        if openconnect_pid() is not None:
            raise SystemExit("[i] openconnect is already retrying; not starting a duplicate tunnel")

        otp = args.otp if args.otp is not None else input("Enter 2FA code: ").strip()
        if not re.fullmatch(r"[0-9]{6}", otp):
            raise SystemExit("[-] TAU MFA code must contain exactly six digits")
        user, pw = get_creds()
        if not user or not pw:
            raise SystemExit("[-] Set TAU_USERNAME/TAU_PASSWORD (or ~/.config/tau-hpc/env)")

        try:
            saml_user, cookie = saml_auth(user, pw, otp)
        except (urllib.error.URLError, TimeoutError, ET.ParseError) as exc:
            raise SystemExit(f"[-] SAML HTTP auth error: {exc}") from exc
        if not connect_vpn(saml_user, cookie):
            raise SystemExit("[-] VPN connection failed (tun0/split routes unavailable)")
        print("[+] VPN connected")


if __name__ == "__main__":
    main()
