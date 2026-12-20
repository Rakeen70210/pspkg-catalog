#!/usr/bin/env python3
"""Refresh pspkg.com cookies from Chromium.

Reads auth cookies from an existing Netscape cookies.txt, opens Chromium
headless on this machine, seeds the auth cookies, visits pspkg.com so
Cloudflare issues a fresh IP-bound cf_clearance, and writes all pspkg
cookies back out as a Netscape cookies.txt.
"""
import argparse, base64, json, os, re, shutil, socket, struct, subprocess, sys, tempfile, time, urllib.request

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"

def parse_netscape(path):
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            http_only = False
            if line.startswith("#HttpOnly_"):
                http_only = True
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) != 7:
                continue
            domain, flag, cpath, secure, expires, name, value = parts
            if "pspkg" not in domain:
                continue
            try:
                exp = float(expires) if expires else 0
            except ValueError:
                exp = 0
            out.append({
                "domain": domain, "path": cpath or "/",
                "secure": secure.upper() == "TRUE", "httpOnly": http_only,
                "expires": exp, "name": name, "value": value,
            })
    return out

def write_netscape(path, cookies):
    lines = ["# Netscape HTTP Cookie File", "# refreshed from Chromium on this machine", ""]
    for c in sorted(cookies, key=lambda x: (x["domain"], x["name"])):
        dom = ("#HttpOnly_" if c.get("httpOnly") else "") + c["domain"]
        lines.append("\t".join([
            dom,
            "TRUE" if c["domain"].startswith(".") else "FALSE",
            c.get("path", "/"),
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires") or 0)),
            c["name"],
            c["value"],
        ]))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)

