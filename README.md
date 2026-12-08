# pr-score

A deterministic "nutri-score" card for a pull request: five risk factors, one
A–E grade, one PNG you can drop in a PR description.

![example](example.png)

## In the PR body

Commit both files and embed the **PNG** (GitHub draws an SVG with its own fonts):

- public repository: `![PR score](https://raw.githubusercontent.com/<owner>/<repo>/<commit>/.github/badges/pr-<n>.png)`
- private repository: `![PR score](https://github.com/<owner>/<repo>/raw/<commit>/.github/badges/pr-<n>.png)` —
  the reader's browser session authenticates it; a `raw.githubusercontent.com` URL is a broken image there.

Use the commit, so the picture survives the branch. If the words "PR score" appear as
a link instead of a card, the image did not load.

## Usage

```sh
./pr_score.py 2 3 1 0 1 --body body.md --title "acme/api#1284" -o badge
# positional order: perf merge blast security size
# badge.svg + badge.png
```

A note is one short sentence (about 55 characters) that fits the card whole. The card
never crops: a note that would not fit is an error that names the pixels and the
characters that fit. `--body body.md` checks the pull request's four claimed sections
(`## Performance`, `## Merge Danger`, `## Blast Radius`, `## Security`, in that order,
each filled), and requires `## Performance` to carry a benchmark table with at least one
measured row — | Benchmark | Before | After | Delta | n |. If no benchmark was run, run
one. `size` is computed from the diff, not claimed in the body. The card's pointers are
those headings (`See Merge Danger`, `See Security`).

## Tests

```sh
python3 -m unittest discover -s tests
```

Python 3, standard library only. `rsvg-convert` is optional and only needed for PNG.

## The five factors

| Value | Performance | Merge danger | Blast radius | Security | Size (authored lines) |
|------:|-------------|--------------|--------------|----------|-----------------------|
| 0 | no impact | two-way door | contained | none | ≤ 100 |
| 1 | small | reversible | local | low | ≤ 400 |
| 2 | moderate | guarded | module-wide | medium | ≤ 1,000 |
| 3 | large | risky | consumers | high | ≤ 2,500 |
| 4 | severe | one-way door | system-wide | critical | > 2,500 |

Performance, merge danger, blast radius and security each get a synthetic one-liner plus
a pointer into the PR; size is a computed fact and points nowhere:

```
Measurable regression on a warm path. See Performance
342 authored lines, 12 files.
```

`--<factor>-note` replaces any sentence, and `--section` or
`--<factor>-section` set the reference. Long text is ellipsised; the `See ...`
pointer is always kept.

`security` is the worse of two things: the worst severity the checks found (critical 4,
high 3, medium 2, low 1, none 0, new findings only), and whether the two pre-open checks
actually ran (both 0, one 2, neither 3 — skipping them is never a clean 0). The two checks
are drawn on the Security row as `review ran / trivy no`, and the card takes them from
`--security-review yes|no` and `--security-trivy yes|no`.

## Grade

`score = 0.20·perf + 0.25·merge + 0.25·blast + 0.25·security + 0.05·size`, drawn as a
letter only:

| Score | Grade |
|-------|-------|
| 0.00 – 0.75 | A |
| 0.75 – 1.50 | B |
| 1.50 – 2.25 | C |
| 2.25 – 3.00 | D |
| 3.00 – 4.00 | E |

A factor at level 4 caps the grade at **D**: the grade cannot be better than D, whatever the
average. This is what makes a CRITICAL security finding or an oversized diff (`> 2,500`
authored lines) a D even when everything else is clean — the 5% size weight alone could never
do it. Without the cap, a destructive migration with nothing else (`merge=4`) would be a B.
The score stays the weighted average; `--check` and `--json` name the factor that capped the
grade (`capped by size=4`, `"capped_by": ["size"]`). With `--strict`, any factor at level 4
exits 1.

## Options

