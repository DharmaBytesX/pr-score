---
name: pr-score
description: Score a pull request on performance impact, merge danger and blast radius, then render the A-E PR score badge for the PR description. Use when asked to rate, score or summarise a PR's risk, produce a PR risk badge, or judge how safe a change is to merge.
---

# PR score

Produce one image that answers "how risky is this PR?" — the way a nutri-score
answers "how healthy is this food?" — and put it in the PR description.

The card shows three factors (0–4 each), a one-line justification per factor with a
pointer into the PR, and an overall **A–E** grade.

## 1. Score the three factors

Every level must be justifiable from the diff, the PR body, or a benchmark. Never
pick a level because it "feels" right.

### `perf` — performance impact

Read "impact" as *negative* impact: 0 means nothing got slower.

| Level | Pick it when | Typical evidence |
|------:|--------------|------------------|
| 0 | No runtime hot path touched (docs, tests, types, cold admin code) | diff only |
| 1 | Slightly more work on cold or low-traffic paths; no new I/O per request | diff only |
| 2 | Measurable cost on a warm path: an extra query/pass/serialization per call | benchmark or call-count argument |
| 3 | Large regression in a hot path, at or near the agreed budget | benchmark, numbers required |
| 4 | Severe: worse complexity on a hot path, sync I/O in a request, blocking the loop, payload blow-up | benchmark + affected path |

Levels 2–4 need a number or a concrete mechanism ("one indexed query per request
on checkout"). If you have neither, the change is at most a 1 — say so.

### `merge` — merge danger (cost to undo)

| Level | Pick it when |
|------:|--------------|
| 0 | Two-way door: additive, flag-off, revert in one commit, no state |
| 1 | Reversible with a small follow-up (docs, config, a second PR) |
| 2 | Guarded: needs coordinated deploy/rollback across services, but no data shape change |
| 3 | Risky: rollback needs data or deploy work — backfill, queue drain, cache invalidation, flag cleanup |
| 4 | One-way door: breaking change, destructive migration (drop/rename), public API or contract removal, irreversible data rewrite |

### `blast` — blast radius (what breaks if this is wrong)

| Level | Pick it when |
|------:|--------------|
| 0 | Contained: leaf module, no shared surface, no external caller |
| 1 | One module and its direct tests |
| 2 | Shared package or util used by several teams/call sites |
| 3 | Consumers: public API, client-visible behaviour, shared layout or response shape |
| 4 | System-wide: core runtime, auth, billing, data model, every consumer, deploy pipeline |

When torn between two levels, take the higher one for `merge` and `blast` (risk is
asymmetric). For `perf`, take the lower one unless the evidence supports more.

## 2. Write the one-liners

Under each meter sits one sentence, then `See Section X`. The sentence is the whole
argument a reviewer will read — make it concrete.

- One line, ≤ 96 characters, sentence case, ends with a period.
- Lead with the finding and the mechanism, not with "this PR".
- Quantify when you can: `p95 +12.4% on GET /search (n=3)`.
- No hedging ("may", "could", "potentially"), no adjectives you cannot defend.

Good:

```
p95 +12.4% on GET /search (n=3 runs); inside the 15% budget.
Adds one indexed query per request on the checkout path.
No hot path touched; test fixtures only.
Rollback = revert 2 commits; no data migration.
Drops the v1 webhook payload field after a 30-day dual-write.
```

Bad: `Could be slower.`, `Performance impact unclear.`, `Various changes.`

## 3. Choose the section pointers

Point at the part of the PR that proves the level the reviewer would want to check:

| Factor | Usual section |
|--------|---------------|
| perf | benchmark results, load test, profile |
| merge | rollback plan, migration plan, feature-flag plan |
| blast | API changes, rollout, affected consumers |

Use the PR's own numbering (`4.2`, `Rollout`, `§2`). If no such section exists, omit
the reference by not passing a section, and put the evidence in the sentence —
do not invent a section number.

## 4. Render the card

The generator (`pr_score.py`, stdlib only) ships with this skill: it is
`./pr_score.py` in the pr-score repo, or `scripts/pr_score.py` next to this file
when installed as a skill.

```sh
PR_SCORE=./pr_score.py; [ -f "$PR_SCORE" ] || PR_SCORE=scripts/pr_score.py

python3 "$PR_SCORE" 2 3 1 \
  --perf-note  "p95 +12.4% on GET /search (n=3 runs); inside the 15% budget." \
  --merge-note "Rollback = revert 2 commits; no data migration." \
  --blast-note "Shared HTTP layer; 4 call sites, all covered by tests." \
  --section 4.2 --title "acme/api#1284" \
  -o .github/badges/pr-1284
```

- Positional order is `perf merge blast`.
- `--section` applies to all three; `--{perf,merge,blast}-section` override one.
- Add `--json` to read back `{grade, score, factors...}`; `--check --strict` makes
  the command exit 1 on grade D or E (usable as a CI gate).
- `--theme dark` for dark-mode docs. Output is deterministic: same input, same bytes.

## 5. Put it in the PR description

Commit the SVG (sharp and small) and reference its raw URL with a cache-busting
suffix; append the block to the existing body instead of replacing it. If the exact
typography matters (GitHub will not load Inter for an SVG), commit the PNG instead.

````md
![PR score](https://raw.githubusercontent.com/acme/api/main/.github/badges/pr-1284.svg?v=abc1234)
````

```sh
gh pr view "$PR" --json body -q .body > body.md
printf '\n\n![PR score](%s)\n' "$URL" >> body.md
gh pr edit "$PR" --body-file body.md
```

## Rules

- Never invent benchmark numbers, section numbers or call-site counts.
- The grade is a summary, not a target: don't tune levels to reach a letter.
- Grade weights are fixed: `0.30·perf + 0.35·merge + 0.35·blast` over 0–4, bands
  A < 0.75, B < 1.50, C < 2.25, D < 3.00, else E.
- If the PR is still in flux, score what is in the diff now and say so in the
  perf sentence rather than guessing the final state.
