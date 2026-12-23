---
name: pr-score
description: Score a pull request on performance impact, merge danger, blast radius, security and size, then render the A-E PR score badge for the PR description. Use when asked to rate, score or summarise a PR's risk, produce a PR risk badge, or judge how safe a change is to merge.
---

# PR score

Produce one image that answers "how risky is this PR?" — the way a nutri-score
answers "how healthy is this food?" — and put it in the PR description.

The card shows five factors (0–4 each), a one-line justification per factor with a
pointer into the PR, and an overall **A–E** grade. `security` and `size` are computed by
scanners (`security_scan.py`, `size_scan.py`); the rest are judged from the diff.

## 1. Score the factors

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

For `blast`, count the call sites instead of guessing. `blast_scan.py` (next to
`pr_score.py`) diffs the branch, finds the functions the diff touches, counts their uses
outside the definition (imports and tests reported separately) in one `git grep`, and
suggests a level from the counts. It never returns 4 — justify system-wide by hand.

```sh
BLAST=./blast_scan.py; [ -f "$BLAST" ] || BLAST=scripts/blast_scan.py
python3 "$BLAST" --base origin/main            # table
python3 "$BLAST" --base origin/main --pr-score # --blast N --blast-note '...'
```

### `security` — worst of findings and whether the checks ran

| Level | Pick it when |
|------:|--------------|
| 0 | Both checks ran and neither found anything new |
| 1 | A new low-severity finding, or only one check ran clean |
| 2 | A new medium finding (review Medium, Trivy MEDIUM) |
| 3 | A new high finding, or **neither check ran** (unverified, never a clean 0) |
| 4 | A new critical finding (Trivy CRITICAL, review High as P1) |

Do not score security by hand when `security_scan.py` can: it compares Trivy findings
against the base branch (only new ones count) and reads the `/security-review` verdict.
The level is `max(findings, process)`, where process is 0 if both checks ran, 2 if one
did, 3 if neither did. Pass the two states to the card so it draws them:

```sh
SEC=./security_scan.py; [ -f "$SEC" ] || SEC=scripts/security_scan.py
python3 "$SEC" --trivy pr.json --base-trivy base.json --review verdict.json --pr-score
#   --security 4 --security-note '...' --security-review yes --security-trivy yes
```

"Ran" is evidence: a Trivy report file or a review verdict counts; a bare yes is the weak
fallback. Never claim a check ran when it did not — the card prints it as `review ran /
trivy no` next to the Security row.

### `size` — authored lines, not raw diff lines

Count authored (added + deleted) lines; generated, vendored, lock, snapshot, minified,
binary and migration files do not count. Levels: ≤100, ≤400, ≤1,000, ≤2,500, else
(0..4). Level 4 is oversized and caps the grade at **D**: a diff that large cannot be
merged without a full review. Let the scanner compute it:

```sh
SIZE=./size_scan.py; [ -f "$SIZE" ] || SIZE=scripts/size_scan.py
python3 "$SIZE" --base origin/main --pr-score   # --size N --size-note '...'
```

## 2. Write the one-liners

Under each meter sits one short sentence, then `See Performance`, `See Merge Danger` or
`See Blast Radius`. The sentence is the whole argument a reviewer will read — make it
concrete and make it fit.

- **One short sentence, about 55 characters.** The card draws it at 14 px and the
  utility refuses a sentence that would be cropped: it exits 2 and names the pixels and
  the number of characters that fit (wide capitals fit fewer). Never rely on cropping.
- Sentence case, ends with a period.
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

## 3. The three mandatory sections

Every pull request that carries a PR score has these three sections, named exactly and
in this order, each with the evidence a reviewer would check:

| Factor | Section heading | What it says |
|--------|-----------------|--------------|
| perf | `## Performance` | **a benchmark table**: measured figures, before and after, with the delta in percent |
| merge | `## Merge Danger` | how the change is undone, and what that costs |
| blast | `## Blast Radius` | who and what breaks if it is wrong |
| security | `## Security` | the Trivy result and the review verdict, and whether both checks ran |

`size` is computed from the diff and has no section.

Every Performance section carries a benchmark table — never prose alone:

```md
| Benchmark | Before | After | Delta | n |
|---|---|---|---|---|
| p95 GET /search, ms | 41.2 | 36.4 | -11.7% | 5000 |
| wire bytes per change, B | 0 | 14 | — | 125/s |
```

Synthetic and straight to the point: one row per measured path, the unit in the benchmark
name, the delta signed and in percent, and `n` (runs, requests or samples). **If no
benchmark was run for the change, run one before writing the card.** `--body` refuses a
body whose Performance section has no table, or a table with no measured row.

The card's pointer is that heading by default (`See Performance`). `--section` and
`--<factor>-section` override it only when the pull request really uses another
heading, such as `4.2`. `--body FILE` checks a body for the three headings, their
order and non-empty content, so a pull request cannot be scored without them.

## 4. Optional: the Agent rules line

