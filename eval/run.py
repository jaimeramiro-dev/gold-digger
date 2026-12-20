#!/usr/bin/env python3
"""Gold Digger benchmark — does catalog search surface tools worth recommending?

  eval/run.py run   --scripts scripts --out results.json     # query every need
  eval/run.py score results.json [other.json ...]            # compare versions
  eval/run.py judge results.json                             # relevance via Jev (TYPESAFE_API_KEY)

Every version gets the same verbatim queries from needs.json and is called the way
SKILL.md tells Claude to call it. Scoring reads the top K results per need.

  hit       at least one defensible brand in the top K
  coverage  distinct defensible brands in the top K, out of min(5, len(expect))
  precision share of top-K results that an independent judge says serve the need
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
K = 10
IDENTITY_FIELDS = ("name", "title", "url", "source", "homepage", "repository")


def flatten(output: dict) -> list[dict]:
    """Results in the order a reader meets them: the version's own ranking when it has
    one, else interleaved across sources and queries so no source hides the others."""
    if output.get("ranked"):
        return output["ranked"]
    if output.get("needs"):
        return output["needs"][0]["ranked"]
    lists = [items for q in output.get("queries", []) for items in q["results"].values()]
    seen, flat = set(), []
    for item in itertools.chain.from_iterable(itertools.zip_longest(*lists)):
        if item and (item.get("url") or item.get("name")) not in seen:
            seen.add(item.get("url") or item.get("name"))
            flat.append(item)
    return flat


def identity(item: dict) -> str:
    if item.get("kind") == "model":  # its URL is the marketplace we read it from, not its maker
        return item["name"].lower()
    return " ".join(str(item.get(f) or "") for f in IDENTITY_FIELDS).lower()


def brands_in(item: dict, expect: list[str]) -> set[str]:
    text = identity(item)
    return {b for b in expect if re.search(rf"(?<![a-z0-9]){re.escape(b)}(?![a-z0-9])", text)}


def run(scripts: str, out: str, only: str | None) -> None:
    needs = [n for n in json.loads((HERE / "needs.json").read_text())["needs"] if not only or only in (n["id"], n["split"])]
    results = {}
    for n in needs:
        cmd = [sys.executable, f"{scripts}/catalog.py", "search"]
        for q in n["queries"]:
            cmd += ["-q", q]
        # A rate limit is our fault, not the version's: wait and retry until every source
        # answered, so each version is scored on its full output.
        for attempt in range(6):
            started = time.time()
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            secs = round(time.time() - started, 1)
            output = json.loads(p.stdout) if p.returncode == 0 else {"crash": p.stderr[-500:]}
            errors = [e for q in output.get("queries", []) + output.get("needs", []) for e in q["errors"].values()]
            if not errors and "HTTP Error 4" not in p.stderr.replace("HTTP Error 404", ""):
                break
            time.sleep(30)
        else:
            print(f"{n['id']}: still failing: {errors}", file=sys.stderr)
        results[n["id"]] = {"seconds": secs, "chars": len(p.stdout), "output": output}
        print(f"{n['id']:20} {secs:6}s {len(p.stdout):7} chars", file=sys.stderr)
    Path(out).write_text(json.dumps(results))


def score(paths: list[str]) -> None:
    needs = json.loads((HERE / "needs.json").read_text())["needs"]
    for path in paths:
        res = json.loads(Path(path).read_text())
        print(f"\n{path}")
        for split in ("dev", "test", "all"):
            rows = []
            for n in needs:
                if n["id"] not in res or split not in (n["split"], "all"):
                    continue
                top = flatten(res[n["id"]]["output"])[:K]
                found = set().union(*(brands_in(i, n["expect"]) for i in top)) if top else set()
                judged = [i["_relevant"] > 0.5 for i in top if "_relevant" in i]
                rows.append((n["id"], found, len(found) / min(5, len(n["expect"])),
                             sum(judged) / len(judged) if judged else None,
                             res[n["id"]]["chars"], res[n["id"]]["seconds"]))
            if not rows:
                continue
            avg = lambda xs: sum(xs) / len(xs)
            prec = [r[3] for r in rows if r[3] is not None]
            print(f"  {split:5} n={len(rows):2}  hit@{K} {avg([bool(r[1]) for r in rows]):5.0%}"
                  f"  coverage {avg([min(1, r[2]) for r in rows]):5.0%}"
                  f"  precision {avg(prec) if prec else float('nan'):5.0%}"
                  f"  tokens {avg([r[4] for r in rows]) / 4:6.0f}  time {avg([r[5] for r in rows]):5.1f}s")
            if split == "all":
                print("  missed:", ", ".join(r[0] for r in rows if not r[1]) or "none")


def judge(path: str) -> None:
    key = os.environ["TYPESAFE_API_KEY"]
    needs = {n["id"]: n for n in json.loads((HERE / "needs.json").read_text())["needs"]}
    res = json.loads(Path(path).read_text())

    def ask(job):
        need, item = job
        shown = {f: item.get(f) for f in ("name", "title", "url", "description") if item.get(f)}
        body = {"model": "jev-1.13.0", "state": {"need": need["need"], "candidate": shown}, "questions": {"r": {
            "type": "noul",
            "instructions": "Is `candidate` something a person could adopt to directly satisfy `need`?",
            "criteria": {"true": "A product, service, library, skill, MCP server or repository whose main purpose serves the need",
                         "false": "An article, list, course or demo; or a tool for a different purpose that only shares a keyword"}}}}
        for attempt in range(6):
            try:
                req = urllib.request.Request("https://api.typesafe.ai/v1/systemone", json.dumps(body).encode(),
                                             {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                              "User-Agent": "gold-digger-eval"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    item["_relevant"] = json.load(r)["answers"]["r"]["noul"]
                return
            except Exception as e:
                err = e
                time.sleep(2 ** attempt)
        raise RuntimeError(f"judge failed: {err}")

    jobs = []
    for nid, r in res.items():
        top = flatten(r["output"])[:K]
        r["output"] = {**r["output"], "ranked": top}
        jobs += [(needs[nid], i) for i in top]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(ask, jobs))
    Path(path).write_text(json.dumps(res))
    print(f"judged {len(jobs)} results", file=sys.stderr)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--scripts", default=str(HERE.parent / "scripts"))
    r.add_argument("--out", required=True)
    r.add_argument("--only", help="a need id, or dev / test")
    s = sub.add_parser("score")
    s.add_argument("paths", nargs="+")
    j = sub.add_parser("judge")
    j.add_argument("path")
    a = ap.parse_args()
    if a.cmd == "run":
        run(a.scripts, a.out, a.only)
    elif a.cmd == "score":
        score(a.paths)
    else:
        judge(a.path)
