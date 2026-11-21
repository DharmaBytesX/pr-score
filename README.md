# pr-score

A deterministic "nutri-score" card for a pull request: three risk factors, one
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
./pr_score.py 2 3 1 --body body.md --title "acme/api#1284" -o badge
# badge.svg + badge.png (1600x488 at 2x)
```

A note is one short sentence (about 55 characters) that fits the card whole. The card
never crops: a note that would not fit is an error that names the pixels and the
characters that fit. `--body body.md` checks the pull request's three sections
(`## Performance`, `## Merge Danger`, `## Blast Radius`, in that order, each filled), and
requires `## Performance` to carry a benchmark table with at least one measured row —
| Benchmark | Before | After | Delta | n |. If no benchmark was run, run one.
The card's pointers are those headings (`See Merge Danger`).

## Tests

```sh
python3 -m unittest discover -s tests
```

Python 3, standard library only. `rsvg-convert` is optional and only needed for PNG.

## The three factors

| Value | Performance | Merge danger | Blast radius |
|------:|-------------|--------------|--------------|
| 0 | no impact | two-way door | contained |
| 1 | small | reversible | local |
| 2 | moderate | guarded | module-wide |
| 3 | large | risky | consumers |
| 4 | severe | one-way door | system-wide |

Each factor gets a synthetic one-liner plus a pointer into the PR:

```
Measurable regression on a warm path. See Section 4.2
```

`--perf-note` / `--merge-note` / `--blast-note` replace the sentence, and
`--section` or `--perf-section` / `--merge-section` / `--blast-section` set the
reference. Long text is ellipsised; the `See Section` pointer is always kept.

## Grade

`score = 0.30·perf + 0.35·merge + 0.35·blast`, drawn as a letter only:

| Score | Grade |
|-------|-------|
| 0.00 – 0.75 | A |
| 0.75 – 1.50 | B |
| 1.50 – 2.25 | C |
| 2.25 – 3.00 | D |
| 3.00 – 4.00 | E |

## Options

| Flag | Meaning |
|------|---------|
| `-o, --out PATH` | output path without extension |
| `--section X` | PR section for all factors |
| `--{perf,merge,blast}-section X` | per-factor section |
| `--{perf,merge,blast}-note TEXT` | per-factor one-liner |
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

## Scoring for agents

`skill/SKILL.md` is the rubric: how to pick each level, what evidence is required,
and how to write the one-liners.
