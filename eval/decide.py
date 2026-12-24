#!/usr/bin/env python3
"""Gold Digger end-to-end benchmark: is the final recommendation better with the skill?

  eval/decide.py run   --arm none --out runs.json                # Claude alone; may search, rarely does
  eval/decide.py run   --arm search --out runs.json              # Claude alone, told to check live pages
  eval/decide.py run   --arm new --skill . --out runs.json       # Claude + the skill in that folder
  eval/decide.py judge --arms none,new --out runs.json           # blind, checks claims on live pages
  eval/decide.py score --out runs.json

Uses the `claude` CLI and your own plan. Runs are isolated: an empty project folder, no user
settings, no MCP servers, the same model and the same web tools for every arm.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
DECISIONS = json.loads((HERE / "decisions.json").read_text())["decisions"]
LOCK = threading.Lock()
SEARCH = "\n\nSearch the web first. Check prices, limits and licences on the vendors' own live pages before you recommend anything, and link them."


def load(path: str) -> dict:
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"answers": {}, "verdicts": {}}


def claude(prompt: str, cwd: str, model: str, tools: list[str], extra: list[str] = ()) -> dict:
    cmd = ["claude", "-p", "--model", model, "--output-format", "json", "--setting-sources", "project",
           "--strict-mcp-config", "--no-session-persistence", *extra, "--allowedTools", *tools]
    p = subprocess.run(cmd, input=prompt, cwd=cwd, capture_output=True, text=True, timeout=480)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout)[-500:])
    return json.loads(p.stdout)


def run(arm: str, skill: str | None, model: str, out: str, only: list[str], jobs: int) -> None:
    def one(d: dict) -> None:
        with tempfile.TemporaryDirectory(prefix="gd-eval-") as cwd:
            tools, extra, prompt = ["WebSearch", "WebFetch"], ["--disable-slash-commands"], d["prompt"]
            if skill:
                shutil.copytree(skill, f"{cwd}/.claude/skills/gold-digger",
                                ignore=shutil.ignore_patterns(".git", "eval", "__pycache__", "docs", "assets", ".claude"))
                tools, extra, prompt = tools + ["Bash(python3:*)", "Read", "Skill"], [], f"/gold-digger {prompt}"
            elif arm == "search":
                prompt += SEARCH
            started = time.time()
            try:
                r = claude(prompt, cwd, model, tools, extra)
            except subprocess.TimeoutExpired:  # what the user would see, too
                r = {"result": "(no answer: it hung)"}
        row = {"answer": r["result"], "seconds": round(time.time() - started), "cost_usd": r.get("total_cost_usd"), "turns": r.get("num_turns")}
        with LOCK:
            data = load(out)
            data["answers"].setdefault(d["id"], {})[arm] = row
            data["verdicts"].pop(d["id"], None)
            Path(out).write_text(json.dumps(data, indent=1))
        print(f"{arm:6} {d['id']:12} {row['seconds']:4}s ${row['cost_usd'] or 0:.2f} {row['turns']} turns", file=sys.stderr)
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(one, [d for d in DECISIONS if not only or d["id"] in only or d["split"] in only]))


JUDGE = """You are checking recommendations written by different advisors for the same person. Today is {today}.
You do not know who wrote which. Do not reward length, tone, formatting or confidence.

QUESTION
{prompt}

HARD CONSTRAINTS
{must}

{answers}

Use WebSearch and WebFetch to check the claims against the vendors' own live pages. For EACH advisor:
1. must: for each hard constraint, true only if the recommended pick really satisfies it today, on the plan recommended.
2. Pick the claims the decision depends on (price, limits, region, licence, feature, install command; at most 6).
   Count `checked`, and `wrong` (false or out of date today). Quote each wrong claim and what the live page says.
3. missed: a material fact the advisor should have told them and did not (hidden cost, licence, shutdown, limit), or "".
4. score 0-10: how good is this decision for this person, given what you verified?
Then `best`: the advisor whose advice you would follow, or "tie".

End with only this JSON in a ```json block:
{{"advisors": {{"A": {{"pick": "", "must": [true], "checked": 0, "wrong": 0, "wrong_claims": [""], "missed": "", "score": 0}}}}, "best": "A"}}"""


def judge(arms: list[str], model: str, out: str, only: list[str], jobs: int) -> None:
    def one(d: dict) -> None:
        answers = load(out)["answers"].get(d["id"], {})
        if any(a not in answers for a in arms):
            return
        order = random.Random(d["id"]).sample(arms, len(arms))
        letters = dict(zip("ABCDEF", order))
        prompt = JUDGE.format(today=time.strftime("%Y-%m-%d"), prompt=d["prompt"], must="\n".join(f"{i + 1}. {m}" for i, m in enumerate(d["must"])),
                              answers="\n\n".join(f"=== ADVISOR {l} ===\n{answers[a]['answer']}" for l, a in letters.items()))
        with tempfile.TemporaryDirectory(prefix="gd-judge-") as cwd:
            text = claude(prompt, cwd, model, ["WebSearch", "WebFetch"], ["--disable-slash-commands"])["result"]
        v = json.loads(re.findall(r"```json\s*(.*?)```", text, re.S)[-1])
        verdict = {"best": letters.get(v["best"], "tie"), **{letters[l]: r for l, r in v["advisors"].items()}}
        with LOCK:
            data = load(out)
            data["verdicts"][d["id"]] = verdict
            Path(out).write_text(json.dumps(data, indent=1))
        print(f"{d['id']:12} best={verdict['best']:6} " + "  ".join(f"{a}={verdict[a]['score']}" for a in arms), file=sys.stderr)
    def safe(d: dict) -> None:
        try:
            one(d)
        except Exception as e:
            print(f"{d['id']}: judge failed: {e}", file=sys.stderr)
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(safe, [d for d in DECISIONS if not only or d["id"] in only or d["split"] in only]))


def score(out: str) -> None:
    data = load(out)
    verdicts = data["verdicts"]
    arms = sorted({a for v in verdicts.values() for a in v if a != "best"})
    print(f"{len(verdicts)} decisions\n{'arm':8}{'score':>7}{'all constraints met':>21}{'wrong claims':>14}{'best':>6}{'words':>7}{'secs':>6}{'cost':>7}")
    for a in arms:
        vs = [(i, v[a]) for i, v in verdicts.items() if a in v]
        ans = [data["answers"][i][a] for i, _ in vs]
        n, wrong, checked = len(vs), sum(v["wrong"] for _, v in vs), sum(v["checked"] for _, v in vs)
        print(f"{a:8}{sum(v['score'] for _, v in vs) / n:7.1f}{sum(all(v['must']) for _, v in vs):>18}/{n}{wrong:>9}/{checked:<4}"
              f"{sum(v['best'] == a for v in verdicts.values()):>6}{sum(len(x['answer'].split()) for x in ans) / n:7.0f}"
              f"{sum(x['seconds'] for x in ans) / n:6.0f}{sum(x['cost_usd'] or 0 for x in ans) / n:7.2f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "judge", "score"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--arm", default="none")
    ap.add_argument("--arms", default="none,new")
    ap.add_argument("--skill", help="skill folder; omit for Claude alone")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--only", default="", help="comma-separated decision ids, or dev / test")
    ap.add_argument("--jobs", type=int, default=3)
    a = ap.parse_args()
    only = [x for x in a.only.split(",") if x]
    if a.cmd == "run":
        run(a.arm, a.skill, a.model, a.out, only, a.jobs)
    elif a.cmd == "judge":
        judge(a.arms.split(","), a.model, a.out, only, a.jobs)
    else:
        score(a.out)
