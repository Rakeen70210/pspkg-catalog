#!/usr/bin/env python3
"""
pspkg2pegasus.py — build a Pegasus DL+ catalog from pspkg.com/ps5/

Pegasus DL+ (github.com/pegasus-ps5/pegasus-dl) consumes remote JSON catalogs:

    {
      "name": "Catalog name",
      "version": 1,
      "packages": [
        {
          "titleId": "PPSA08560",
          "title": "Split Fiction",
          "createdAt": "2026-04-12T00:00:00.000Z",
          "version": "v1.500",
          "category": "game",
          "posterUrl": "https://.../cover.webp",
          "originalPosterUrl": "https://.../cover.webp",
          "description": "Region: USA\\nSize: 75GB\\n...",
          "downloadSource": "https://pspkg.com/ps5/sf-7521.html",
          "downloadLinks": [
            {"name": "PSPKG — Split Fiction", "url": "https://pspkg.com/ps5/download-sf-7521.html"}
          ]
        }
      ]
    }

This script harvests the public catalog pages of pspkg.com/ps5/ (listing + game
detail pages), normalizes them into that shape, and writes a single JSON file.

Design notes
------------
* Standard library only — no pip install, runs on anything with Python 3.9+.
* Polite by default: one request at a time, 1.2 s apart, exponential backoff on
  rate limiting, on-disk HTML cache so an interrupted run resumes where it left
  off instead of re-hitting the site.
* Respects robots.txt (the listing and detail pages are allowed; the gated
  /download- pages are not fetched — they are only linked, which is exactly the
  "open provider page, capture download" flow Pegasus DL+ ships with).
* Optional --links-file lets you merge direct links you captured yourself
  (e.g. after passing the provider's own check in a browser) into the catalog.

Usage
-----
    python3 pspkg2pegasus.py                       # full run -> catalogs/pspkg-ps5.json
    python3 pspkg2pegasus.py --limit 25 --out sample.json
    python3 pspkg2pegasus.py --refresh --delay 2.0
    python3 pspkg2pegasus.py --links-file captured.json

Exit codes: 0 ok, 1 blocked/aborted, 2 bad input.
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://pspkg.com"
LIST_PATH = "/ps5/ps5-games-list"
# Keep this in sync with refresh_cookies.py: Cloudflare's cf_clearance is tied
# to the User-Agent that obtained it.
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "cache")


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
class FetchError(RuntimeError):
    def __init__(self, msg: str, challenge: bool = False):
        super().__init__(msg)
        self.challenge = challenge


class Fetcher:
    def __init__(self, delay: float = 3.0, retries: int = 4, cookie_file: str | None = None,
                 cooldown: float = 300.0, transport: str = "auto"):
        self.delay = delay
        self.retries = retries
        self.cooldown = cooldown
        self.last = 0.0
        self.opener = urllib.request.build_opener()
        self.cookie_file = cookie_file
        if transport == "auto":
            transport = "curl" if shutil.which("curl") else "urllib"
        self.transport = transport
        if cookie_file and transport == "urllib":
            self._load_cookies(cookie_file)
        if cookie_file:
            self._load_cookies(cookie_file)

    def _load_cookies(self, path: str) -> None:
        """Load a Netscape cookies.txt exported from a browser session."""
        import http.cookiejar

        jar = http.cookiejar.MozillaCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def _throttle(self) -> None:
        wait = self.delay - (time.monotonic() - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()

    def get(self, url: str, attempts: int | None = None) -> str:
        tries = attempts or self.retries

        for attempt in range(1, tries + 1):
            self._throttle()
            try:
                body, status = (self._get_curl(url) if self.transport == "curl"
                                else (self._get_urllib(url), 200))
            except FetchError:
                raise
            except Exception as e:
                print(f"  ! network error on {url}: {e} — retry {attempt}", file=sys.stderr)
                time.sleep(min(20, 2 ** attempt))
                continue

            if status in (403, 429) or "Just a moment" in body[:2000]:
                # Cloudflare's rate challenge. One long cool-down, then give
                # up on this run instead of digging the hole deeper.
                if attempt < tries and self.cooldown:
                    print(f"  ! HTTP {status} on {url} — cooling down {self.cooldown:.0f}s",
                          file=sys.stderr)
                    time.sleep(self.cooldown)
                    self.cooldown = min(self.cooldown * 2, 300)
                    continue
                raise FetchError(f"HTTP {status} (rate limited / challenge) on {url}", challenge=True)
            if status >= 500:
                time.sleep(min(20, 2 ** attempt))
                continue
            if status == 404:
                raise FetchError(f"404 not found: {url}")
            if status >= 400:
                raise FetchError(f"HTTP {status} on {url}")
            return body

        raise FetchError(f"giving up on {url} after {tries} attempts")

    def _get_curl(self, url: str) -> tuple[str, int]:
        """Use curl when available: its TLS fingerprint survives Cloudflare's
        bot checks, where Python's ssl handshake gets challenged."""
        cmd = [
            "curl", "-sS", "--compressed", "--max-time", "45",
            "-A", UA,
            "-H", "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "-H", "Accept-Language: en-US,en;q=0.9",
            "-w", "\n%{http_code}",
        ]
        if self.cookie_file:
            cmd += ["-b", self.cookie_file]
        cmd.append(url)
        res = subprocess.run(cmd, capture_output=True, timeout=60)
        out = res.stdout.decode("utf-8", "replace")
        body, _, code = out.rpartition("\n")
        try:
            status = int(code.strip())
        except ValueError:
            status = 0
        if res.returncode != 0 and status == 0:
            raise FetchError(f"curl failed ({res.returncode}): {res.stderr.decode(errors='replace')[:200]}")
        return body, status

    def _get_urllib(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip",
            },
        )
        with self.opener.open(req, timeout=45) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw.decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# Minimal robots.txt handling
