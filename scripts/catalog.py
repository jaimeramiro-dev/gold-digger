#!/usr/bin/env python3
"""Gold Digger — live catalog search. The portfolio's source of truth.

Every candidate Gold Digger recommends must come from a LIVE source queried in
the current session — never from the model's memory. This script is how.

  catalog.py search --need "Payments=payments api|subscription billing" [--need ...]
  catalog.py search -q "payments api" -q "subscription billing"     # one unnamed need
  catalog.py check --url <url> [--url <url> ...]   # verify a link found elsewhere (WebSearch, queue)

One ranked shortlist per need, mixing every kind of thing that could serve it:
  product  SaaS, services, software and repositories, from live expert lists and GitHub
           (products.py), each with the official skill, MCP server and Claude plugin it ships
  skill    skills.sh (the API behind Vercel's `npx skills find`) + its security audits
  mcp      Official MCP Registry, from a local mirror
  plugin   Anthropic's official Claude plugin marketplace
  model    OpenRouter's model catalogue with prices, when the need is an AI model
  new      Hacker News launches of the last year — things no list knows yet

Noise handling done here (mechanical; Claude does the judging):
  - an item must match what the need means, not share one generic word with it
  - skills: copies of the same skill are grouped and inflated install counts flagged
  - mcp: a server is official when its verified domain is the product's own domain
  - every result carries liveness and adoption numbers verbatim
Fail loud: a source that errors is reported in "errors", never as "no results".
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from products import brand, category_queries, host, relevance, repo_stats, search_products, site_ranks, standing, tokens
from net import (CACHE_DIR, cache_get, cache_put, fetch_bytes, fetch_json, github_headers, github_repo, qs, warn)

SKILLS_API = "https://skills.sh/api/search"
AUDIT_API = "https://add-skill.vercel.sh/audit"
MCP_REGISTRY = "https://registry.modelcontextprotocol.io/v0.1/servers"
CACHE_TTL = 6 * 3600
ALL_KINDS = ("products", "skills", "mcp", "plugins", "models", "hn")
PLUGIN_MARKETPLACE = "https://raw.githubusercontent.com/anthropics/claude-plugins-official/main/.claude-plugin/marketplace.json"
MODELS_API = "https://openrouter.ai/api/v1/models"
RISK_ORDER = ["safe", "low", "unknown", "medium", "high", "critical"]
_MCP_LOCK = threading.Lock()  # the registry times out under parallel searches — one at a time
_GH_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


def _cached(key: str, fn):
    hit = cache_get(key, CACHE_TTL)
    if hit is not None:
        return hit
    data = fn()
    cache_put(key, data)
    return data


# ---------------------------------------------------------------------------
# Skills (skills.sh)
# ---------------------------------------------------------------------------

def _audit(source: str, skill_ids: list[str]) -> dict:
    try:
        return fetch_json(f"{AUDIT_API}?{qs({'source': source, 'skills': ','.join(skill_ids)})}", timeout=6) or {}
    except Exception as e:
        warn(f"audit {source}: {e}")
        return {}


def _summarize_audit(per_auditor: dict | None) -> dict | None:
    if not per_auditor:
        return None
    risks = {name: a.get("risk", "unknown") for name, a in per_auditor.items()}
    worst = max(risks.values(), key=lambda r: RISK_ORDER.index(r) if r in RISK_ORDER else 2)
    return {"worst": worst, "by_auditor": risks}


def skills_lookup(query: str) -> list[dict]:
    return _cached(f"skills:{query}", lambda: fetch_json(f"{SKILLS_API}?{qs({'q': query, 'limit': 30})}")).get("skills", [])


def skill_description(row: dict) -> str:
    """The skill's own words (SKILL.md frontmatter). The search API returns only a name."""
    def load() -> str:
        files = fetch_json(f"https://skills.sh/api/download/{row['id']}", timeout=8).get("files", [])
        text = next((f["contents"] for f in files if f["path"].lower() == "skill.md"), "")
        m = re.search(r"^description:\s*(?:[>|]-?\s*\n)?(.*?)(?=^[\w-]+:|^---)", text, re.S | re.M)
        return " ".join(m.group(1).split()).strip("\"'")[:400] if m else ""
    try:
        return _cached(f"skilldesc:{row['id']}", load)
    except Exception:
        return ""


