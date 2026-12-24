#!/usr/bin/env python3
"""Gold Digger — the facts a decision hangs on, read from the vendor's own live pages.

A shortlist says who is established. It does not say that embedding is only in the paid
licence, that the add-on you need costs $100 a month, or that the free plan sleeps. Those
facts flip decisions, and they are what a model remembers wrong. This reads them.

  facts.py --product supabase.com --product neon.com --ask "eu region|backups|dpa"
  facts.py --product docuseal.com=docusealco/docuseal --ask "embedding|api"     # site=owner/repo

Per product:
  pricing   the priced and limited lines of its pricing page, verbatim, in page order
  asks      for each thing asked, the passages that mention it, with the page they are on
  warnings  shutdown, deprecation or migration notices
  repo      licence, paid-edition folders, last release, activity, install commands
  unread    pages that could not be read: unknown, not "no"
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from net import cache_get, cache_put, fetch_bytes, fetch_json, github_headers, github_repo
from products import host, tokens

TTL = 12 * 3600
PRICE = re.compile(r"[$€£]\s?\d|\d\s?(?:€|EUR\b|USD\b)")
LIMIT = re.compile(r"\b\d[\d.,]*\s?(?:k|m|gb|mb|tb|million|users?|seats?|emails?|requests?|credits?|minutes?|hours?|days?|projects?|"
                   r"events?|runs?|images?|connections?|tenants?|submissions?|contacts?|members?|domains?|responses?)\b", re.I)
GATE = re.compile(r"add-?on|contact (?:us|sales)|per (?:seat|user|month|member)|/\s?(?:mo|month|user|seat)|billed|overage|minimum|then \$|"
                  r"not (?:included|available)|enterprise only|commercial (?:use|licen[sc]e|rights)|free (?:plan|tier|forever)", re.I)
WARNING = re.compile(r"\b(?:(?:is|are|was|were|has been|will be|been) (?:shut(?:ting)? down|discontinued|deprecated|sunset(?:ted)?|retired)|"
                     r"shutting down|end[- ]of[- ]life|no longer (?:available|accept\w*|maintained|supported)|in maintenance mode|"
                     r"(?:has|have) (?:joined|been acquired by))\b", re.I)
PRICING_LINK = re.compile(r"pricing|precios|/plans?\b|tarifas", re.I)


class Page:
    def __init__(self, url: str, raw: str):
        self.url = url
        self.links = [(urllib.parse.urljoin(url, html.unescape(h)), " ".join(re.sub(r"<[^>]+>", " ", t).split()))
                      for h, t in re.findall(r"<a\b[^>]*?href=[\"']([^\"'#]+)[^>]*>(.*?)</a>", raw, re.S | re.I)]
        self.lines = to_lines(raw)


def to_lines(raw: str) -> list[str]:
    """Visible text, one block per line. Icons that carry meaning keep their label."""
    raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    raw = re.sub(r"<(script|style|noscript|template)\b.*?</\1\s*>", " ", raw, flags=re.S | re.I)
    raw = re.sub(r"<svg\b([^>]*)>.*?</svg\s*>", lambda m: f" {_label(m.group(1))} ", raw, flags=re.S | re.I)
    raw = re.sub(r"<img\b([^>]*)>", " ", raw, flags=re.I)
    raw = re.sub(r"</?(?:span|b|i|strong|em|a|sup|sub|small|code|u|font)\b[^>]*>", " ", raw, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "\n", raw))
    lines: list[str] = []
    for l in (" ".join(x.split()) for x in text.split("\n")):
        if not l:
            continue
        # Designers split "$25 /month" over three elements; put a price back together.
        if lines and (re.fullmatch(r"[$€£]", lines[-1]) and l[0].isdigit()):
            lines[-1] += l
        elif lines and PRICE.search(lines[-1]) and len(lines[-1]) < 40 and re.match(r"(?:/|per\b|a month|monthly)", l, re.I) and len(l) < 40:
            lines[-1] += " " + l
        elif not lines or l != lines[-1]:
            lines.append(l)
    return lines


def _label(attrs: str) -> str:
    m = re.search(r"(?:aria-label|title)=[\"']([^\"']{2,30})[\"']", attrs)
    if m:
        return m.group(1)
    return "✓" if re.search(r"\bcheck", attrs, re.I) else "✗" if re.search(r"\b(?:lucide-x|cross|x-mark|minus)\b", attrs, re.I) else ""


def read(url: str) -> Page | None:
    key = f"page:{url}"
    raw = cache_get(key, TTL)
    if raw is None:
        # Some sites answer only with www, some only without.
        other = url.replace("://www.", "://") if "://www." in url else url.replace("://", "://www.")
        for u in (url, other):
            try:
                raw = fetch_bytes(u, {"Accept": "text/html,text/plain,*/*", "Accept-Language": "en"}, timeout=12)[:3_000_000].decode("utf-8", "ignore")
                break
            except Exception:
                continue
        if raw is None:
            return None
        cache_put(key, raw)
    return Page(url, raw)


def passages(lines: list[str], keep, before, after: int, budget: int) -> list[str]:
    """Runs of lines around every line `keep` accepts, in page order, without repeats."""
    wanted: set[int] = set()
    for i, line in enumerate(lines):
        if keep(line):
            back = before(line) if callable(before) else before
            wanted.update(range(max(0, i - back), min(len(lines), i + after + 1)))
    out, run, last, seen = [], [], None, set()
    def flush():
        text = " | ".join(run)
        if run and text not in seen:
            seen.add(text)
            out.append(text)
    for i in sorted(wanted):
        if last is not None and i != last + 1:
            flush()
            run = []
        run.append(lines[i][:260])
        last = i
    flush()
    used, kept = 0, []
    for t in out:
        if used >= budget:
            break
        kept.append(t[:budget - used])
        used += len(t)
    return kept


def ask_passages(lines: list[str], ask: str, budget: int) -> list[str]:
    """Passages about `ask`, the ones that carry a number, a price or a plan gate first:
    'SAML SSO: 3 connections' settles a decision, a menu entry called 'SSO' does not."""
    want = tokens(ask)
    words = [tokens(l) for l in lines]
    keep = {id(l) for i, l in enumerate(lines) if want <= words[i]}
    if not keep and len(want) > 1:  # "eu region" may be written "Regions: Frankfurt"
        rarest = min(want, key=lambda t: (sum(t in w for w in words) or 10**6, -len(t)))
        keep = {id(l) for i, l in enumerate(lines) if rarest in words[i]}
    found = passages(lines, lambda l: id(l) in keep, 1, 4, 6000)
    telling = lambda t: bool(PRICE.search(t)) * 2 + bool(GATE.search(t)) + bool(LIMIT.search(t)) + ("✓" in t or "✗" in t)
    out, used = [], 0
    for t in sorted(found, key=lambda t: -telling(t)):
        if used >= budget or (out and not telling(t)):
            break
        out.append(t[:350])
        used += len(out[-1])
    return out


def find_pages(site: str, home: Page | None, asks: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """The pricing page, and for each ask the vendor pages whose title names it."""
    root = f"https://{host(site)}"
    base = ".".join(host(site).split(".")[-2:])
    links = [(u, t) for u, t in (home.links if home else []) if host(u).endswith(base)]
    for index in (read(f"{root}/llms.txt"), read(f"{root}/docs/llms.txt")):
        for line in index.lines if index else []:
            for title, url in re.findall(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", line):
                if host(url).endswith(base):
                    links.append((url, f"{title} {line[-160:]}"))
    pricing = [u for u, t in links if PRICING_LINK.search(urllib.parse.urlparse(u).path)]
    pricing = sorted({re.sub(r"://www\.", "://", u.split("?")[0].rstrip("/")): u for u in pricing}, key=len)[:2] or [f"{root}/pricing"]
    topical = {}
    for a in asks:
        want = tokens(a)
        ranked = sorted({u.split("?")[0].rstrip("/") for u, t in links if want <= tokens(f"{t} {urllib.parse.urlparse(u).path}")},
                        key=lambda u: (bool(re.search(r"/(?:blog|learn|vs|compare|changelog|customers)/", u)), len(u)))
        topical[a] = [u for u in ranked if u not in pricing][:2]
    return pricing, topical


INSTALL = re.compile(r"^\s*(?:\$ )?((?:claude (?:mcp add|plugin)|/plugin |npx |uvx |pipx? install|uv tool install|npm (?:i|install) |docker (?:run|pull) |brew install ).*)")


def install_steps(readme: str) -> dict:
    """Install commands and the MCP client configuration, copied from the README."""
    commands = [m.group(1).strip()[:200] for l in readme.splitlines() if (m := INSTALL.match(l))]
    config = ""
    if (at := readme.find('"mcpServers"')) >= 0:
        depth = 0
        for i, ch in enumerate(readme[at:at + 3000]):
            depth += (ch == "{") - (ch == "}")
            if ch == "}" and depth == 0:
                config = readme[at:at + i + 1]
                break
    commands.sort(key=lambda c: not c.startswith(("claude", "/plugin")))
    return _slim({"commands": list(dict.fromkeys(commands))[:4], "mcp_config": " ".join(config.split())[:600]})


def repo_facts(repo: str, asks: list[str]) -> dict:
    facts = github_repo(repo)
    if not facts:
        return {"unread": f"https://github.com/{repo}"}
    out = {k: facts.get(k) for k in ("full_name", "stars", "license", "pushed_at", "archived")}
    key = f"repofacts:{repo}"
    extra = cache_get(key, TTL)
    if extra is None:
        extra = {}
        try:
            names = [(e["name"], e["type"]) for e in fetch_json(f"https://api.github.com/repos/{repo}/contents", github_headers())]
            extra["paid_edition_folders"] = [n for n, t in names if t == "dir" and n.lower() in ("ee", "enterprise", "pro", "commercial")]
            lic = next((n for n, t in names if re.match(r"licen[sc]e", n, re.I) and t == "file"), None)
            if lic:
                text = fetch_bytes(f"https://raw.githubusercontent.com/{repo}/HEAD/{lic}").decode("utf-8", "ignore")
                extra["license_file"] = " ".join(text.split())[:350]
            readme = next((n for n, t in names if n.lower().startswith("readme")), None)
            if readme:
                extra["readme"] = fetch_bytes(f"https://raw.githubusercontent.com/{repo}/HEAD/{readme}").decode("utf-8", "ignore")[:200_000]
        except Exception as e:
            extra["error"] = f"{type(e).__name__}: {e}"
        try:
            rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/latest", github_headers())
            extra["last_release"] = f"{rel['tag_name']} ({rel['published_at'][:10]})"
        except Exception:
            pass  # many repositories publish no releases
        cache_put(key, extra)
    readme = extra.pop("readme", "")
    # A standard licence says nothing beyond its name; a custom one is worth reading.
    if facts.get("license") not in (None, "NOASSERTION"):
        extra.pop("license_file", None)
    lines = [l for l in (" ".join(x.split()) for x in re.sub(r"<[^>]+>", " ", readme).splitlines()) if l]
    out.update(extra)
    out["install"] = install_steps(readme)
    out["warnings"] = passages(lines, WARNING.search, 0, 0, 300)
    out["asks"] = {a: hits for a in asks if (hits := ask_passages(lines, a, 400))}
    return out


def facts_for(site: str, repo: str | None, asks: list[str]) -> dict:
    url = site if "://" in site else f"https://{site}"
    if host(url) == "github.com":
        repo = repo or "/".join(urllib.parse.urlparse(url).path.strip("/").split("/")[:2])
        return _slim({"product": repo, "repo": repo_facts(repo, asks)})
    home = read(url)
    pricing, topical = find_pages(url, home, asks)
    urls = list(dict.fromkeys([*pricing, *(u for us in topical.values() for u in us)]))
    with ThreadPoolExecutor(8) as pool:
        repo_job = pool.submit(repo_facts, repo, asks) if repo else None
        pages = {u: p for u, p in zip(urls, pool.map(read, urls))}
    # Under 400 characters is a shell that JavaScript fills in: nothing was read.
    readable = lambda p: p is not None and sum(map(len, p.lines)) > 400
    unread = [u for u, p in {url: home, **pages}.items() if not readable(p)]
    out = {"product": host(url), "pricing": {}, "asks": {}, "unread": unread}
    for u in pricing:
        p = pages[u]
        if readable(p):
            text = passages(p.lines, lambda l: bool(PRICE.search(l) or LIMIT.search(l) or GATE.search(l)) and len(l) < 400,
                            lambda l: 3 if PRICE.search(l) else 1, 1, 4000)  # the plan's name sits above its price
            if any(PRICE.search(t) for t in text):
                out["pricing"][u] = text
    if not out["pricing"]:
        out["pricing"] = "no price found on: " + ", ".join(pricing)
    for a in asks:
        hits = []
        for u in [*topical[a], *pricing, url]:
            p = home if u == url else pages.get(u)
            if readable(p):
                got = ask_passages(p.lines, a, 700)
                if got:
                    hits.append({"page": u, "says": got})
            if len(hits) == 2:
                break
        out["asks"][a] = hits or "not mentioned on the pages read: unknown, not a no"
    out["warnings"] = [w for p in (home, *pages.values()) if readable(p) for w in passages(p.lines, WARNING.search, 0, 0, 250)][:4]
    if repo_job:
        out["repo"] = _slim(repo_job.result())
    return _slim(out)


def _slim(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", [], {}, False)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--product", action="append", required=True, help="site, site=owner/repo, or a GitHub URL. Repeatable")
    ap.add_argument("--ask", default="", help='what the decision hangs on, 1-2 words each: "saml sso|eu region"')
    a = ap.parse_args()
    asks = [x.strip() for x in a.ask.split("|") if x.strip()]
    specs = [(s, r or None) for s, _, r in (p.partition("=") for p in a.product)]
    def one(spec: tuple[str, str | None]) -> dict:
        try:
            return facts_for(*spec, asks)
        except Exception as e:
            return {"product": spec[0], "error": f"{type(e).__name__}: {e}"}
    with ThreadPoolExecutor(4) as pool:
        result = list(pool.map(one, specs))
    json.dump({"read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "products": result}, sys.stdout, indent=1, ensure_ascii=False)
    print()


if __name__ == "__main__":
    main()