| Flag | Meaning |
|------|---------|
| `-o, --out PATH` | output path without extension |
| `--section X` | PR section for all factors |
| `--{perf,merge,blast,security,size}-section X` | per-factor section |
| `--{perf,merge,blast,security,size}-note TEXT` | per-factor one-liner |
| `--security-review yes\|no` | did the author run `/security-review` before opening the PR? Drawn on the Security row, floored into the level |
| `--security-trivy yes\|no` | did the author run a Trivy scan before opening the PR? Drawn on the Security row, floored into the level |
| `--rules N\|na` | optional Agent rules line, 0–4, or `na` when there is no session log; not part of the grade |
| `--rules-note TEXT` | Agent rules one-liner |
| `--rules-section X` | Agent rules pointer (default `Agent Rules`) |
| `--title TEXT` | top-right label, e.g. `acme/api#123` |
| `--theme light\|dark` | card theme |
| `--json` | machine-readable result on stdout |
| `--check` | validate only, write nothing |
| `--strict` | exit 1 on grade D or E |
| `--width N` | PNG pixel ratio (default 2) |
| `--no-png` / `--png` | skip PNG / require PNG |

Same input always produces byte-identical output — safe to regenerate in CI.

## In a PR description

```sh
./pr_score.py 2 3 1 --section 4.2 --title "$REPO#$PR" -o .github/badges/pr-$PR
```

```md
![PR score](https://raw.githubusercontent.com/acme/api/main/.github/badges/pr-1284.svg)
```

SVG stays sharp at any size but is drawn with the viewer's fonts (GitHub does not
load Inter). Commit the PNG when an exact match matters.

## Blast radius from the diff

`blast_scan.py` answers "how many places can this function change break" without a
language server: it reads the diff, names the functions it touches, and counts their
uses in one `git grep` pass.

```sh
./blast_scan.py --base origin/main              # table
./blast_scan.py --base origin/main --json       # machine-readable
./blast_scan.py --base origin/main --pr-score   # --blast 2 --blast-note '12 uses, ...'
```

```
blast 2  Module-wide
  function          definition            uses  files  modules  notes
  parse_price       src/pricing.py:41       12      5        2  exported, 3 imports
note: 9 uses, 4 files, 2 modules.
```

What counts and what does not:

| Counted | Not counted |
|---|---|
| calls in code outside the definition | the definition line itself |
| calls in other modules, weighted by module | `import`/`from ... import` lines (reported separately) |
| tests separately (`test_uses`) | comments |
| member calls as `.name(`, so an unrelated `name` is not counted | dynamic dispatch, reflection, string-built names |

Suggested level: 0 no external use, 1 one module, 2 two to four modules (≤12 files),
3 wider. Level 4 is never inferred — auth, billing and data models need a human.
Vendored trees (`node_modules`, `vendor`, `dist`, ...) are skipped.

In CI, `--base` falls back to `$GITHUB_BASE_REF`, then `origin/HEAD`, then `HEAD^`.
Runs in tens of milliseconds on a few thousand files; `--symbol NAME` covers a diff
that git cannot name (e.g. a change between functions).

```sh
R=$(./blast_scan.py --base origin/main --json)
./pr_score.py 1 2 "$(echo "$R" | jq .blast.level)" 0 0 \
  --blast-note "$(echo "$R" | jq -r .blast.note)" -o badge
```

## Size from the diff

`size_scan.py` counts **authored** lines (added + deleted) and suggests the `size` level.
Generated, vendored, lock, snapshot, minified, binary and migration files are left out, so a
dependency bump or a regenerated client is line-huge but authored-tiny and does not read as
a large change. Level 4 (`> 2,500` authored lines) caps the grade at D: a diff that big cannot
be merged without a full review.

```sh
./size_scan.py --base origin/main             # summary
./size_scan.py --base origin/main --json      # machine-readable
./size_scan.py --base origin/main --pr-score  # --size 3 --size-note '1,240 authored lines, 9 files.'
```

Thresholds are `≤100 / ≤400 / ≤1,000 / ≤2,500 / else`; edit `SIZE_LIMITS` to taste.

## Security from Trivy and the review

`security_scan.py` turns a Trivy report and a `/security-review` verdict into the `security`
factor. The level is the worse of what the checks found and whether they ran.