# --------------------------------------------------------------------------- #
def load_robots(fetcher: Fetcher) -> list[re.Pattern]:
    try:
        txt = fetcher.get(BASE + "/robots.txt")
    except Exception:
        return []
    rules, active = [], False
    for line in txt.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = (s.strip() for s in line.split(":", 1))
        if key.lower() == "user-agent":
            active = val == "*"
        elif key.lower() == "disallow" and active and val:
            rules.append(re.compile("^" + re.escape(val).replace(r"\*", ".*")))
    return rules


def allowed(rules: list[re.Pattern], path: str) -> bool:
    return not any(r.match(path) for r in rules)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
TAG = re.compile(r"<[^>]+>")
WS = re.compile(r"[ \t\r\f\v]+")


def clean_text(fragment: str) -> str:
    if not fragment:
        return ""
    txt = TAG.sub(" ", fragment)
    txt = html.unescape(txt)
    txt = WS.sub(" ", txt)
    return "\n".join(ln.strip() for ln in txt.splitlines() if ln.strip())


def first(pattern: str, blob: str, group: int = 1, flags: int = re.S) -> str:
    m = re.search(pattern, blob, flags)
    return html.unescape(m.group(group)).strip() if m else ""


def parse_list_page(blob: str) -> list[dict]:
    """Parse /ps5/ps5-games-list — one <li> per game with slug, title, date."""
    out = []
    for m in re.finditer(
        r'<li><a href="(/ps5/[^"]+\.html)">.*?<span class="gl-t"[^>]*>(.*?)</span>\s*'
        r'<span class="gl-m">([^<]*)</span>',
        blob,
        re.S,
    ):
        path, title, date = m.groups()
        out.append(
            {
                "path": path,
                "title": clean_text(title),
                "date": date.strip(),
                "id": re.search(r"-(\d+)\.html$", path).group(1) if re.search(r"-(\d+)\.html$", path) else "",
            }
        )
    return out


