"""Gold Digger — products and services, from live expert-curated lists.

No registry lists "payment processors" or "CRMs", so the other sources in catalog.py miss
the thing people ask for first. Practitioners do maintain categorised lists of them on
GitHub. This module reads those lists live, merges the same product across lists, and
measures how established each one is with signals nobody can fake cheaply:

  lists       how many independent lists name it
  replaces_it how many open-source projects define themselves as an alternative to it
  site_rank   popularity bucket of its website in Chrome usage data (CrUX, lower = bigger)
  stars       GitHub stars, when it is open source

Broad lists are fixed below. For anything else (a niche, a country, a game engine),
`niche_lists` finds the lists for that topic at query time.
"""

from __future__ import annotations

import gzip
import json
import math
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from net import cache_get, cache_put, fetch_bytes, fetch_json, github_headers, qs, warn

DAY = 24 * 3600
RAW = "https://raw.githubusercontent.com/{repo}/HEAD/{path}"
BROAD_LISTS = (
    "agamm/awesome-developer-first",
    "ripienaar/free-for-dev",
    "awesome-selfhosted/awesome-selfhosted",
    "RunaCapital/awesome-oss-alternatives",
    "btw-so/open-source-alternatives",
    "Ibexoft/awesome-startup-tools-list",
    "mahseema/awesome-ai-tools",
    "steven2358/awesome-generative-ai",
)
CRUX = "https://raw.githubusercontent.com/zakird/crux-top-lists/main/data/global/current.csv.gz"

STOP = {"a", "an", "and", "the", "for", "of", "to", "in", "on", "with", "or", "your", "my", "best", "using", "from", "by"}
# Words that say "a piece of software" without saying which kind.
WEAK = {"api", "tool", "platform", "app", "software", "service", "system", "online", "managed", "manag", "code",
        "open", "source", "free", "ai", "web", "cloud", "saas", "solution", "agent", "skill", "data", "user", "builder", "engine"}
# Links to posts and videos about a thing, not the thing.
CONTENT_HOSTS = {"x.com", "twitter.com", "youtube.com", "youtu.be", "medium.com", "reddit.com", "linkedin.com", "dev.to",
                 "news.ycombinator.com", "substack.com", "arxiv.org", "wikipedia.org", "en.wikipedia.org"}
NOT_PRODUCTS = re.compile(r"\b(awesome|tutorial|course|cheat ?sheet|papers?|interview|roadmap|examples?|demo|boilerplate|"
                          r"starter|curated|collection of|resources)\b", re.I)


# ---------------------------------------------------------------------------
# Text matching
# ---------------------------------------------------------------------------