def search_skills(queries: list[str], limit: int, audit: bool = True) -> list[dict]:
    # Same skill name from several publishers: usually copies of one original, sometimes
    # unrelated skills with a generic name. Group them; pick the canonical below.
    groups: dict[str, list[dict]] = {}
    unverifiable = 0
    for q in queries:
        for r in skills_lookup(q):
            # A skill hosted on a throwaway domain has no history, owner or stars to check,
            # and several impersonate real vendors with ~90K "installs". Never recommendable.
            if not _GH_REPO.match(r.get("source", "")):
                unverifiable += 1
                continue
            g = groups.setdefault((r.get("skillId") or r.get("name", "")).lower(), [])
            if all(x["id"] != r["id"] for x in g):
                g.append(r)
    if unverifiable:
        warn(f"skills: ignored {unverifiable} results not hosted on GitHub (publisher can't be checked)", "catalog")

    facts = repo_stats([r["source"] for g in groups.values() for r in g])
    query_tokens = set().union(*(tokens(q) for q in queries))
    results = []
    for g in groups.values():
        def canon_key(r: dict) -> tuple:
            f = facts.get(r["source"]) or {}
            return (not (tokens(r.get("name", "")) | query_tokens) & tokens(r["source"].split("/")[0]),  # publisher IS the product
                    -(f.get("stars") or 0),                                                              # harder to fake than installs
                    f.get("created_at") or "9999")
        canon, *others = sorted(g, key=canon_key)
        f = facts.get(canon["source"]) or {}
        if f.get("archived"):
            continue
        flags = []
        for c in others:
            cf = facts.get(c["source"]) or {}
            if ((c.get("installs") or 0) > (canon.get("installs") or 0) and (cf.get("stars") or 0) < (f.get("stars") or 0)
                    and (cf.get("created_at") or "9999") > (f.get("created_at") or "")):
                flags.append(f"copy {c['source']} shows {c['installs']} installs, more than this original: counts look inflated")
        results.append({"kind": "skill", "name": canon.get("name"), "source": canon["source"], "url": f"https://skills.sh/{canon['id']}",
                        "installs": canon.get("installs"), "stars": f.get("stars"), "pushed_at": f.get("pushed_at"),
                        "install": f"npx skills add {canon['source']}@{canon.get('skillId') or canon.get('name')}",
                        "flags": flags[:2], "_row": canon})

    # Read the skill's own description for the plausible ones, then match on meaning.
    results.sort(key=lambda r: -max(relevance(q, r["name"], r["source"]) for q in queries) - standing(None, r["stars"], 1, 0))
    results = results[:max(16, limit * 4)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for r, desc in zip(results, pool.map(lambda r: skill_description(r["_row"]), results)):
            r["description"] = desc
            rel = max(relevance(q, r["name"], desc) for q in queries)
            r["score"] = round(rel * (0.25 + 0.75 * standing(None, r["stars"], 1, 0)), 3) if rel >= 0.6 else 0
    results = sorted((r for r in results if r["score"]), key=lambda r: -r["score"])[:limit]
    return _attach_audits(results) if audit else [{k: v for k, v in r.items() if k != "_row"} for r in results]


def _attach_audits(results: list[dict]) -> list[dict]:
    by_source: dict[str, list[dict]] = {}
    for r in results:
        by_source.setdefault(r["source"], []).append(r)
    skill_id = lambda r: r["_row"].get("skillId") or r["name"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        audits = dict(zip(by_source, pool.map(lambda s: _audit(s, [skill_id(r) for r in by_source[s]]), by_source)))
    for r in results:
        r["audit"] = _summarize_audit(audits.get(r["source"], {}).get(skill_id(r)))
        if r["audit"] and r["audit"]["worst"] in ("high", "critical"):
            r["flags"].append(f"security audit: {r['audit']['worst']} ({r['audit']['by_auditor']})")
            r["score"] = round(r["score"] * 0.6, 3)
        r.pop("_row")
    return sorted(results, key=lambda r: -r["score"])


# ---------------------------------------------------------------------------
# MCP servers (official registry, mirrored locally)
# ---------------------------------------------------------------------------

MCP_INDEX = CACHE_DIR / "mcp_index.json"
MCP_INDEX_TTL = 24 * 3600
_MCP_SERVERS: dict[str, dict] = {}  # this process's copy
MCP_REFRESH_BUDGET = 15  # seconds a search may spend catching up; the next one continues


def _compact_server(entry: dict) -> dict:
    srv = entry.get("server", {})
    meta = (entry.get("_meta") or {}).get("io.modelcontextprotocol.registry/official", {})
    return {
        "name": srv.get("name", ""),
        "title": srv.get("title") or "",
        "description": (srv.get("description") or "")[:400],
        "version": srv.get("version"),
        "updated_at": meta.get("updatedAt") or meta.get("publishedAt"),
        "hosted_remote": bool(srv.get("remotes")),
        "remote_url": next((r.get("url") for r in srv.get("remotes") or [] if r.get("url")), None),
        "packages": sorted({p.get("registryType", "") for p in srv.get("packages", []) or []} - {""}),
        "repository": (srv.get("repository") or {}).get("url", ""),
    }


def mcp_index(budget: float | None = MCP_REFRESH_BUDGET) -> dict[str, dict]:
    """Local mirror of the official MCP registry.

    The registry's own `search` times out under load and only matches names, so we mirror
    it. Pages are checkpointed: a search spends at most `budget` seconds catching up and
    uses what it has, and the next call resumes where this one stopped.
    """
    global _MCP_SERVERS
    with _MCP_LOCK:
        if _MCP_SERVERS and budget is not None:
            return _MCP_SERVERS
        try:
            index = json.loads(MCP_INDEX.read_text())
        except (OSError, json.JSONDecodeError):
            index = {"servers": {}}
        synced = index.get("synced_at")
        if synced and not index.get("cursor") and time.time() - datetime.fromisoformat(synced).timestamp() < MCP_INDEX_TTL:
            _MCP_SERVERS = index["servers"]
            return _MCP_SERVERS
        if not index.get("cursor"):
            index["target"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        started = time.time()
        try:
            while budget is None or time.time() - started < budget:
                params = {"version": "latest", "limit": 100, "updated_since": synced, "cursor": index.get("cursor")}
                data = fetch_json(f"{MCP_REGISTRY}?{qs(params)}", timeout=30)
                for e in data.get("servers", []):
                    s = _compact_server(e)
                    index["servers"][s["name"]] = s
                index["cursor"] = (data.get("metadata") or {}).get("nextCursor")
                if not index["cursor"]:
                    index["synced_at"] = index.pop("target")
                    break
        except Exception as e:
            if not index["servers"]:
                raise
            warn(f"MCP registry refresh stopped early, using the local copy: {e}", "catalog")
        if index.get("cursor"):
            warn(f"MCP index still catching up ({len(index['servers'])} servers so far); run `catalog.py sync-mcp` to finish", "catalog")
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        MCP_INDEX.write_text(json.dumps(index))
        _MCP_SERVERS = index["servers"]
        return _MCP_SERVERS


def _publisher_domain(server_name: str) -> str | None:
    """com.supabase/mcp -> supabase.com. The registry verified the publisher controls it."""
    ns = server_name.split("/")[0]
    return None if ns.startswith("io.github.") else ".".join(reversed(ns.split(".")))


def _mcp_entry(s: dict, official_for: str | None = None) -> dict:
    return {"kind": "mcp", "name": s["name"], "title": s["title"] or s["name"], "description": s["description"],
            "publisher": f"official: verified domain {official_for}" if official_for
            else "verified domain" if _publisher_domain(s["name"]) else "individual GitHub user",
            "url": s["repository"] or s.get("remote_url") or f"https://registry.modelcontextprotocol.io/?q={s['name']}",
            "repository": s["repository"], "remote_url": s.get("remote_url"), "updated_at": (s["updated_at"] or "")[:10]}


def mcp_install(name: str) -> str | None:
    """The command that adds this server to Claude Code, from its registry record."""
    try:
        srv = _cached(f"mcpsrv:{name}", lambda: fetch_json(f"{MCP_REGISTRY}/{urllib.parse.quote(name, safe='')}/versions/latest")).get("server", {})
    except Exception as e:
        warn(f"mcp install {name}: {e}", "catalog")
        return None
    short = re.sub(r"[^a-z0-9-]+", "-", (name.split("/")[0].split(".")[-1] if name.split("/")[-1].lower() in ("mcp", "server", "mcp-server") else name.split("/")[-1]).lower()).strip("-")
    for r in srv.get("remotes") or []:
        if not r.get("url") or "{" in r["url"]:
            continue
        transport = "sse" if r.get("type") == "sse" else "http"
        headers = "".join(f' --header "{h["name"]}: <your value>"' for h in r.get("headers") or [] if h.get("isRequired"))
        return f"claude mcp add --transport {transport} {short} {r['url']}{headers}"
    runner = {"npm": "npx -y", "pypi": "uvx"}
    for p in srv.get("packages") or []:
        if p.get("registryType") in runner and (p.get("transport") or {}).get("type", "stdio") == "stdio":
            env = "".join(f" -e {v['name']}=<your value>" for v in p.get("environmentVariables") or [] if v.get("isRequired"))
            return f"claude mcp add {short}{env} -- {runner[p['registryType']]} {p['identifier']}"
    return None


def search_mcp(queries: list[str], limit: int) -> list[dict]:
    ranks = site_ranks()
    stems = [tokens(q) for q in queries]
    hits = []
    for s in mcp_index().values():
        blob = f"{s['name']} {s['title']} {s['description']}".lower()
        if not any(any(t in blob for t in st) for st in stems):
            continue
        rel = max(relevance(q, f"{s['name'].split('/')[-1]} {s['title']}", s["description"]) for q in queries)
        if rel >= 0.6:
            hits.append((rel, s))
    gh = {s["name"]: m.group(1).removesuffix(".git") for _, s in hits
          if (m := re.match(r"https?://github\.com/([\w.-]+/[\w.-]+)", s["repository"]))}
    # Stars of a vendor's monorepo describe the vendor, which is what we want to know.
    facts = repo_stats(list(gh.values())[:400])
    results = []
    for rel, s in hits:
        f = facts.get(gh.get(s["name"], ""), {})
        domain = _publisher_domain(s["name"])
        level = standing(ranks.get(domain or ""), f.get("stars"), 1, 0)
        if f.get("archived") or level < 0.25:  # the registry is open to anyone: most entries have no users
            continue
        results.append({**_mcp_entry(s), "stars": f.get("stars"), "pushed_at": f.get("pushed_at"), "score": round(rel * (0.25 + 0.75 * level), 3)})
    # One repository often registers several servers; show it once.
    unique = {r["repository"] or r["name"]: r for r in sorted(results, key=lambda r: r["score"])}
    top = sorted(unique.values(), key=lambda r: -r["score"])[:limit]
    for r in top:
        r["install"] = mcp_install(r["name"])
    return top


# ---------------------------------------------------------------------------
# Claude plugins, AI models, GitHub repositories, Hacker News
# ---------------------------------------------------------------------------

def plugins() -> list[dict]:
    data = _cached("plugins", lambda: fetch_json(PLUGIN_MARKETPLACE))
    out = []
    for p in data.get("plugins", []):
        src = p.get("source")
        url = p.get("homepage") or (src.get("url") if isinstance(src, dict) else None) or "https://github.com/anthropics/claude-plugins-official"
        out.append({"kind": "plugin", "name": p["name"], "description": (p.get("description") or "")[:300], "url": url,
                    "category": p.get("category"), "publisher": (p.get("author") or {}).get("name"),
                    "install": f"/plugin install {p['name']}@claude-plugins-official"})
    return out


def search_plugins(queries: list[str], limit: int) -> list[dict]:
    hits = []
    for p in plugins():
        rel = max(relevance(q, p["name"], p["description"]) for q in queries)
        if rel >= 0.75:
            hits.append({**p, "score": round(rel * 0.7, 3)})  # reviewed by Anthropic: a solid, fixed standing
    return sorted(hits, key=lambda r: -r["score"])[:limit]


MODEL_NEEDS = (("video", re.compile(r"(generat|\bai\b|(text|image|photo).to|model).{0,20}video|video.{0,20}(generat|\bai\b|model)", re.I)),
               ("image", re.compile(r"(generat|\bai\b|text.to|edit|model).{0,30}(image|illustration|photo|logo)|(image|illustration|photo|logo).{0,30}(generat|\bai\b|model|edit)", re.I)),
               ("text", re.compile(r"\bllms?\b|language model|ai model|reasoning model|chat model|inference", re.I)))
# Starting from a picture needs a model that accepts one.
FROM_IMAGE = re.compile(r"edit|background|retouch|(image|photo).to|product photo", re.I)


def search_models(queries: list[str], limit: int) -> list[dict]:
    """Current AI models with live prices — the fastest-moving category, and the one where
    a model's own memory is most out of date. Newest release of each vendor first."""
    modality = next((m for m, rx in MODEL_NEEDS if any(rx.search(q) for q in queries)), None)
    if not modality:
        return []
    data = _cached(f"models:{modality}", lambda: fetch_json(f"{MODELS_API}?{qs({'output_modalities': modality})}"))["data"]
    from_image = modality != "text" and any(FROM_IMAGE.search(q) for q in queries)
    seen, out = set(), []
    for m in sorted(data, key=lambda m: -m.get("created", 0)):
        vendor = m["id"].split("/")[0].lstrip("~")
        inputs = (m.get("architecture") or {}).get("input_modalities") or []
        if ":" in m["id"] or m["id"].startswith("~") or vendor in seen or vendor == "openrouter" or (from_image and "image" not in inputs):
            continue
        seen.add(vendor)
        price = {k: f"${float(v) * 1e6:.4g}/M tokens" for k, v in m.get("pricing", {}).items()
                 if k in ("prompt", "completion", "image_output") and float(v or 0) > 0}
        if modality != "text" and "image_output" not in price:
            price.pop("completion", None)  # the text rate: not what a picture or a clip costs
        out.append({"kind": "model", "name": m["name"], "url": f"https://openrouter.ai/{m['id']}", "price": price,
                    "accepts": inputs,
                    "description": " ".join((m.get("description") or "").split())[:200], "context": m.get("context_length"),
                    "released": datetime.fromtimestamp(m["created"], timezone.utc).strftime("%Y-%m-%d"), "_vendor": vendor})
    ranks = site_ranks()
    known = lambda m: min((ranks[d] for d in (f"{m['_vendor']}.com", f"{m['_vendor']}.ai", f"{m['_vendor'].rstrip('i')}.ai") if d in ranks), default=10**7)
    out.sort(key=known)
    return [{k: v for k, v in m.items() if k != "_vendor"} for m in out[:limit]]


def search_repos(query: str, limit: int = 30) -> list[dict]:
    """GitHub repositories in the shape of list entries, so they compete with listed products."""
    year_ago = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")
    q = f'"{query}" in:name,description,topics archived:false pushed:>{year_ago}'
    data = _cached(f"repos:{query}:{year_ago[:7]}", lambda: fetch_json(
        f"https://api.github.com/search/repositories?{qs({'q': q, 'sort': 'stars', 'order': 'desc', 'per_page': limit})}", github_headers()))
    return [{"name": r["name"], "url": r.get("homepage") or r["html_url"], "repo": r["full_name"], "list": "github search",
             "category": " ".join(r.get("topics", [])), "description": (r.get("description") or "")[:240]}
            for r in data.get("items", [])]


def search_hn(queries: list[str], limit: int) -> list[dict]:
    """Launches of the last year people actually discussed."""
    since = int((datetime.now(timezone.utc) - timedelta(days=365)).timestamp())
    seen, out = set(), []
    for query in queries:
        hits = _cached(f"hn2:{query}", lambda: fetch_json("https://hn.algolia.com/api/v1/search?" + qs(
            {"query": query, "tags": "(show_hn,launch_hn)", "hitsPerPage": 20,
             "numericFilters": f"points>=40,created_at_i>{since}"})).get("hits", []))
        for h in hits:
            url = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
            if url not in seen and max(relevance(q, h["title"]) for q in queries) >= 0.6:
                seen.add(url)
                out.append({"kind": "new", "title": h["title"], "url": url, "points": h["points"], "comments": h["num_comments"],
                            "created_at": h["created_at"][:10], "discussion": f"https://news.ycombinator.com/item?id={h['objectID']}"})
    return sorted(out, key=lambda h: -h["points"])[:limit]


# ---------------------------------------------------------------------------
# One need in, one ranked shortlist out
# ---------------------------------------------------------------------------

def official_addons(products: list[dict]) -> None:
    """Attach what each product's own maker ships for agents: MCP server, skill, plugin.
    Ownership is checked by domain (MCP) or by publisher name (skill, plugin)."""
    by_domain: dict[str, list[dict]] = {}
    for s in mcp_index().values():
        d = _publisher_domain(s["name"])
        if d:
            by_domain.setdefault(d, []).append(s)
    by_plugin = {brand(p["name"]): p for p in plugins()}

    def owner_skill(p: dict) -> dict | None:
        b = brand(p["name"])
        owners = {b, f"{b}dev", f"{b}ai", f"{b}hq", f"{b}labs", f"{b}inc", f"{b}io", (p.get("repo") or "/").split("/")[0].lower().replace("-", "")}
        mine = [r for r in skills_lookup(p["name"]) if _GH_REPO.match(r["source"]) and r["source"].split("/")[0].lower().replace("-", "") in owners]
        best = max(mine, key=lambda r: r.get("installs") or 0, default=None)
        return best and {"install": f"npx skills add {best['source']}@{best['skillId']}", "installs": best["installs"], "url": f"https://skills.sh/{best['id']}"}

    with ThreadPoolExecutor(max_workers=8) as pool:
        def safe(p: dict) -> dict | None:
            try:
                return owner_skill(p)
            except Exception as e:
                warn(f"official skill of {p['name']}: {e}", "catalog")
                return None
        skills = list(pool.map(safe, products))
    for p, skill in zip(products, skills):
        domain = ".".join(host(p["url"]).split(".")[-2:])
        addons = {}
        servers = [] if domain in ("github.com", "github.io") else by_domain.get(domain, [])
        if servers:
            best = min(servers, key=lambda s: len(s["name"]))
            addons["mcp"] = {"install": mcp_install(best["name"]), "url": best["repository"] or best.get("remote_url"), "verified_domain": domain}
        if skill:
            addons["skill"] = skill
        plugin = by_plugin.get(brand(p["name"]))
        if plugin:
            addons["plugin"] = plugin["install"]
        if addons:
            p["official_addons"] = addons


def search_need(name: str, queries: list[str], kinds: list[str], limit: int, audit: bool) -> dict:
    errors: dict[str, str] = {}
    def guard(kind: str, fn, *args) -> list[dict]:
        if kind not in kinds:
            return []
        try:
            return fn(*args)
        except Exception as e:
            errors[kind] = f"{type(e).__name__}: {e}"
            warn(f"{kind} '{name}': {errors[kind]}", "catalog")
            return []

    def products() -> list[dict]:
        repos = [e for q in queries[:2] for e in guard("products", search_repos, q)]  # 30 GitHub searches/minute
        found = search_products(queries, limit, repos)
        if sum(p["relevance"] >= 0.75 for p in found) < 5:  # asked in a sentence, or by brand
            extra = [q for q in category_queries(queries) if q not in queries]
            if extra:
                warn(f"'{name}': few direct matches, also searched the categories {extra}", "catalog")
                have = {brand(p["name"]) for p in found}
                # An equal share each, or the category with the most famous names buries the others.
                for q in extra:
                    share = [p for p in search_products([q], limit) if brand(p["name"]) not in have][:limit // len(extra) + 1]
                    have |= {brand(p["name"]) for p in share}
                    found += share
                found = sorted(found, key=lambda p: -p["score"])[:limit]
        official_addons(found[:8])
        return found

    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {"products": pool.submit(guard, "products", products),
                "skills": pool.submit(guard, "skills", search_skills, queries, 3, audit),
                "mcp": pool.submit(guard, "mcp", search_mcp, queries, 3),
                "plugins": pool.submit(guard, "plugins", search_plugins, queries, 2),
                "models": pool.submit(guard, "models", search_models, queries, 6),
                "hn": pool.submit(guard, "hn", search_hn, queries, 3)}
        got = {k: f.result() for k, f in jobs.items()}

    # What a reader needs first: the product decision, then what plugs it into Claude.
    # A loosely related skill or server is noise next to a product's own official one.
    addons = sorted((r for r in got["skills"] + got["mcp"] + got["plugins"] if r["score"] >= 0.5), key=lambda r: -r["score"])
    models, products = got["models"], got["products"]
    first = 3 if models else 7
    ranked = models[:4] + products[:first] + addons[:3] + models[4:] + products[first:] + addons[3:] + got["hn"]
    return {"need": name, "queries": queries, "ranked": [_slim(r) for r in ranked], "errors": errors}


def _slim(item: dict) -> dict:
    """Every token here is read by the user's model: drop empty fields."""
    return {k: v for k, v in item.items() if v not in (None, "", [], {}) and k not in ("relevance",)}


def run_search(needs: dict[str, list[str]], kinds: list[str], limit: int, audit: bool) -> dict:
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda kv: search_need(kv[0], kv[1], kinds, limit, audit), needs.items()))
    return {"searched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "needs": results}


# ---------------------------------------------------------------------------
# check: verify a single link is live (for WebSearch finds and queue items)
# ---------------------------------------------------------------------------

def check_url(url: str) -> dict:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    try:
        if host == "github.com" and len(parts) >= 2:
            facts = github_repo(f"{parts[0]}/{parts[1]}")
            return {"url": url, "kind": "repo", "live": facts is not None, **(facts or {})}
        if host in ("npmjs.com", "www.npmjs.com") and len(parts) >= 2 and parts[0] == "package":
            name = "/".join(parts[1:3]) if parts[1].startswith("@") else parts[1]
            meta = fetch_json(f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}/latest")
            dl = fetch_json(f"https://api.npmjs.org/downloads/point/last-week/{name}")
            return {"url": url, "kind": "npm", "live": True, "name": name, "version": meta.get("version"),
                    "description": meta.get("description"), "weekly_downloads": dl.get("downloads")}
        if host == "skills.sh" and len(parts) >= 2:
            row = next((r for r in skills_lookup(parts[-1].replace("-", " ")) if r["id"] == "/".join(parts)), None)
            if not row:
                return {"url": url, "kind": "skill", "live": False, "error": "not found on skills.sh"}
            facts = github_repo(row["source"]) if _GH_REPO.match(row["source"]) else None
            audit = _summarize_audit(_audit(row["source"], [row["skillId"]]).get(row["skillId"]))
            return {"url": url, "kind": "skill", "live": True, "name": row["name"], "source": row["source"], "installs": row["installs"],
                    "description": skill_description(row), "stars": (facts or {}).get("stars"), "audit": audit,
                    "flags": [] if facts else ["not hosted on GitHub: the publisher cannot be checked"]}
        body = fetch_bytes(url, timeout=10)[:200_000].decode("utf-8", errors="ignore")
        title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
        desc = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)', body, re.I)
        return {"url": url, "kind": "page", "live": True,
                "title": " ".join(title.group(1).split())[:200] if title else None,
                "description": desc.group(1)[:300] if desc else None}
    except Exception as e:
        return {"url": url, "live": False, "error": f"{type(e).__name__}: {e}"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Gold Digger live catalog search")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("--need", action="append", default=[], help='Repeatable: "Payments=payments api|subscription billing"')
    s.add_argument("-q", "--query", action="append", default=[], help="Repeatable; all -q together describe ONE need")
    s.add_argument("--kinds", default=",".join(ALL_KINDS))
    s.add_argument("--limit", type=int, default=10, help="Products per need")
    s.add_argument("--no-audit", action="store_true")
    sub.add_parser("sync-mcp", help="Build/refresh the local MCP registry index")
    c = sub.add_parser("check")
    c.add_argument("--url", action="append", required=True, help="Repeatable")
    args = ap.parse_args()

    if args.cmd == "sync-mcp":
        result = {"servers_indexed": len(mcp_index(budget=None))}
    elif args.cmd == "search":
        needs = {}
        for spec in args.need:
            name, sep, queries = spec.partition("=")
            needs[name.strip()] = [q.strip() for q in (queries if sep else name).split("|") if q.strip()]
        if args.query:
            needs[args.query[0]] = args.query
        if not needs:
            ap.error("give at least one --need or -q")
        result = run_search(needs, [k.strip() for k in args.kinds.split(",")], args.limit, not args.no_audit)
    else:
        with ThreadPoolExecutor(max_workers=6) as pool:
            result = {"checked": list(pool.map(check_url, args.url))}
    json.dump(result, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