def parse_list_cards(blob: str) -> list[dict]:
    """Parse the storefront grid (/ps5/?page=N): one card per game."""
    out = []
    for m in re.finditer(
        r'<a class="gcard" href="([^"]+)"[^>]*data-id="(\d+)".*?'
        r'<img src="([^"]+)"[^>]*alt="([^"]*)".*?'
        r'<span class="gtitle">(.*?)</span>(.*?)</a>',
        blob,
        re.S,
    ):
        path, gid, img, alt, title, rest = m.groups()
        downloads = first(r'</svg>\s*([\d,]+)\s*</span>', rest)
        rating = first(r'class="gstar">.*?</svg>\s*([\d.]+)\s*</span>', rest)
        out.append(
            {
                "path": path,
                "id": gid,
                "title": clean_text(title) or html.unescape(alt),
                "date": "",
                "cover": html.unescape(img),
                "downloads": downloads,
                "rating": rating,
            }
        )
    return out


def info_row(blob: str, label: str) -> str:
    return first(
        r'>' + re.escape(label) + r'</span><span class="info-value"[^>]*>(.*?)</span>', blob
    )


def parse_detail(blob: str, entry: dict) -> dict | None:
    title = clean_text(first(r'<h1 class="gp-title"[^>]*>(.*?)</h1>', blob)) or entry["title"]
    if not title:
        return None

    cover = first(r'<img[^>]*class="[^"]*gp-cover[^"]*"[^>]*src="([^"]+)"', blob) or first(
        r'<meta property="og:image" content="([^"]+)"', blob
    )
    if cover.startswith("/"):
        cover = BASE + cover

    title_id = ""
    ppsa = re.findall(r"PPSA\d{5}", blob)
    if ppsa:
        title_id = ppsa[0]

    dl_path = first(r'href="(/ps5/download-[^"]+\.html)"', blob)

    version_row = info_row(blob, "Version")
    region = ""
    if "–" in version_row:
        region = version_row.split("–", 1)[1].strip()
    elif "-" in version_row and "PPSA" in version_row:
        region = version_row.split("-", 1)[1].strip()

    size = info_row(blob, "Size")
    developer = info_row(blob, "Developer")
    publisher = info_row(blob, "Publisher")
    genre = info_row(blob, "Genre")
    release = info_row(blob, "Release Date")

    blurb = clean_text(first(r'<div class="description-content"[^>]*>(.*?)</div>\s*</div>', blob))
    blurb = re.sub(r"\s*\n\s*", " ", blurb).strip()
    if len(blurb) > 900:
        blurb = blurb[:900].rsplit(" ", 1)[0].rstrip(",;:") + "…"

    facts = []
    for label, value in (
        ("Region", region),
        ("Size", size),
        ("Developer", developer),
        ("Publisher", publisher),
        ("Genre", genre),
        ("Release", release),
        ("Source", "pspkg.com"),
    ):
        if value:
            facts.append(f"{label}: {value}")
    description = "\n".join(facts)
    if blurb:
        description += "\n\n" + blurb

    created = entry.get("date") or release
    iso = ""
    m = re.match(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", created or "")
    if m:
        y, mo, d = (int(x) for x in m.groups())
        iso = f"{y:04d}-{mo:02d}-{d:02d}T00:00:00.000Z"
    else:
        # pspkg writes dd/mm/yyyy inside the blurb, e.g. "Release date: 19/11/2026"
        m = re.search(r"Release date:\s*(\d{1,2})/(\d{1,2})/(\d{4})", blurb or "", re.I)
        if m:
            d, mo, y = (int(x) for x in m.groups())
            iso = f"{y:04d}-{mo:02d}-{d:02d}T00:00:00.000Z"
        else:
            m = re.match(r"(\d{4})", release or "")
            if m:
                iso = f"{int(m.group(1)):04d}-01-01T00:00:00.000Z"
    if not iso:
        iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    if not title_id:
        # No PPSA anywhere on the page (unreleased / no package yet). Keep a
        # stable, obviously-synthetic id that still matches the 4-letter +
        # 5-digit title-id shape (PS5 Library drops other ids, and without a
        # title_id it shows no cover art at all).
        gid = entry.get("id") or (re.search(r"-(\d+)\.html$", entry["path"]).group(1)
                                  if re.search(r"-(\d+)\.html$", entry["path"]) else "0")
        title_id = f"PSPK{gid.zfill(5)}"

    links = []
    if dl_path:
        links.append(
            {
                "name": f"PSPKG — {title} ({size or 'size n/a'})",
                "url": BASE + dl_path,
            }
        )

    return {
        "titleId": title_id,
        "title": title,
        "createdAt": iso,
        "version": "",
        "category": "game",
        "posterUrl": cover,
        "originalPosterUrl": cover,
        "description": description,
        "downloadSource": BASE + entry["path"],
        "downloadLinks": links,
        "_pspkg": {"id": entry.get("id", ""), "slug": entry["path"], "region": region},
    }


def iso_date(entry: dict, release: str = "", blurb: str = "") -> str:
    created = entry.get("date") or release
    m = re.match(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", created or "")
    if m:
        y, mo, d = (int(x) for x in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}T00:00:00.000Z"
    # pspkg writes dd/mm/yyyy inside the blurb, e.g. "Release date: 19/11/2026"
    m = re.search(r"Release date:\s*(\d{1,2})/(\d{1,2})/(\d{4})", blurb or "", re.I)
    if m:
        d, mo, y = (int(x) for x in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}T00:00:00.000Z"
    m = re.match(r"(\d{4})", release or "")
    if m:
        return f"{int(m.group(1)):04d}-01-01T00:00:00.000Z"
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def download_url(path: str) -> str:
    """pspkg convention: /ps5/sf-7521.html -> /ps5/download-sf-7521.html"""
    slug = path.rstrip("/").split("/")[-1]
    return f"{BASE}/ps5/download-{slug}"


def build_light(entry: dict) -> dict | None:
    """Package built from a storefront card alone — no detail page needed."""
    title = entry.get("title") or ""
    if not title:
        return None
    gid = entry.get("id") or (re.search(r"-(\d+)\.html$", entry["path"]).group(1)
                              if re.search(r"-(\d+)\.html$", entry["path"]) else "0")
    cover = entry.get("cover") or f"{BASE}/images/placeholder.jpg"
    bits = []
    if entry.get("downloads"):
        bits.append(f"Downloads: {entry['downloads']}")
    if entry.get("rating"):
        bits.append(f"Rating: {entry['rating']}/5")
    bits.append("Source: pspkg.com")
    return {
        "titleId": f"PSPK{gid.zfill(5)}",
        "title": title,
        "createdAt": iso_date(entry),
        "version": "",
        "category": "game",
        "posterUrl": cover,
        "originalPosterUrl": cover,
        "description": "\n".join(bits),
        "downloadSource": BASE + entry["path"],
        "downloadLinks": [{"name": f"PSPKG — {title}", "url": download_url(entry["path"])}],
        "_pspkg": {"id": gid, "slug": entry["path"]},
    }


def enrich_entry(fetcher: "Fetcher", rules: list, entry: dict, args,
                 failures: list[str]) -> tuple[dict | None, bool]:
    """Fetch + parse one detail page, with cache and gated-page markers.

    Returns (package, challenged) — challenged is True when Cloudflare refused
    the page, which lets the caller back off instead of grinding.
    """
    slug = entry["path"].rstrip("/").split("/")[-1].replace(".html", "")
    cache_path = os.path.join(CACHE_DIR, slug + ".html")
    marker = cache_path + ".403"
    if os.path.exists(marker) and not args.refresh:
        if time.time() - os.path.getmtime(marker) < args.marker_ttl * 86400:
            failures.append(entry["path"])
            return None, False
    blob = ""
    if os.path.exists(cache_path) and not args.refresh:
        with open(cache_path, encoding="utf-8", errors="replace") as fh:
            blob = fh.read()
    if not blob or "gp-title" not in blob:
        if not allowed(rules, entry["path"]):
            failures.append(entry["path"])
            return None, False
        try:
            blob = fetcher.get(BASE + entry["path"], attempts=args.page_attempts)
            with open(cache_path, "w", encoding="utf-8") as fh:
                fh.write(blob)
        except FetchError as e:
            print(f"  ! {entry['path']}: {e}", file=sys.stderr)
            failures.append(entry["path"])
            open(marker, "w").close()
            if not e.challenge:
                raise
            return None, True
    pkg = parse_detail(blob, entry)
    if pkg and not pkg["posterUrl"]:
        pkg["posterUrl"] = pkg["originalPosterUrl"] = entry.get("cover", "")
    return pkg, False


# --------------------------------------------------------------------------- #
# Build
# --------------------------------------------------------------------------- #
def merge_links(packages: list[dict], links_file: str) -> int:
    """Merge user-captured direct links.

    Keys in the file may be:
      * a titleId            "PPSA08560"
      * a pspkg slug         "slug:sf-7521"   (works before enrichment)
      * a pspkg numeric id   "id:7521"
    Values: [{"name": "...", "url": "..."}, ...]
    """
    try:
        with open(links_file, encoding="utf-8") as fh:
            extra = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        print(f"! could not read links file: {e}", file=sys.stderr)
        return 0
    added = 0
    for pkg in packages:
        meta = pkg.get("_pspkg") or {}
        slug = meta.get("slug") or pkg.get("downloadSource", "")
        slug = re.sub(r"^.*?/ps5/(?:download-)?", "", slug).replace(".html", "")
        keys = [pkg["titleId"]]
        if pkg["titleId"].startswith("PSPK") and not pkg["titleId"].startswith("PSPKG"):
            # Keep accepting links captured under the old 5-letter synthetic id.
            keys.append("PSPKG" + pkg["titleId"][4:])
        if slug:
            keys.append(f"slug:{slug}")
        if meta.get("id"):
            keys.append(f"id:{meta['id']}")
        seen = {l["url"] for l in pkg["downloadLinks"]}
        for key in keys:
            for link in extra.get(key, []):
                url = link.get("url")
                if url and url not in seen:
                    pkg["downloadLinks"].append({"name": link.get("name", "Direct"), "url": url})
                    seen.add(url)
                    added += 1
    return added


def merge_duplicates(packages: list[dict]) -> tuple[list[dict], int]:
    """Collapse packages that share a titleId (same game, multiple pspkg pages)."""
    merged: dict[str, dict] = {}
    order: list[str] = []
    dropped = 0
    for pkg in packages:
        key = pkg["titleId"]
        if key not in merged:
            merged[key] = pkg
            order.append(key)
            continue
        dropped += 1
        keep = merged[key]
        for link in pkg["downloadLinks"]:
            if link["url"] not in {l["url"] for l in keep["downloadLinks"]}:
                keep["downloadLinks"].append(link)
    return [merged[k] for k in order], dropped


def merge_only(args: argparse.Namespace) -> int:
    """Patch an existing catalog in place with captured direct links."""
    try:
        with open(args.out, encoding="utf-8") as fh:
            catalog = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        print(f"! could not read catalog {args.out}: {e}", file=sys.stderr)
        return 2
    packages = catalog.get("packages", [])
    added = merge_links(packages, args.links_file)
    catalog["packageCount"] = len(packages)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(catalog, fh, ensure_ascii=False, indent=1)
    print(f"✓ merged {added} link(s) into {args.out} ({len(packages)} packages)")
    return 0


def build(args: argparse.Namespace) -> int:
    if args.merge_only:
        return merge_only(args)
    os.makedirs(CACHE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)

    fetcher = Fetcher(delay=args.delay, retries=args.retries,
                      cookie_file=args.cookie_file, cooldown=args.cooldown,
                      transport=args.transport)
    rules = [] if args.ignore_robots else load_robots(fetcher)

    # 1. enumerate
    entries: list[dict] = []
    if args.offline:
        print("→ offline mode: enumerating from cache/")
        for name in sorted(os.listdir(CACHE_DIR)):
            if not name.endswith(".html"):
                continue
            blob = open(os.path.join(CACHE_DIR, name), encoding="utf-8", errors="replace").read()
            canon = first(r'<link rel="canonical" href="([^"]+)"', blob)
            path = urllib.parse.urlparse(canon).path if canon else f"/ps5/{name}"
            entries.append({"path": path, "title": "", "date": "", "id": ""})
    else:
        # games-list: title + date for every game, one request
        print(f"→ enumerating {LIST_PATH}")
        try:
            entries = parse_list_page(fetcher.get(BASE + LIST_PATH))
        except Exception as e:
            print(f"  ! {e}", file=sys.stderr)

        # storefront grid: covers + ratings, and the fallback enumeration
        if args.cards or not entries:
            print("→ collecting storefront cards")
            cards: dict[str, dict] = {}
            page = 1
            while page <= args.max_pages:
                query = f"/ps5/?page={page}"
                if not allowed(rules, query):
                    break
                try:
                    chunk = parse_list_cards(fetcher.get(BASE + query))
                except Exception as e:
                    print(f"  ! page {page}: {e}", file=sys.stderr)
                    break
                if not chunk:
                    break
                for card in chunk:
                    cards.setdefault(card["path"], card)
                print(f"  page {page}: +{len(chunk)} (total {len(cards)})", flush=True)
                if args.limit and len(cards) >= args.limit:
                    break
                if len(chunk) < 30:
                    break
                page += 1
            if entries:
                for entry in entries:
                    card = cards.get(entry["path"])
                    if card:
                        entry["cover"] = card.get("cover", "")
                        entry["downloads"] = card.get("downloads", "")
                        entry["rating"] = card.get("rating", "")
            else:
                entries = list(cards.values())

    # de-dupe by path, keep first
    seen, unique = set(), []
    for e in entries:
        if e["path"] not in seen:
            seen.add(e["path"])
            unique.append(e)
    entries = unique
    print(f"→ {len(entries)} games discovered")

    if args.limit:
        entries = entries[: args.limit]

    # 2. detail pages (optional enrichment, degrades to card data)
    packages: list[dict] = []
    failures: list[str] = []
    streak = 0
    challenged_streak = 0
    started = time.monotonic()
    for idx, entry in enumerate(entries, 1):
        if args.enrich and args.time_budget and time.monotonic() - started > args.time_budget * 60:
            print(f"→ time budget reached at {idx}/{len(entries)} — "
                  f"remaining games use card data", flush=True)
            args.enrich = False
        pkg = None
        if args.enrich:
            try:
                pkg, challenged = enrich_entry(fetcher, rules, entry, args, failures)
                streak = 0
                challenged_streak = challenged_streak + 1 if challenged else 0
                if challenged_streak >= args.max_challenge_streak:
                    print(f"→ {challenged_streak} detail pages challenged in a row — "
                          f"finishing with card data (re-run later to enrich)", flush=True)
                    args.enrich = False
            except FetchError as e:
                streak += 1
                print(f"  ! {entry['path']}: {e}", file=sys.stderr)
                if streak >= args.max_fail_streak:
                    print(f"  ! {streak} network failures in a row — "
                          f"continuing without detail pages", file=sys.stderr)
                    args.enrich = False
        if not pkg:
            pkg = build_light(entry)
        if not pkg:
            failures.append(entry["path"])
            continue
        packages.append(pkg)

        if idx % 50 == 0 or idx == len(entries):
            print(f"  [{idx}/{len(entries)}] {pkg['title'][:55]} — {len(packages)} packages, "
                  f"{len(failures)} skipped")

        if args.checkpoint and idx % args.checkpoint == 0:
            write_catalog(packages, args, partial=True)

    # 3. merge + write
    packages, dropped = merge_duplicates(packages)
    if dropped:
        print(f"→ merged {dropped} duplicate titleId entr{'y' if dropped == 1 else 'ies'}")

    if args.links_file:
        n = merge_links(packages, args.links_file)
        print(f"→ merged {n} direct link(s) from {args.links_file}")

    # drop empty-link entries? keep them: downloadSource still opens in-app.
    write_catalog(packages, args)
    print(f"✓ wrote {len(packages)} packages → {args.out}")
    if failures:
        print(f"! {len(failures)} page(s) failed; re-run to retry from cache", file=sys.stderr)
    return 0 if packages else 1


def write_catalog(packages: list[dict], args: argparse.Namespace, partial: bool = False) -> None:
    out = {
        "name": args.name,
        "description": "PS5 games catalog generated from pspkg.com/ps5/",
        "version": 1,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": BASE + "/ps5/",
        "packageCount": len(packages),
        "packages": [{k: v for k, v in p.items() if not k.startswith("_")} for p in packages],
    }
    path = args.out if not partial else args.out + ".partial"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    if partial:
        print(f"  … checkpoint {len(packages)} → {path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a Pegasus DL+ catalog from pspkg.com/ps5/")
    ap.add_argument("--out", default=os.path.join(HERE, "catalogs", "pspkg-ps5.json"))
    ap.add_argument("--name", default="PSPKG PS5")
    ap.add_argument("--limit", type=int, default=0, help="only process N games (testing)")
    ap.add_argument("--max-pages", type=int, default=100, help="storefront pagination cap")
    ap.add_argument("--delay", type=float, default=5.0, help="seconds between requests")
    ap.add_argument("--cooldown", type=float, default=600.0,
                    help="seconds to pause when Cloudflare challenges (0 disables)")
    ap.add_argument("--retries", type=int, default=4)
    ap.add_argument("--page-attempts", type=int, default=2,
                    help="attempts per detail page before skipping it")
    ap.add_argument("--max-fail-streak", type=int, default=4,
                    help="abort after this many consecutive network failures")
    ap.add_argument("--marker-ttl", type=float, default=1,
                    help="days before a Cloudflare-blocked page is retried again")
    ap.add_argument("--max-challenge-streak", type=int, default=3,
                    help="stop enriching after N Cloudflare challenges in a row")
    ap.add_argument("--time-budget", type=float, default=0,
                    help="minutes to spend on detail enrichment before the rest "
                         "of the catalog falls back to card data (0 = unlimited)")
    ap.add_argument("--offline", action="store_true",
                    help="build from cached HTML only, no network")
    ap.add_argument("--no-cards", dest="cards", action="store_false",
                    help="skip storefront pages (no covers unless detail pages are cached)")
    ap.add_argument("--no-enrich", dest="enrich", action="store_false",
                    help="skip detail pages; build from listing data only (fast)")
    ap.set_defaults(cards=True, enrich=True)
    ap.add_argument("--transport", choices=["auto", "curl", "urllib"], default="auto",
                    help="HTTP client (auto prefers curl: its TLS fingerprint "
                         "passes Cloudflare where urllib gets challenged)")
    ap.add_argument("--refresh", action="store_true", help="ignore HTML cache")
    ap.add_argument("--checkpoint", type=int, default=250, help="write .partial every N games")
    ap.add_argument("--cookie-file", help="Netscape cookies.txt from a browser session")
    ap.add_argument("--links-file", help='JSON of captured direct links: {"PPSA...": [...]}')
    ap.add_argument("--merge-only", action="store_true",
                    help="only merge --links-file into the existing --out catalog (no scraping)")
    ap.add_argument("--ignore-robots", action="store_true")
    args = ap.parse_args()

    try:
        return build(args)
    except KeyboardInterrupt:
        print("\ninterrupted — cache kept, re-run to resume", file=sys.stderr)
        return 130
    except RuntimeError as e:
        print(f"\n{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
