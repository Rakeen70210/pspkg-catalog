# pspkg → Pegasus DL+ catalog builder

Turns the public catalog at **pspkg.com/ps5/** into a JSON catalog that
**Pegasus DL+** (`github.com/pegasus-ps5/pegasus-dl`) can load as a source.

```
pspkg.com/ps5/  ──scrape──▶  pspkg-ps5.json  ──host anywhere──▶  Pegasus DL+ → Sources
```

---

## What Pegasus DL+ expects

Pegasus loads a remote JSON document shaped like this (that is what
`catalogs/dlps.json`, `pfs.json`, `zer0.json` all return):

```json
{
  "name": "PSPKG PS5",
  "version": 1,
  "packages": [
    {
      "titleId": "PPSA08560",
      "title": "Split Fiction",
      "createdAt": "2026-04-12T00:00:00.000Z",
      "version": "PPSA08560",
      "category": "game",
      "posterUrl": "https://img.pspkg.com/ps5/image/Split%20Fiction-1.webp",
      "originalPosterUrl": "https://img.pspkg.com/ps5/image/Split%20Fiction-1.webp",
      "description": "Region: USA\nSize: 75GB\nDeveloper: Hazelight Studios\n...",
      "downloadSource": "https://pspkg.com/ps5/sf-7521.html",
      "downloadLinks": [
        { "name": "PSPKG — Split Fiction (75GB)", "url": "https://pspkg.com/ps5/download-sf-7521.html" }
      ]
    }
  ]
}
```

The only fields the app actually leans on are `titleId`, `title`, `category`,
`posterUrl`, `downloadSource` and `downloadLinks[]` — the rest is presentation.

## How the scraping works

1. **Enumerate** — `/ps5/ps5-games-list` returns every game in one page
   (~1,235 entries: slug, title, date).
2. **Cards** — the storefront grid (`/ps5/?page=N`, 30 cards/page, ~62 pages)
   adds cover art, download counts and ratings, and doubles as fallback
   enumeration if the list page changes.
3. **Detail pages (enrichment)** — one request per game, parsed for the `PPSA`
   title ID, size, developer, publisher, genre, release date and blurb. This is
   the only slow/expensive part, so it is **incremental**: a page that gets
   Cloudflare-challenged is skipped and the package falls back to card data
   (`PSPKG<id>` synthetic title ID, cover + counts) instead of being lost.
   Cached pages are reused on the next run, so enrichment creeps forward every
   pass until the whole catalog is rich.
4. **Normalize** — fields folded into the Pegasus package shape; entries that
   share a `titleId` get their links merged.
5. **Write** — a single `catalogs/pspkg-ps5.json`.

Two tiers, always a complete catalog:

| run | requests | time | what you get |
|---|---|---|---|
| `--no-enrich` | 1 + ~62 | ~5 min | every game, covers, counts, download links |
| default | 1 + 62 + up to 1,235 | hours, resumable | same + PPSA IDs, sizes, genres, blurbs |

The full detail pass is intentionally polite (5 s between requests). Cloudflare
on pspkg will challenge a burst; when it does, the script pauses, then keeps
the light packages for any page it couldn't read. Re-run later — only the
still-missing pages are fetched.

### About the download links

pspkg's actual mirror links sit behind a Cloudflare Turnstile check on
`/ps5/download-*.html`. That page is also `Disallow`ed in their `robots.txt`,
so the scraper **does not fetch or try to bypass it**. Instead each package
links the game's provider page, which is exactly what Pegasus DL+ is built for
— its built-in browser opens the page, you clear the check once, and the app
**captures the download** into the queue.

If you want real direct links baked into the file, capture them yourself in a
browser and pass them in:

```json
{
  "PPSA08560": [
    { "name": "USA Base — Mirror 1", "url": "https://..." }
  ]
}
```

```bash
python3 pspkg2pegasus.py --links-file captured.json
```

They are merged into the matching `titleId` and de-duplicated by URL.

## Usage

Standard library only — no `pip install`.

```bash
# full build: listing + cards + all detail pages (~3-4 h at the default 5 s
# delay, resumable — Ctrl-C any time and re-run to continue)
python3 pspkg2pegasus.py

# fast complete catalog, listing data only (~5 min)
python3 pspkg2pegasus.py --no-enrich

# quick smoke test
python3 pspkg2pegasus.py --limit 25 --out catalogs/sample.json

# be extra gentle
python3 pspkg2pegasus.py --delay 8 --cooldown 900

# rebuild from cache only, no network
python3 pspkg2pegasus.py --offline

# reuse a browser session if you have one (Netscape cookies.txt)
python3 pspkg2pegasus.py --cookie-file cookies.txt

# throw away the cache and re-scrape everything
python3 pspkg2pegasus.py --refresh
```

| flag | meaning |
|---|---|
| `--out` | output path (default `catalogs/pspkg-ps5.json`) |
| `--name` | catalog name shown in the app |
| `--limit N` | only first N games (testing) |
| `--no-enrich` | skip detail pages (fast, card data only) |
| `--no-cards` | skip storefront pages (no covers unless detail pages cached) |
| `--delay S` | seconds between requests (default 5.0) |
| `--cooldown S` | pause on a Cloudflare challenge (default 600, `0` disables) |
| `--retries N` | retries per URL |
| `--page-attempts N` | attempts per detail page before skipping it |
| `--max-fail-streak N` | network-failure streak that ends enrichment (default 4) |
| `--marker-ttl D` | days before a blocked detail page is retried (default 1) |
| `--time-budget M` | minutes of detail enrichment before remaining games use card data |
| `--max-challenge-streak N` | stop enriching after N Cloudflare challenges in a row (default 3) |
| `--transport` | `auto` (prefers curl), `curl`, or `urllib` — curl's TLS |
| | fingerprint passes Cloudflare where Python's gets challenged |
| `--refresh` | ignore the on-disk HTML cache and blocked markers |
| `--offline` | rebuild from `cache/` only, no network at all |
| `--checkpoint N` | write `.partial` file every N games |
| `--cookie-file` | Netscape `cookies.txt` for a warmed session |
| `--links-file` | JSON of user-captured direct links |
| `--ignore-robots` | skip robots.txt checks (your call) |

Every page is cached under `cache/`, so an interrupted or rate-limited run
resumes without re-hitting the site. A detail page that gets challenged is
remembered as `cache/<slug>.html.403` and retried after `--marker-ttl` days
(default 1) or on `--refresh`. The output is still complete either way — those
games just stay on card data until a later run enriches them.

### If you start seeing 403s

pspkg sits behind Cloudflare. A fast client gets a `Just a moment...` page
instead of HTML, and hammering it extends the penalty (usually a few minutes).
The script pauses for `--cooldown` seconds on the first challenge and, if it
keeps happening, stops enrichment and still writes a complete catalog from the
card data. If that happens: wait five or ten minutes, then re-run — cached
pages are skipped, so you lose nothing. Running it from your own connection (or
a GitHub Action with the cache step in `.github/workflows/refresh-catalog.yml`)
is much smoother than from a shared IP.

## Tests

```bash
python3 selftest.py
```

Runs the parsers against saved fixtures in `tests/fixtures/` (a games-list
page, a page with a `PPSA` ID, and one without) and validates the emitted
package schema. No network needed.

## Using your pspkg account (session cookies + captured links)

There are two different gates on pspkg, and a login only helps with one:

1. **Bot / rate check on catalog pages** (`Just a moment...` 403s). A logged-in
   browser session carries a `cf_clearance` cookie, so requests look like you.
   Export your cookies and hand them to the scraper:

   ```bash
   # browser extension: "Get cookies.txt LOCALLY" (Chrome/Firefox) -> export pspkg.com
   python3 pspkg2pegasus.py --cookie-file cookies.txt --delay 8 --cooldown 300
   ```

   `cookies.txt` is git-ignored; it dies when the browser session does
   (usually 30 min - hours), so export fresh when you need it.

2. **Turnstile check on `/ps5/download-*.html`** (the mirror links). This is a
   one-time JS token validated server-side per page — website cookies alone do
   not unlock it, logged in or not, and the scraper does not try to bypass it.
   Pass it once in your browser and save the links instead:

   - Open a game's download page while logged in, complete the check, and let
     the links appear.
   - In DevTools console on that page, run:

     ```js
     (() => {
       const slug = location.pathname.match(/download-(.+?)\.html$/)?.[1];
       const out = {};
       out['slug:' + slug] = [...document.querySelectorAll('.dpx-edition')]
         .flatMap(ed => {
           const name = ed.querySelector('.dpx-edition-title')?.innerText.trim() || 'Link';
           return [...ed.querySelectorAll('a[href^="http"]')]
             .filter(a => !a.href.includes('pspkg.com'))
             .map(a => ({ name, url: a.href }));
         });
       console.log(JSON.stringify(out, null, 2));  // copy this
     })();
     ```

   - Save the output (merge several games into one object) as `captured.json`:

     ```json
     {
       "PPSA08560":               [{"name": "USA 14.xx Base — Mirror 1", "url": "https://..."}],
       "slug:sf-7521":            [{"name": "Overrides / matches by pspkg slug", "url": "https://..."}],
       "id:7521":                 [{"name": "Or by pspkg numeric id", "url": "https://..."}]
     }
     ```

   - Patch the existing catalog in place, no scraping needed:

     ```bash
     python3 pspkg2pegasus.py --merge-only --links-file captured.json
     ```

     Keys may be a `PPSA…` titleId, `slug:<pspkg-slug>`, or `id:<pspkg-id>` —
     the slug/id forms work even before detail enrichment, when the catalog
     still has synthetic `PSPKG<id>` IDs. Links are de-duplicated by URL.

Note: Pegasus DL+ itself already does the browser-capture flow — open the
provider page in its built-in browser, clear the check once, and the app
captures the download into the queue. `captured.json` is for when you want the
links baked into the hosted catalog file.

## Hosting the catalog

Pegasus fetches catalogs over HTTPS, so drop the JSON anywhere public:

- **GitHub raw** — this repo already hosts it:
  `https://raw.githubusercontent.com/Rakeen70210/pspkg-catalog/main/catalogs/pspkg-ps5.json`
- **Gist** — raw URL of the file
- **Cloudflare Pages / Netlify / S3** — any static host

Then add it in the app: **Sources → Add source → paste URL**, or ship it as a
default source by adding an entry to `catalogs/default-sources.json` in the
Pegasus repo:

```json
{
  "id": "pspkg",
  "name": "PSPKG PS5",
  "description": "PS5 games and editions indexed from pspkg.com",
  "url": "https://raw.githubusercontent.com/Rakeen70210/pspkg-catalog/main/catalogs/pspkg-ps5.json",
  "defaultEnabled": true
}
```

## Keeping it fresh

`pspkg.com` adds several games a day. A scheduled GitHub Action re-runs the
scraper and commits the diff — see `.github/workflows/refresh-catalog.yml`.
Run it daily (or every 6 h) and the catalog stays current without you touching
anything.

## Notes

- The scraper honors `robots.txt` by default: listing and detail pages are
  allowed, `/*/download-` pages are not fetched.
- pspkg's `Content-Signal` says `ai-train=no, use=reference` — this tool
  indexes public metadata for a personal downloader, nothing else.
- Entries with no `PPSA` on the page (unreleased titles) get a synthetic
  `PSPKG<id>` title ID so they still browse; they resolve to a real ID once
  pspkg publishes the package.
- Fields the site doesn't expose (e.g. per-edition sizes) are omitted rather
  than invented.