When an agent (you, in this session) wrote the change, add the Agent rules line. It shows how
many of the instruction files that apply the agent read whole, and whether the change follows
the ones it read. It is drawn under the card and never changes the grade. Skip it for a change
written by a person: pass `--rules na` or leave it out.

```sh
RULES=./rules_scan.py; [ -f "$RULES" ] || RULES=scripts/rules_scan.py
python3 "$RULES" sessions                                   # pick the session log(s)
python3 "$RULES" context --session <id> --base origin/main -o "$TMP/ctx.json"
python3 "$RULES" prompt --context "$TMP/ctx.json" -o "$TMP/prompt.md"
```

Start one fresh agent that did not write the change. Tell it to read `prompt.md` in full,
follow it, open no other file, and reply with the JSON object only. Save its reply, unedited, as
`verdict.json`. Then:

```sh
python3 "$RULES" score --context "$TMP/ctx.json" --verdict "$TMP/verdict.json" --pr-score
python3 "$RULES" score --context "$TMP/ctx.json" --verdict "$TMP/verdict.json" --markdown
```

`--pr-score` prints `--rules N --rules-note '...'` for `pr_score.py`; `--markdown` prints the
`## Agent Rules` section, which goes after `## Blast Radius`. When the agent read none of the
files, `prompt` refuses and `score` needs no verdict (level 4). Keep `ctx.json`, `prompt.md`
and `verdict.json` out of the repository: they come from a private session log.

## 5. Render the card

The generator (`pr_score.py`, stdlib only) ships with this skill: it is
`./pr_score.py` in the pr-score repo, or `scripts/pr_score.py` next to this file
when installed as a skill.

```sh
PR_SCORE=./pr_score.py; [ -f "$PR_SCORE" ] || PR_SCORE=scripts/pr_score.py
CARD_DIR=$(mktemp -d)   # the generator refuses a path inside a git repository

python3 "$PR_SCORE" 2 3 1 0 1 \
  --perf-note  "p95 +12.4% on GET /search (n=3)." \
  --merge-note "Revert 2 commits; no migration." \
  --blast-note "Shared HTTP layer; 4 call sites." \
  --security-review yes --security-trivy yes \
  --body body.md --title "acme/api#1284" \
  -o "$CARD_DIR/pr-1284"
```

- Positional order is `perf merge blast security size`.
- `--section` applies to all three; `--{perf,merge,blast}-section` override one.
- Add `--json` to read back `{grade, score, factors...}`; `--check --strict` makes
  the command exit 1 on grade D or E (usable as a CI gate).
- `--theme dark` for dark-mode docs. Output is deterministic: same input, same bytes.

## 6. Put it in the PR description

Upload the card as an attachment of the pull request. Never commit it: a merged card
stays in the repository's history for good, and nothing in the repository uses it.

`gh pr edit --attach` (tested with gh 2.100.0; needs write access to the repository)
uploads the file and replaces its path in the body with the uploaded URL. Append the
block to the existing body instead of replacing it; when the card is regenerated,
replace the old `![PR score](...)` line. `CARD_DIR` is the directory of step 5; in a new
shell, set it again from the path printed after `wrote`:

```sh
CARD="$CARD_DIR/pr-1284.png"
gh pr view "$PR" --json body -q .body > "$CARD_DIR/body.md"
printf '\n\n![PR score](%s)\n' "$CARD" >> "$CARD_DIR/body.md"
gh pr edit "$PR" --body-file "$CARD_DIR/body.md" --attach "$CARD"
```

Attach the **PNG**: GitHub draws an SVG with its own fonts. Without `rsvg-convert`
only the SVG is written; install it (`brew install librsvg`) or attach the SVG.

Then open the pull request: a rendered card is a picture; the words "PR score" as a
link mean the image did not load.

The body that carries the card also carries the three sections, in this shape:

````md
## Performance

| Benchmark | Before | After | Delta | n |
|---|---|---|---|---|
| p95 GET /search, ms | 41.2 | 36.4 | -11.7% | 5000 |

## Merge Danger

Revert 2 commits; no data migration.

## Blast Radius

Shared HTTP layer; 4 call sites, all covered by tests.
````

## Rules

- Never invent benchmark numbers, section numbers or call-site counts.
- A note that does not fit is an error to fix, not a card to crop; the three sections
  are mandatory, named exactly and in order.
- The grade is a summary, not a target: don't tune levels to reach a letter.
- Grade weights are fixed: `0.20·perf + 0.25·merge + 0.25·blast + 0.25·security +
  0.05·size` over 0–4, bands A < 0.75, B < 1.50, C < 2.25, D < 3.00, else E. Any factor at
  level 4 caps the grade at D — this is what makes a CRITICAL finding or an oversized diff a
  D regardless of the average.
- The Agent rules line is never part of the grade. Never score it yourself, never write the
  verdict yourself, and never edit the checker's answer: a fresh agent that did not write the
  change answers the prompt.
- If the PR is still in flux, score what is in the diff now and say so in the
  perf sentence rather than guessing the final state.