- **Findings** (new only, i.e. present in the PR but not the base branch): critical 4, high 3,
  medium 2, low 1, none 0. Trivy findings are compared by `(VulnerabilityID, PkgName,
  InstalledVersion)`, so an unchanged or already-known finding does not count.
- **Process**: both checks ran 0, one ran 2, neither ran 3. A skipped check is never a clean 0.

"Ran" is evidence, not a claim: a Trivy report file or a review verdict file counts; the bare
`--trivy-ran` / `--review-ran` flags are the weaker fallback. The card prints the two states on
the Security row (`review ran / trivy no`) via `--security-review` / `--security-trivy`.

```sh
# Trivy on the PR and on the base branch, plus the review verdict (JSON findings)
./security_scan.py --trivy pr.json --base-trivy base.json --review verdict.json --pr-score
#   --security 4 --security-note '1 critical dep (django); fix first.' \
#   --security-review yes --security-trivy yes
```

The review verdict is `{"findings": [{"severity": "high|medium|low", "title": "..."}]}`.

## Agent rules from the session log

An optional extra line under the card answers "did the agent that wrote this change follow the
repository's instruction files?". It is drawn under a divider, marked "Not in the grade", and
never changes the letter. `rules_scan.py` measures it in two parts.

**Coverage, without AI.** The instruction files that apply to the change are:

- every `AGENTS.md`, `CLAUDE.md` and `.claude/CLAUDE.md` in a folder above a changed file;
- every `.claude/rules` file (a symlinked folder is followed) whose `paths:` match a changed
  file, or that has no `paths:`;
- the files they `@import` (followed up to 5 levels);
- the `.md` files they link to (one level, not followed further).

The Claude Code session log says which of these the agent had in its context, and whether it
saw them whole: files Claude Code loaded on its own, files attached to a message, the Read tool
(with the lines it returned), and `cat`, `head`, `tail` and `sed -n` in shell commands. Output
piped into `head` counts for the lines that come out; piped into `grep` or `wc`, it counts as
partly read. Only a file seen whole counts as read. A file that only a subagent read does not
count, because a subagent's read does not put the rules in the author's context, and review
subagents read the rules after the code is written.

**Compliance, by one separate agent.** `prompt` writes one prompt with the instruction files the
agent read whole and the diff. A fresh agent that did not write the change answers rule by rule
(followed, broken, not relevant), with a line of the diff as evidence for each broken rule.
`score` checks the shape of the answer and computes the level.

```sh
./rules_scan.py sessions                                    # session logs that worked here
./rules_scan.py context --session latest --base origin/main -o ctx.json
./rules_scan.py prompt --context ctx.json -o prompt.md      # give it to a fresh agent
./rules_scan.py score --context ctx.json --verdict verdict.json --pr-score
./rules_scan.py score --context ctx.json --verdict verdict.json --markdown   # ## Agent Rules
```

The level is the worse of two:

| Level | Coverage (instruction files read whole) | Verdict (rules broken) |
|------:|------------------------------------------|------------------------|
| 0 | all | none |
| 1 | 75% or more | one "should" rule |
| 2 | 50% or more | several "should" rules |
| 3 | some | one "must" rule |
| 4 | none | several "must" rules |

A rule is "must" when it says must, never, always, required, do not or RULE. With no session
log, or no instruction file that applies, the line shows "Not scored", never 0. A scored line
points at `## Agent Rules`, so `--body` then also requires that section after `## Blast Radius`.

Limits:

- Claude Code session logs only; opencode and Codex logs are not read.
- Session logs hold private data: run it on the machine that has them, not in CI. Only paths
  inside the repository reach the prompt.
- The checker judges the diff, so it cannot judge rules about the process (run the linter,
  do not commit without being asked). It answers "not relevant" for those.
- Reads through other tools (an editor, `awk`, a script) are not seen.
- `--session` is repeatable when a change spans several sessions; `--log-root` maps another
  path of the same repository (a moved clone).

## Scoring for agents

`skill/SKILL.md` is the rubric: how to pick each level, what evidence is required,
and how to write the one-liners.
