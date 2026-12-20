# Benchmark results — 2026-12-20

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

Not measured here: the final answer Claude writes from these results.

## Why "100× better" cannot be shown on these metrics

Hit rate, coverage and precision are fractions with a ceiling of 100%. Starting from the
"before" values, the largest possible gains are 100/69 = 1.4× (hit), 100/30 = 3.3× (coverage)
and 100/61 = 1.6× (precision). No version can be 100× better on them. The only unbounded
ratio is efficiency (useful picks per token read), and it moved 7.8×.

## Reproduce

    python3 eval/run.py run --out after.json
    TYPESAFE_API_KEY=… python3 eval/run.py judge after.json
    python3 eval/run.py score after.json