def stem(word: str) -> str:
    """Just enough stemming that payment/payments, scraper/scraping, host/hosting agree."""
    for suffix in ("ations", "ation", "ators", "ator", "ings", "ing", "ments", "ment", "ers", "er", "ies", "es", "ed", "s", "e", "y"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def tokens(text: str) -> set[str]:
    text = re.sub(r"\be-(?=\w)", "e", text.lower())  # e-commerce = ecommerce
    return {stem(w) for w in re.split(r"[^a-z0-9]+", text) if len(w) > 1 and w not in STOP}


def relevance(query: str, strong: str, weak: str = "") -> float:
    """0..1: how much of the query's meaning appears. `strong` (category, name) counts fully,
    `weak` (description) at 80%. Generic words alone never make a match."""
    want = tokens(query)
    core = want - {stem(w) for w in WEAK} or want
    in_strong, in_weak = tokens(strong), tokens(weak)
    def got(words: set[str]) -> float:
        return sum(1.0 if w in in_strong else 0.8 if w in in_weak else 0.0 for w in words) / len(words)
    score = got(core)
    # A generic word still narrows the meaning: "app hosting" is not file hosting.
    return score if core == want else 0.7 * score + 0.3 * got(want - core) if score else 0.0


# ---------------------------------------------------------------------------
# Reading lists
# ---------------------------------------------------------------------------

_LINK = re.compile(r"\[([^\]\[]{2,60})\]\((https?://[^)\s]+)\)")
_PLAIN = re.compile(r"^\s*[-*]\s+([^\[\]]{2,50}?)\s+-\s+(https?://\S+)")


def clean_name(name: str) -> str:
    """'heygen-com/hyperframes' -> 'hyperframes', 'figma.com' -> 'figma', 'bulwarkid: x' -> 'x'."""
    name = re.sub(r"^[\w.-]+/(?=[\w.-]+$)", "", name.strip(" *`"))
    name = re.sub(r"^[\w .-]+: (?=\S)", "", name)
    return re.sub(r"\.(com|io|dev|ai|org|net|app|co)$", "", name, flags=re.I)


def brand(name: str) -> str:
    name = re.sub(r"\(.*?\)", "", clean_name(name).lower())
    name = re.sub(r"\b(github|demo|samples|open[ -]?source|self[ -]?hosted|on)\b", "", name)
    name = re.sub(r"\b(api|crm|cms|inc|io|com|platform|app|the|ai|hq|cloud|sdk)\b", "", name) or name
    return re.sub(r"[^a-z0-9]+", "", name) or re.sub(r"[^a-z0-9]+", "", name.lower())


def host(url: str) -> str:
    return urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")


def site_label(url: str) -> str:
    """https://docs.stripe.com/x -> 'stripe'."""
    parts = host(url).split(".")
    return parts[-2] if len(parts) > 1 else parts[0]


# Companies whose products are separate decisions: Google Drive is not Google Pay.
CONGLOMERATES = {"google", "amazon", "microsoft", "azure", "apple", "facebook", "meta", "github", "cloudflare", "adobe", "zoho", "atlassian"}


def product_key(name: str, url: str) -> str:
    """'Stripe', 'Stripe Payments' and 'Stripe Checkout' are one decision."""
    label = site_label(url)
    return label if len(label) > 2 and label not in CONGLOMERATES and label in brand(name) else brand(name)


def _github_path(url: str) -> str | None:
    m = re.match(r"https?://github\.com/([\w.-]+/[\w.-]+)", url)
    return m.group(1).removesuffix(".git") if m else None


def parse_list(markdown: str, repo: str) -> list[dict]:
    markdown = re.sub(r"\[?!\[[^\]]*\]\([^)]*\)(\]\([^)]*\))?", "", markdown)  # badges
    headings: dict[int, str] = {}
    entries = []
    for line in markdown.splitlines():
        h = re.match(r"^(#{1,5})\s+(.*)", line)
        if h:
            level = len(h.group(1))
            headings = {k: v for k, v in headings.items() if k < level}
            if level > 1:
                headings[level] = re.sub(r"[^\w\s&/()+-]", "", h.group(2)).strip()
            continue
        category = " / ".join(headings.values())
        if re.search(r"contribut|table of contents|^contents|licen[sc]e|sponsor", category, re.I):
            continue
        if line.count("|") >= 3:
            cells = [c for c in line.strip().strip("|").split("|")]
            links = [_LINK.findall(c) for c in cells]
            if not any(links):
                continue
            main = next(i for i, l in enumerate(links) if l)
            name, url = links[main][0]
            lead = cells[0].strip() if main > 0 else ""
            urls = [u for l in links for _, u in l]
            entries.append({"name": name, "url": next((u for u in urls if host(u) != "github.com"), url) if main == 0 else url,
                            "repo": next((_github_path(u) for u in urls + re.findall(r"https?://github\.com/[\w./-]+", line) if _github_path(u)), None),
                            "category": " / ".join(x for x in (lead, category) if x),
                            "description": next((c.strip() for c in cells[main + 1:] if len(c.strip()) > 8 and "http" not in c), ""),
                            "list": repo})
            # "Alternative to" column: the incumbents, named by their own challengers.
            for inc_name, inc_url in links[-1] if main != len(links) - 1 else []:
                if _github_path(inc_url) is None and brand(inc_name) != brand(name) and lead:
                    entries.append({"name": inc_name, "url": inc_url, "repo": None, "category": lead,
                                    "description": "", "list": repo, "incumbent": True})
            continue
        if not re.match(r"^\s*[-*+]\s", line):
            continue
        m = _LINK.search(line)
        if m:
            name, url = m.groups()
            rest = line[m.end():]
        elif p := _PLAIN.match(line):
            name, url = p.groups()
            rest = ""
        else:
            continue
        repo_path = _github_path(url) or next((_github_path(u) for _, u in _LINK.findall(rest) if _github_path(u)), None)
        entries.append({"name": name.strip(" *`"), "url": url, "repo": repo_path, "category": category,
                        "description": re.sub(r"\s+", " ", _LINK.sub(r"\1", rest)).strip(" -–—:*`")[:240], "list": repo})
    return entries


def read_list(repo: str) -> list[dict]:
    key = f"list2:{repo}"
    cached = cache_get(key, DAY)
    if cached is not None:
        return cached
    for path in ("README.md", "readme.md", "Readme.md"):
        try:
            entries = parse_list(fetch_bytes(RAW.format(repo=repo, path=path), timeout=15).decode("utf-8", "ignore"), repo)
            cache_put(key, entries)
            return entries
        except Exception as e:
            err = e
    warn(f"list {repo}: {err}", "products")
    return []


def niche_lists(query: str, limit: int = 2) -> list[tuple[str, bool]]:
    """Expert lists about this topic, and whether the topic is in the list's own name
    (awesome-roblox), in which case every entry is on topic."""
    params = qs({"q": f"awesome {query} in:name,description,topics", "sort": "stars", "per_page": 15})
    key = f"niche:{query}"
    data = cache_get(key, DAY)
    if data is None:
        data = fetch_json(f"https://api.github.com/search/repositories?{params}", github_headers())
        data = [{"repo": r["full_name"], "text": f"{r['full_name']} {r.get('description') or ''} {' '.join(r.get('topics', []))}",
                 "name": r["name"], "stars": r["stargazers_count"]} for r in data.get("items", [])]
        cache_put(key, data)
    good = [d for d in data if "awesome" in d["name"].lower() and d["stars"] >= 20
            and relevance(query, d["text"]) >= 0.75 and d["repo"] not in BROAD_LISTS
            and not re.search(r"paper|dataset", d["text"], re.I)]
    return [(d["repo"], relevance(query, d["name"]) >= 0.75) for d in good[:limit]]


# ---------------------------------------------------------------------------
# How established is it
# ---------------------------------------------------------------------------

_CRUX: dict[str, int] | None = None


def site_ranks() -> dict[str, int]:
    global _CRUX
    if _CRUX is None:
        _CRUX = cache_get("crux", 7 * DAY)
        if _CRUX is None:
            _CRUX = {}
            try:
                for line in gzip.decompress(fetch_bytes(CRUX, timeout=40)).decode().splitlines()[1:]:
                    origin, _, rank = line.rpartition(",")
                    h = host(origin)
                    _CRUX[h] = min(int(rank), _CRUX.get(h, 10**9))
                cache_put("crux", _CRUX)
            except Exception as e:
                warn(f"site popularity: {e}", "products")
    return _CRUX


_PROPER = r"[A-Z][\w.]*[\w](?: [A-Z][\w.]*\w)?"
_ALT_TO = re.compile(rf"alternatives? (?:to|for) (?:the )?((?:{_PROPER}(?:\s*(?:,|/|&|and|or)\s*(?:and |or )?)?)+)")
_X_ALT = re.compile(rf"({_PROPER}(?:\s*[/,&]\s*{_PROPER})*) alternatives?\b")
_NOT_NAMES = {"Open", "Source", "OSS", "FOSS", "Free", "Modern", "Self", "Hosted", "SaaS", "An", "The", "A", "Simple", "Lightweight", "Open Source",
              "Open-Source", "Privacy", "AI", "Best", "Fast", "Great", "Popular", "Commercial", "Proprietary"}


def incumbents(text: str) -> list[str]:
    """Products a challenger defines itself against: 'open source alternative to HubSpot and
    Salesforce' names the two market leaders, which curated lists often leave out."""
    names = []
    for group in _ALT_TO.findall(text) + _X_ALT.findall(text):
        for n in re.split(r"\s*(?:,|/|&|\band\b|\bor\b)\s*", group):
            n = " ".join(w for w in n.strip(" .").split() if w not in _NOT_NAMES)
            if len(n) > 2:
                names.append(n)
    return list(dict.fromkeys(names))


def repo_stats(repos: list[str]) -> dict[str, dict]:
    """Stars and liveness for many repos in one GraphQL call. Needs a GitHub token."""
    out: dict[str, dict] = {}
    todo = []
    for r in dict.fromkeys(repos):
        hit = cache_get(f"gql:{r.lower()}", DAY)
        if hit is not None:
            out[r] = hit
        else:
            todo.append(r)
    headers = github_headers()
    if not todo or "Authorization" not in headers:
        return out
    for start in range(0, len(todo), 80):
        chunk = todo[start:start + 80]
        fields = "".join(
            f'r{i}: repository(owner: {json.dumps(r.split("/")[0])}, name: {json.dumps(r.split("/")[1])}) '
            "{ stargazerCount pushedAt createdAt isArchived description } " for i, r in enumerate(chunk))
        try:
            data = fetch_json("https://api.github.com/graphql", headers, timeout=25,
                              data=json.dumps({"query": "{" + fields + "}"}).encode()).get("data") or {}
        except Exception as e:
            warn(f"repo stats: {e}", "products")
            continue
        for i, r in enumerate(chunk):
            d = data.get(f"r{i}")
            if d:
                out[r] = {"stars": d["stargazerCount"], "pushed_at": d["pushedAt"][:10], "created_at": d["createdAt"][:10],
                          "archived": d["isArchived"], "description": d["description"] or ""}
                cache_put(f"gql:{r.lower()}", out[r])
    return out


def standing(site_rank: int | None, stars: int | None, lists: int, replaces_it: int) -> float:
    """0..1 — how established. Site usage and stars are alternatives (SaaS has no stars,
    libraries have no site), so take the better; agreement between lists adds on top."""
    # CrUX buckets: top 1,000 sites -> 1.0, top 50,000 -> 0.83, top 1,000,000 -> 0.7.
    site = 1.3 - 0.1 * math.log10(site_rank) if site_rank else 0.0
    star = min(1.0, math.log10(stars + 1) / 5) if stars else 0.0
    agree = min(1.0, (lists - 1) * 0.3 + replaces_it * 0.2)
    return min(1.0, 0.75 * min(1.0, max(site, star)) + 0.4 * agree)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def search_products(queries: list[str], limit: int = 12, extra: list[dict] | None = None) -> list[dict]:
    """Rank products for one need. `extra` are entries from other sources (a GitHub search)
    in the same shape as list entries, so a repository no list knows yet still competes."""
    with ThreadPoolExecutor(max_workers=10) as pool:
        broad = list(pool.map(read_list, BROAD_LISTS))
        def niche(q: str) -> list[tuple[str, dict, bool]]:
            try:
                return [(q, e, dedicated) for repo, dedicated in niche_lists(q) for e in read_list(repo)]
            except Exception as e:
                warn(f"niche lists '{q}': {e}", "products")
                return []
        # GitHub allows 30 searches a minute: the first phrasing finds the topic's lists.
        topical = [x for chunk in pool.map(niche, queries[:1]) for x in chunk]
        ranks = pool.submit(site_ranks).result()

    found: dict[str, dict] = {}
    def consider(e: dict, rel: float) -> None:
        if rel < 0.55 or NOT_PRODUCTS.search(e["name"]) or host(e["url"]) in CONTENT_HOSTS:
            return
        p = found.setdefault(product_key(e["name"], e["url"]), {"kind": "product", "name": clean_name(e["name"]), "url": e["url"], "repo": None,
                                                "category": e["category"], "description": "", "relevance": 0.0,
                                                "lists": set(), "replaces_it": 0})
        p["lists"].add(e["list"])
        p["replaces_it"] += bool(e.get("incumbent"))
        p["repo"] = p["repo"] or e["repo"]
        if host(p["url"]) == "github.com" and host(e["url"]) != "github.com":
            p["url"] = e["url"]
        if rel > p["relevance"]:
            p["relevance"], p["category"] = rel, e["category"]
        if len(clean_name(e["name"])) < len(p["name"]):
            p["name"] = clean_name(e["name"])
        if len(e["description"]) > len(p["description"]):
            p["description"] = e["description"]

    for e in (e for entries in broad for e in entries):
        consider(e, max(relevance(q, f"{e['category']} {e['name']}", e["description"]) for q in queries))
    for q, e, dedicated in topical:
        consider(e, max(0.6 if dedicated else 0.0, relevance(q, f"{e['category']} {e['name']}", e["description"])))

    for e in extra or []:
        consider(e, max(relevance(q, f"{e['name']} {e['category']}", e["description"]) for q in queries))

    # Market leaders, from the challengers that are already relevant. A name only counts
    # when some list links it or a popular site exists at that name; never a guessed URL.
    known = {brand(e["name"]): e["url"] for entries in broad for e in entries if host(e["url"]) != "github.com"}
    for p in list(found.values()):
        for name in incumbents(f"{p['description']} . {p['category']}"):
            b = brand(name)
            url = known.get(b) or next((f"https://{b}.{tld}" for tld in ("com", "io", "ai", "dev", "so") if f"{b}.{tld}" in ranks), None)
            if url and b != brand(p["name"]):
                consider({"name": name, "url": url, "repo": None, "category": p["category"], "description": "",
                          "list": f"named by {p['name']}", "incumbent": True}, p["relevance"] * 0.95)

    def site_rank(name: str, url: str) -> int | None:
        # A page deep inside a giant's site says nothing about that page's popularity.
        rank = ranks.get(host(url))
        label = site_label(url)
        deep = len(urllib.parse.urlparse(url).path.strip("/")) > 1 and not (len(label) > 2 and label in brand(name))
        return None if host(url) == "github.com" else max(rank, 500_000) if rank and deep else rank

    pool_ = sorted(found.values(), key=lambda p: -(p["relevance"] * (0.4 + standing(
        site_rank(p["name"], p["url"]), None, len(p["lists"]), p["replaces_it"]))))[:120]
    with_repo = sorted((p for p in found.values() if p["repo"]), key=lambda p: -p["relevance"])[:160]
    stats = repo_stats([p["repo"] for p in pool_ + with_repo if p["repo"]])

    out = []
    for p in {id(p): p for p in pool_ + with_repo}.values():
        s = stats.get(p["repo"] or "", {})
        if s.get("archived"):
            continue
        rank = site_rank(p["name"], p["url"])
        p.update({"site_rank": rank, "stars": s.get("stars"), "pushed_at": s.get("pushed_at"),
                  "description": p["description"] or s.get("description", ""),
                  "type": "open source" if p["repo"] else "service",
                  "lists": sum(not l.startswith("named by") for l in p["lists"]), "_agree": len(p["lists"]) - p["replaces_it"]})
        p["score"] = round(p["relevance"] * (0.25 + 0.75 * standing(rank, p["stars"], max(1, p.pop("_agree")), p["replaces_it"])), 3)
        out.append(p)
    out.sort(key=lambda p: -p["score"])
    # Lists sometimes link many sub-pages of one repository; keep its best entry.
    seen: set[str] = set()
    unique = [p for p in out if not (p["repo"] and (p["repo"].lower() in seen or seen.add(p["repo"].lower())))]
    return balanced(unique, limit)


def category_queries(queries: list[str], limit: int = 3) -> list[str]:
    """What section of the lists a sentence is about. 'managed postgres database in the EU'
    is about their Database sections; 'shopify alternative' about the ones Shopify is in."""
    generic = {stem(w) for w in WEAK} | {"other", "general", "misc", "model", "product", "brand", "small", "busines", "develop", "management", "manage"}
    lists_with: dict[str, set[str]] = {}   # heading word -> lists that use it
    of_brand: dict[str, dict[str, int]] = {}
    spelled: dict[str, str] = {}
    for repo in BROAD_LISTS:
        for e in read_list(repo):
            for raw in re.findall(r"[a-z0-9]+", e["category"].lower().replace("e-", "e")):
                spelled.setdefault(stem(raw), raw)
            for word in tokens(e["category"]) - generic:
                lists_with.setdefault(word, set()).add(repo)
                seen = of_brand.setdefault(brand(e["name"]), {})
                seen[word] = seen.get(word, 0) + 1
    votes: dict[str, float] = {}
    for q in queries:
        if m := re.match(r"(.+?) alternatives?$", q.strip(), re.I):
            for word, n in of_brand.get(brand(m.group(1)), {}).items():
                votes[word] = votes.get(word, 0) + min(n, 3) * 0.4
        for word in tokens(q):
            # One list's odd heading is not a category; several lists agreeing is.
            if len(lists_with.get(word, ())) > 1:
                votes[word] = votes.get(word, 0) + 1 + 0.2 * len(lists_with[word])
    best = sorted(votes, key=lambda w: -votes[w])[:limit]
    return [spelled.get(w, w) for w in best if votes[w] >= 0.5 * votes[best[0]]]


def balanced(ranked: list[dict], limit: int, head: int = 6) -> list[dict]:
    """Best first, but with at least two of each way to buy in the head: run it yourself or
    pay someone to. Stars alone would otherwise fill the page with self-hosted projects."""
    top = ranked[:head]
    for kind in ("service", "open source"):
        missing = 2 - sum(p["type"] == kind for p in top)
        for p in [p for p in ranked[head:] if p["type"] == kind][:max(0, missing)]:
            top.remove(next(q for q in reversed(top) if q["type"] != kind))
            top.append(p)
    chosen = {id(p) for p in top}
    return (top + [p for p in ranked if id(p) not in chosen])[:limit]