class WS:
    def __init__(self, url):
        hostport, path = url[len("ws://"):].split("/", 1)
        host, port = hostport.split(":")
        self.s = socket.create_connection((host, int(port)), timeout=40)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise EOFError("ws closed during handshake")
            buf += chunk
        head, self.carry = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n")[0]:
            raise RuntimeError("ws handshake failed: " + head[:150].decode("latin1"))
        self.next_id = 0

    def send_frame(self, payload):
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126); hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127); hdr += struct.pack(">Q", n)
        hdr += mask
        self.s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _exact(self, n):
        data = bytearray(self.carry)
        self.carry = b""
        while len(data) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError("ws closed")
            data += chunk
        out = bytes(data[:n])
        self.carry = bytes(data[n:])
        return out

    def recv(self):
        frames = []
        while True:
            h = self._exact(2)
            fin = h[0] & 0x80
            opcode = h[0] & 0x0f
            ln = h[1] & 0x7f
            masked = h[1] & 0x80
            if ln == 126:
                ln = struct.unpack(">H", self._exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._exact(8))[0]
            mask = self._exact(4) if masked else None
            payload = self._exact(ln)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:
                continue
            frames.append(payload)
            if fin:
                return json.loads(b"".join(frames))

    def call(self, method, params=None, session=None):
        self.next_id += 1
        msg = {"id": self.next_id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.send_frame(json.dumps(msg).encode())
        while True:
            obj = self.recv()
            if obj.get("id") == self.next_id:
                if "error" in obj:
                    raise RuntimeError(f"{method}: {obj['error']}")
                return obj.get("result", {})

    def close(self):
        try: self.s.close()
        except Exception: pass

def fetch_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def pick_detail_url(seeds, fallback="https://pspkg.com/ps5/bht-14859.html"):
    """Pick a current game detail page (Cloudflare challenges there let the
    browser mint a full-strength clearance cookie)."""
    cookie = "; ".join(f"{c['name']}={c['value']}" for c in seeds)
    req = urllib.request.Request(
        "https://pspkg.com/ps5/ps5-games-list",
        headers={"User-Agent": UA, "Cookie": cookie},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read().decode("utf-8", "replace")
        m = re.search(r'<li[^>]*>\s*<a[^>]+href="(/ps5/[a-z0-9][a-z0-9-]*\.html)"', html)
        if not m:
            m = re.search(r'href="(/ps5/[a-z0-9][a-z0-9-]*\.html)"', html)
        if m:
            return "https://pspkg.com" + m.group(1)
    except Exception:
        pass
    return fallback

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cookies", default="/home/rakeen/pspkg-catalog/cookies.txt")
    ap.add_argument("--out", default=None)
    ap.add_argument("--url", default=None,
                    help="page to visit after seeding cookies (default: a current game detail page)")
    ap.add_argument("--chromium", default="chromium")
    ap.add_argument("--timeout", type=float, default=50)
    ap.add_argument("--keep-profile", action="store_true")
    args = ap.parse_args()
    out = args.out or args.cookies

    seeds = parse_netscape(args.cookies)
    if not seeds:
        print("no pspkg cookies in", args.cookies, file=sys.stderr)
        return 2
    # Drop cf_clearance so Cloudflare issues a fresh one for this host/IP.
    seeds = [c for c in seeds if c["name"] != "cf_clearance"]

    url = args.url
    if not url:
        url = pick_detail_url(seeds)

    prof = tempfile.mkdtemp(prefix="pspkg-chromium-")
    proc = None
    ws = None
    try:
        cmd = [
            args.chromium, "--headless=new", "--remote-debugging-port=0",
            f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check",
            "--window-size=1280,800", f"--user-agent={UA}", "--disable-dev-shm-usage",
            "--noerrdialogs", "--ozone-platform=headless", "--ozone-override-screen-size=800,600",
            "--disable-gpu", "--disable-blink-features=AutomationControlled", "about:blank",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        active = os.path.join(prof, "DevToolsActivePort")
        deadline = time.time() + 25
        while not os.path.exists(active) and time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("chromium exited early")
            time.sleep(0.2)
        with open(active, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        port = int(lines[0]); wpath = lines[1]
        ws = WS(f"ws://127.0.0.1:{port}{wpath}")

        tid = ws.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        sid = ws.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        ws.call("Network.enable", session=sid)
        ws.call("Page.enable", session=sid)

        cd_cookies = []
        for c in seeds:
            d = {
                "name": c["name"], "value": c["value"], "url": "https://pspkg.com/",
                "path": c.get("path", "/"), "secure": bool(c.get("secure")),
                "httpOnly": bool(c.get("httpOnly")),
            }
            if c.get("expires"):
                d["expires"] = float(c["expires"])
            cd_cookies.append(d)
        ws.call("Network.setCookies", {"cookies": cd_cookies}, session=sid)

        ws.call("Page.navigate", {"url": url}, session=sid)
        deadline = time.time() + args.timeout
        last_title = ""
        cf_seen = False
        cookies = []
        while time.time() < deadline:
            time.sleep(1.0)
            ready = ""; title = ""; href = ""
            try:
                ev = ws.call("Runtime.evaluate", {
                    "expression": "JSON.stringify({ready: document.readyState, title: document.title, href: location.href})",
                    "returnByValue": True,
                }, session=sid)
                raw = ev.get("result", {}).get("value", "")
                info = json.loads(raw) if raw else {}
                ready = info.get("ready", "")
                title = info.get("title", "")
                href = info.get("href", "")
                last_title = f"{title} | {href}"[:200]
            except Exception:
                last_title = ""
            try:
                allc = ws.call("Storage.getCookies")["cookies"]
            except Exception:
                allc = []
            try:
                netc = ws.call("Network.getCookies", {
                    "urls": ["https://pspkg.com/", "https://pspkg.com/ps5/", href] if href else ["https://pspkg.com/"],
                }, session=sid).get("cookies", [])
            except Exception:
                netc = []
            merged = {}
            for c in allc + netc:
                if "pspkg" not in c.get("domain", ""):
                    continue
                key = (c["domain"], c["name"])
                merged[key] = c
            cookies = list(merged.values())
            if any(c["name"] == "cf_clearance" for c in cookies):
                cf_seen = True
            title_low = title.strip().lower()
            if cf_seen and ready == "complete" and title_low and "just a moment" not in title_low:
                break
            # If no cf cookie yet but the page has fully loaded, give CF a moment then re-check.
            if ready == "complete" and title_low and "just a moment" not in title_low and not cf_seen:
                time.sleep(1.5)
        if not cookies:
            print("no pspkg cookies retrieved; page title:", last_title, file=sys.stderr)
            return 3
        # convert CDP cookies to netscape shape
        out_cookies = []
        for c in cookies:
            out_cookies.append({
                "domain": c["domain"], "path": c.get("path", "/"),
                "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly")),
                "expires": c.get("expires") if c.get("expires", -1) > 0 else 0,
                "name": c["name"], "value": c["value"],
            })
        names_set = {c["name"] for c in out_cookies}
        if "auth_token" not in names_set or "PHPSESSID" not in names_set:
            print("refusing to overwrite cookies: auth session cookies missing "
                  "(auth expired?); page:", last_title, file=sys.stderr)
            return 5
        write_netscape(out, out_cookies)
        names = sorted(c["name"] for c in out_cookies)
        print(f"refreshed {len(out_cookies)} cookies -> {out} (cf_clearance={'yes' if cf_seen else 'no'}; {', '.join(names)})")
        print("page:", last_title)
        return 0 if cf_seen else 4
    finally:
        if ws:
            try: ws.call("Browser.close")
            except Exception: pass
            ws.close()
        if proc is not None:
            try: proc.wait(timeout=5)
            except Exception:
                proc.terminate()
                try: proc.wait(timeout=3)
                except Exception: proc.kill()
        if not args.keep_profile:
            shutil.rmtree(prof, ignore_errors=True)

if __name__ == "__main__":
    sys.exit(main())
