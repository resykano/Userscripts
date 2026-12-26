#!/usr/bin/env python3
"""Check the external links of a userscript and optionally remove the dead ones.

    python tools/check_links.py JLibrary.js [--avid SSIS-001] [--runs 3] [--fix]

States: OK, MOVED (other host), BLOCKED (bot protection, cannot be judged), SUSPECT (check by hand),
FAILING (unreachable from here and from every Globalping region), DEAD (FAILING on --runs different days
in a row). Only DEAD search buttons are removed by --fix.

The failure history is kept in tools/link-state.json. To fix locally with the history of the GitHub Action:

    gh run download <run-id> -n link-state -D tools
"""
import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
PARKED = ("domain is for sale", "buy this domain", "domain has expired", "parked free", "sedoparking", "hugedomains")
GLOBALPING = "https://api.globalping.io/v1/measurements"
COUNTRIES = ("DE", "US", "JP", "GB", "SG", "BR")
# lines containing match patterns instead of links
IGNORED_LINES = re.compile(r"^\s*(//|\*)|const urls\s*=")
BUTTON_CALL = re.compile(r"^[ \t]*(?:addSearchLinkAndOpenAllButton|addButton)\([\s\S]*?\);[ \t]*\r?\n", re.M)


def host(url):
    return (urlsplit(url).hostname or "").removeprefix("www.")


def extract(text, avid):
    found = {}
    for number, line in enumerate(text.splitlines(), 1):
        if IGNORED_LINES.search(line):
            continue
        for url in re.findall(r"""["'`](https?://[^"'`\s]+)""", line):
            url = re.sub(r"\$\{(avid|searchTerm)[^}]*\}", avid, url)
            if "${" in url or "\\" in url or host(url) in ("w3.org", "challenges.cloudflare.com"):
                continue
            # prefix links get the cast name / AVID appended at runtime
            if url.endswith(("=", "/search/")):
                url += avid
            found.setdefault(url, number)
    return found


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en", "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, final, raw, headers = response.status, response.url, response.read(600_000), response.headers
    except urllib.error.HTTPError as error:
        status, final, raw, headers = error.code, error.url, error.read(600_000), error.headers
    if headers.get("Content-Encoding") == "gzip":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            pass
    return status, final, raw.decode("utf-8", "replace").lower()


def check(url):
    for attempt in (1, 2):
        try:
            status, final, text = fetch(url)
        except Exception as error:
            state, note = "SUSPECT", str(getattr(error, "reason", error))[:80]
        else:
            if status in (401, 403, 429) or (status == 503 and "cloudflare" in text):
                return "BLOCKED", f"HTTP {status}"
            if status >= 400:
                state, note = "SUSPECT", f"HTTP {status}"
            elif any(marker in text for marker in PARKED):
                return "SUSPECT", f"parked domain? {final}"
            elif host(final) != host(url):
                return "MOVED", final
            else:
                return "OK", f"HTTP {status}"
        if attempt == 1:
            time.sleep(5)
    return state, note


