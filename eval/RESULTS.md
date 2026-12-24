# Against Claude told to search — 2026-12-24

**The skill loses this comparison.** The test below this one compared it with Claude simply asked
the question, which could search the web but answered from memory. This one adds Claude alone with
one extra instruction: search first, check prices, limits and licences on the vendors' own pages,
and link them (`--arm search`).

Same 12 `test` decisions, three runs each, same model (Sonnet), all three judged together and blind
by Claude. Run 1 reuses the first two columns' answers from 2026-12-23.

| 36 answers each | Claude, just asked | Gold Digger | Claude, told to search |
| --- | --- | --- | --- |
| meets every stated constraint | 15 | 27 | **33** |
| score out of 10 | 4.9 | 6.9 | **7.7** |
| wrong claims, of those checked | 32 of 138 | 20 of 177 | **1 of 198** |
| preferred by the judge (2 ties) | 0 | 10 | **24** |
| words | 376 | **264** | 565 |
| median seconds | **10** | 42 | 47 |
| cost per answer | **$0.03** | $0.17 | $0.20 |

Constraints met per run: 6, 5, 4 (just asked); 8, 10, 9 (Gold Digger); 11, 12, 10 (told to search).

What the skill still does better is brevity. Its usual failures were misread price tables (a plan
or a rate from the wrong column), a missing size or cost for the user's volume, and claims that a
page did not confirm something it states.

These 12 decisions have now been studied for their failures, so they can no longer serve as a
held-out test. The next version needs new ones.

---

# Final answers — 2026-12-23

What this measures: the recommendation a person actually receives, not the search results behind
it. 24 buying decisions with explicit constraints (`decisions.json`), frozen before the skill was
changed. 12 were used for tuning; the 12 below were held out and never used to tune. Each version
answered in an empty folder with the same model (Sonnet) and the same web access. A blind judge
(also Claude) checked the claims against live vendor pages. One run per decision.

| 12 held-out decisions | Claude alone | this version |
| --- | --- | --- |
| score out of 10 | 5.5 | 7.8 |
| meets every stated constraint | 5 of 12 | 11 of 12 |
| preferred by the judge | 1 | 10 (1 tie) |
| wrong claims, of those checked | 4 of 44 | 5 of 64 |
| words | 369 | 284 |
| cost per answer | $0.03 | $0.17 |

| 12 held-out decisions | previous version (`3efbceb`) | this version |
| --- | --- | --- |
| score out of 10 | 4.5 | 7.8 |
| meets every stated constraint | 5 of 12 | 11 of 12 |
| preferred by the judge | 2 | 10 |
| wrong claims, of those checked | 12 of 48 | 3 of 63 |
| cost per answer | $0.15 | $0.17 |

Read these with care:

- 12 decisions, one run and one judge per comparison. The same answers get slightly different
  verdicts from one judging to the next (5 and 3 wrong claims above are the same answers).
- Claude alone was allowed to search the web but never did: it answered all 12 from memory. This
  shows what you get by just asking, not what Claude can do when told to search. That comparison
  (`--arm search`) is the section above.
- The rate of wrong claims is about the same as Claude alone. The gain over Claude alone is in
  meeting the constraints and committing to one priced pick, not in making fewer mistakes.
- The new version costs about five times more per answer than Claude alone, and is slower: most
  answers took 25 to 57 seconds against about 10. No time is given for the previous version, because
  the computer went to sleep during its runs.
- One answer of the previous version (`cms`) was only a follow-up message, after a slow scan.
  Without that decision its average is 4.6.
- Lost or tied: `vector` against Claude alone (no sizing), `figma-mcp` (tied with Claude alone,
  lost to the previous version), `transcribe` (lost to the previous version).

The answers and verdicts are in `results/`. To reproduce:

    python3 eval/decide.py run --arm none --out out.json --only test
    python3 eval/decide.py run --arm new --skill . --out out.json --only test
    python3 eval/decide.py judge --arms none,new --out out.json
    python3 eval/decide.py score --out out.json

The search benchmark below was run again on this version, without the relevance judge: at least
one defensible pick in 94% of the `test` needs and 59% coverage, the same as before.

---

# Search results — 2026-12-20

32 needs from `needs.json`, frozen before any change (commit `eval: freeze…`). The 16 `test`
needs were never looked at while tuning. Both versions got the same queries, called the way
SKILL.md tells Claude to call them, with rate-limited sources retried until they answered.
Relevance was judged per result by TypeSafe's Jev (`eval/run.py judge`), the same judge for both.

| top 10 results per need | before (`f05acd8`) | after | change |
| --- | --- | --- | --- |
| at least one defensible pick — test | 69% | 94% | 1.4× |
| defensible picks surfaced (coverage) — test | 30% | 59% | 2.0× |
| results that serve the need (precision) — test | 61% | 82% | 1.3× |
| irrelevant results — all | 42% | 24% | 1.8× less |
| tokens the user's model must read — all | 11,074 | 2,559 | 4.3× less |
| defensible picks per 10k tokens read — all | 1.44 | 11.23 | 7.8× |
| needs with nothing defensible — all | 7 of 32 | 1 of 32 | |

The final answer Claude writes from these results is measured separately, above.

## Why "100× better" cannot be shown on these metrics

Hit rate, coverage and precision are fractions with a ceiling of 100%. Starting from the
"before" values, the largest possible gains are 100/69 = 1.4× (hit), 100/30 = 3.3× (coverage)
and 100/61 = 1.6× (precision). No version can be 100× better on them. The only unbounded
ratio is efficiency (useful picks per token read), and it moved 7.8×.

## Reproduce

    python3 eval/run.py run --out after.json
    TYPESAFE_API_KEY=… python3 eval/run.py judge after.json
    python3 eval/run.py score after.json
