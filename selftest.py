#!/usr/bin/env python3
"""Offline self-test: parse saved pspkg fixtures and validate catalog shape.

    python3 selftest.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pspkg2pegasus as P  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "tests", "fixtures")
fails = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global fails
    if cond:
        print(f"  ok   {name}")
    else:
        fails += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    print("games-list fixture")
    blob = open(os.path.join(FIX, "games-list.html"), encoding="utf-8").read()
    entries = P.parse_list_page(blob)
    check("entries parsed", len(entries) > 1000, f"got {len(entries)}")
    check("first entry has path/title/date",
          bool(entries[0]["path"] and entries[0]["title"] and entries[0]["date"]),
          str(entries[0]))

    print("detail fixture — Split Fiction (has PPSA)")
    blob = open(os.path.join(FIX, "sf-7521.html"), encoding="utf-8").read()
    pkg = P.parse_detail(blob, {"path": "/ps5/sf-7521.html", "title": "", "date": "2026/04/12", "id": "7521"})
    check("title", pkg and pkg["title"] == "Split Fiction", pkg and pkg["title"])
    check("titleId", pkg and pkg["titleId"] == "PPSA08560", pkg and pkg["titleId"])
    check("size in description", pkg and "Size: 75GB" in pkg["description"])
    check("poster absolute", pkg and pkg["posterUrl"].startswith("https://img.pspkg.com/"))
    check("downloadSource", pkg and pkg["downloadSource"].endswith("/ps5/sf-7521.html"))
    check("download link present", pkg and pkg["downloadLinks"][0]["url"].endswith("download-sf-7521.html"))
    check("createdAt ISO", pkg and pkg["createdAt"] == "2026-04-12T00:00:00.000Z", pkg and pkg["createdAt"])

    print("detail fixture — GTA VI (no PPSA yet)")
    blob = open(os.path.join(FIX, "gtavig6-14552.html"), encoding="utf-8").read()
    pkg2 = P.parse_detail(blob, {"path": "/ps5/gtavig6-14552.html", "title": "", "date": "", "id": "14552"})
    check("synthetic titleId", pkg2 and pkg2["titleId"] == "PSPKG14552", pkg2 and pkg2["titleId"])
    check("title", pkg2 and pkg2["title"].startswith("Grand Theft Auto VI"), pkg2 and pkg2["title"])
    check("createdAt from blurb release date", pkg2 and pkg2["createdAt"].startswith("2026-11-19"),
          pkg2 and pkg2["createdAt"])

    print("schema validation")
    for p in (pkg, pkg2):
        for key in ("titleId", "title", "createdAt", "category", "posterUrl",
                    "originalPosterUrl", "description", "downloadSource", "downloadLinks"):
            check(f"{p['title'][:20]}: {key}", key in p)
        check("links are {name,url}",
              all(set(l) == {"name", "url"} and l["url"].startswith("http") for l in p["downloadLinks"]))

    print("captured-link merge (slug keys, pre-enrichment)")
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"slug:sf-7521": [{"name": "Mirror", "url": "https://mirror.example/a"}],
                   "PPSA08560": [{"name": "Dup", "url": "https://mirror.example/a"},
                                 {"name": "Mirror 2", "url": "https://mirror.example/b"}]}, fh)
        tmp = fh.name
    test_pkg = dict(pkg, downloadLinks=list(pkg["downloadLinks"]))
    added = P.merge_links([test_pkg], tmp)
    os.unlink(tmp)
    check("merged 2 unique links (dedup by url)", added == 2 and len(test_pkg["downloadLinks"]) == 3,
          f"added={added} links={len(test_pkg['downloadLinks'])}")

    print("duplicate merge")
    merged, dropped = P.merge_duplicates([dict(pkg, downloadLinks=list(pkg["downloadLinks"])),
                                          dict(pkg, downloadLinks=[{"name": "x", "url": "https://x"}])])
    check("merged to one", len(merged) == 1 and dropped == 1)
    check("links combined", len(merged[0]["downloadLinks"]) == 2)

    print(f"\n{'PASS' if not fails else f'{fails} FAILURE(S)'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