def api(url, data=None):
    request = urllib.request.Request(url, data=data and json.dumps(data).encode(), headers={"Content-Type": "application/json", "User-Agent": "userscript-link-check"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def globalping(url):
    """Return {country: HTTP status or None if unreachable}."""
    parts = urlsplit(url)
    request = {"path": parts.path or "/"}
    if parts.query:
        request["query"] = parts.query
    measurement = api(GLOBALPING, {
        "type": "http",
        "target": parts.hostname,
        "locations": [{"country": country} for country in COUNTRIES],
        "measurementOptions": {"protocol": parts.scheme.upper(), "request": request},
    })
    for _ in range(20):
        time.sleep(3)
        result = api(f"{GLOBALPING}/{measurement['id']}")
        if result["status"] != "in-progress":
            break
    return {r["probe"]["country"]: r["result"].get("statusCode") for r in result["results"]}


def confirm(url, note):
    """A suspect is only dead if no region gets an answer other than a server error."""
    try:
        regions = globalping(url)
    except Exception as error:
        return "SUSPECT", f"{note}; Globalping failed: {error}"
    summary = ", ".join(f"{country} {status or 'fail'}" for country, status in regions.items())
    gone = len(regions) >= 3 and all(status is None or status == 410 or status >= 500 for status in regions.values())
    return ("FAILING" if gone else "SUSPECT"), f"{note}; {summary}"


def apply_history(results, path, runs):
    """Turn unreachable links into DEAD only after they failed on enough different days in a row."""
    try:
        with open(path, encoding="utf-8") as file:
            history = json.load(file)
    except FileNotFoundError:
        history = {}
    today = datetime.date.today().isoformat()
    updated = {}
    for url, (state, note) in results.items():
        days = history.get(url, [])
        if state == "FAILING":
            days = sorted({*days, today})
            state = "DEAD" if len(days) >= runs else state
            results[url] = state, f"since {days[0]}, {len(days)}x; {note}"
        # without a second opinion the history is neither extended nor reset
        elif "Globalping failed" not in note:
            continue
        if days:
            updated[url] = days
    with open(path, "w", encoding="utf-8") as file:
        json.dump(updated, file, indent=2)


def remove_dead(text, dead_hosts):
    """Remove the button calls of dead hosts, then their @connect/@match lines if nothing else uses the host."""
    removed = set()

    def drop(match):
        for dead in dead_hosts:
            if re.search(rf"https?://(www\.)?{re.escape(dead)}[/\"'`?]", match[0]):
                removed.add(dead)
                return ""
        return match[0]

    text = BUTTON_CALL.sub(drop, text)
    for dead in removed:
        header = re.compile(rf"^// @(?:connect|match) +(?:\S+://)?(?:\*\.|www\.)?{re.escape(dead)}(?:/\S*)?[ \t]*\r?\n", re.M)
        if dead not in header.sub("", text):
            text = header.sub("", text)
    return text, removed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("script")
    parser.add_argument("--avid", default="SSIS-001")
    parser.add_argument("--runs", type=int, default=3, help="failed days in a row until a link counts as dead")
    parser.add_argument("--state", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "link-state.json"))
    parser.add_argument("--fix", action="store_true", help="remove the search buttons of dead sites")
    args = parser.parse_args()

    with open(args.script, encoding="utf-8", newline="") as file:
        text = file.read()
    links = extract(text, args.avid)
    with ThreadPoolExecutor(8) as pool:
        results = dict(zip(links, pool.map(check, links)))
    # one after the other to stay within the anonymous Globalping rate limit
    for url, (state, note) in results.items():
        if state == "SUSPECT" and "parked" not in note:
            results[url] = confirm(url, note)
    apply_history(results, args.state, args.runs)

    order = ("DEAD", "FAILING", "SUSPECT", "MOVED", "BLOCKED", "OK")
    rows = sorted(((state, links[url], url, note) for url, (state, note) in results.items()), key=lambda r: (order.index(r[0]), r[1]))
    for state, line, url, note in rows:
        print(f"{state:8} L{line:<5} {url}  [{note}]")
    counts = ", ".join(f"{sum(r[0] == state for r in rows)} {state}" for state in order)
    print(f"{len(rows)} links: {counts}")

    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(f"### {args.script}: {counts}\n\n| State | Line | Link | Detail |\n|---|---|---|---|\n")
            file.writelines(f"| {s} | {l} | {u.replace('|', '%7C')} | {n.replace('|', '/')} |\n" for s, l, u, n in rows if s != "OK")

    dead_hosts = {host(url) for state, _, url, _ in rows if state == "DEAD"}
    if args.fix and dead_hosts:
        text, removed = remove_dead(text, dead_hosts)
        with open(args.script, "w", encoding="utf-8", newline="") as file:
            file.write(text)
        print("removed:", ", ".join(sorted(removed)) or "nothing")
        if left := dead_hosts - removed:
            print("remove by hand:", ", ".join(sorted(left)))
    return 1 if dead_hosts and not args.fix else 0


if __name__ == "__main__":
    sys.exit(main())
