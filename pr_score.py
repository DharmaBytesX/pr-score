#!/usr/bin/env python3
"""pr_score.py - render a deterministic "PR score" card (nutri-score style).

Single file, standard library only. 800 px wide; the height grows with the five factors and
the optional Agent rules line, light or dark, SVG + PNG.

    ./pr_score.py --perf 2 --merge 3 --blast 1 --section 4.2
    ./pr_score.py 2 3 1 --perf-section 4.2 --merge-section 5 --json

Same input -> byte-identical output: no timestamps, no random ids, no network.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

VERSION = "4.0.0"
SCHEMA = 5
MAX_LEVEL = 4

# ------------------------------------------------------------------- palette

# 0 = best (green) .. 4 = worst (red); also the A-E letter colours
RAMP = ("#1a7f37", "#3f7f1d", "#9a6700", "#bc4c00", "#cf222e")

THEMES = {
    "light": {
        "bg": "#ffffff",
        "line": "#e2e0ea",
        "ink": "#231556",
        "muted": "#5a5475",
        "empty": "#eeedf3",
        "alpha": "1f",          # inactive scale cell tint
        "scale_fg": "ramp",     # inactive scale cell letter colour
    },
    "dark": {
        "bg": "#0d1117",
        "line": "#30363d",
        "ink": "#e6edf3",
        "muted": "#9198a1",
        "empty": "#262c36",
        "alpha": "40",
        "scale_fg": "muted",
    },
}

# ------------------------------------------------------------------- content

FACTORS = {
    "perf": {
        "label": "Performance",
        "levels": ["No impact", "Small", "Moderate", "Large", "Severe"],
    },
    "merge": {
        "label": "Merge danger",
        "levels": ["Two-way door", "Reversible", "Guarded", "Risky", "One-way door"],
    },
    "blast": {
        "label": "Blast radius",
        "levels": ["Contained", "Local", "Module-wide", "Consumers", "System-wide"],
    },
    "security": {
        "label": "Security",
        "levels": ["None", "Low", "Moderate", "High", "Critical"],
    },
    "size": {
        "label": "Size",
        "levels": ["Trivial", "Small", "Moderate", "Large", "Oversized"],
    },
}
FACTOR_ORDER = ("perf", "merge", "blast", "security", "size")

# risk weight of each factor in the total (must sum to 1.0)
WEIGHTS = {"perf": 0.20, "merge": 0.25, "blast": 0.25, "security": 0.25, "size": 0.05}

# synthetic one-liner shown under each meter, per level (overridable by flag)
NOTES = {
    "perf": [
        "No hot path touched; no measurable regression.",
        "Minor cost in cold or low-traffic code.",
        "Measurable regression on a warm path.",
        "Large regression on a hot path; needs a budget.",
        "Severe regression on a critical path.",
    ],
    "merge": [
        "Additive and flag-off; revert in one commit.",
        "Reversible with a small follow-up.",
        "Rollback needs coordination.",
        "Rollback requires data or deploy work.",
        "Breaking change, destructive migration, or API removal.",
    ],
    "blast": [
        "Isolated to a leaf module; no shared surface.",
        "One module and its direct tests.",
        "Shared module used across the codebase.",
        "Consumer-facing behaviour or contract.",
        "Core runtime, layout, or every consumer.",
    ],
    "security": [
        "No new CVEs; security review clean.",
        "New low-severity findings only.",
        "New medium-severity risk; review it.",
        "New high-severity finding; fix first.",
        "Critical finding; do not merge unfixed.",
    ],
    "size": [
        "Trivial diff; quick to review.",
        "Small diff; a normal review.",
        "Moderate diff; needs a careful read.",
        "Large diff; hard to review in one pass.",
        "Oversized; cannot merge without full review.",
    ],
}

# total score (0.00 - 4.00) -> grade index (A..E)
GRADE_LIMITS = (0.75, 1.50, 2.25, 3.00)

# A factor at the top level caps the grade at D: the average alone hides one severe risk
# (a destructive migration with nothing else would average to B).
CAP_LEVEL = MAX_LEVEL
CAP_GRADE = 3                                   # index of D

# The optional fourth line: did the agent that wrote the change follow the repository's
# instruction files? Drawn under the three factors; never part of the grade. rules_scan.py
# measures it. "na" means no agent session log, which is never shown as a 0.
RULES = {
    "label": "Agent rules",
    # a level comes from coverage or from broken rules, so its name fits both
    "levels": ["Followed", "Small gap", "Several gaps", "Large gaps", "Not followed"],
    "notes": [
        "Every rule file read; every rule followed.",
        "Most rule files read, or one minor rule broken.",
        "Half the rule files read, or minor rules broken.",
        "Few rule files read, or a must rule broken.",
        "No rule file read, or must rules broken.",
    ],
    "na_label": "Not scored",
    "na_note": "No agent session log; not scored.",
    "section": "Agent Rules",
}

# ------------------------------------------------- Inter advance widths (em) --
# Widths of Inter Regular from hmtx, used only to emulate CSS text-overflow:
# ellipsis. Unknown characters fall back to 0.62em.
EM_WIDTH = {
    " ": 0.2812, "!": 0.2876, '"': 0.4658, "#": 0.6333, "$": 0.6416, "%": 0.9819,
    "&": 0.644, "'": 0.2998, "(": 0.3647, ")": 0.3647, "*": 0.501, "+": 0.6616,
    ",": 0.2881, "-": 0.46, ".": 0.2881, "/": 0.3604, "0": 0.6309, "1": 0.4067,
    "2": 0.6099, "3": 0.6177, "4": 0.646, "5": 0.5933, "6": 0.6201, "7": 0.5659,
    "8": 0.6187, "9": 0.6201, ":": 0.2881, ";": 0.3018, "<": 0.6616, "=": 0.6616,
    ">": 0.6616, "?": 0.5112, "@": 0.9658, "A": 0.6899, "B": 0.6543, "C": 0.7305,
    "D": 0.7217, "E": 0.6011, "F": 0.5903, "G": 0.7461, "H": 0.7432, "I": 0.2686,
    "J": 0.5708, "K": 0.6719, "L": 0.5654, "M": 0.9033, "N": 0.7534, "O": 0.7646,
    "P": 0.6387, "Q": 0.7646, "R": 0.6436, "S": 0.6416, "T": 0.6455, "U": 0.7441,
    "V": 0.6899, "W": 0.9854, "X": 0.6821, "Y": 0.6787, "Z": 0.6289, "[": 0.3647,
    "\\": 0.3604, "]": 0.3647, "^": 0.4712, "_": 0.4561, "`": 0.3228, "a": 0.5615,
    "b": 0.6123, "c": 0.5713, "d": 0.6123, "e": 0.583, "f": 0.3701, "g": 0.6133,
    "h": 0.5913, "i": 0.2422, "j": 0.2422, "k": 0.5488, "l": 0.2422, "m": 0.876,
    "n": 0.5908, "o": 0.5996, "p": 0.6123, "q": 0.6123, "r": 0.3765, "s": 0.5278,
    "t": 0.3271, "u": 0.5913, "v": 0.562, "w": 0.8184, "x": 0.5459, "y": 0.562,
    "z": 0.5522, "{": 0.4263, "|": 0.3325, "}": 0.4263, "~": 0.6616, "\u2026": 0.8643,
    "\u2014": 1.0, "\u2013": 0.5, "\u2019": 0.2607, "\u2018": 0.2607, "\u201c": 0.4404,
    "\u201d": 0.4404, "\u00b7": 0.2881, "\u2022": 0.5625, "\u00b1": 0.6616,
    "\u00d7": 0.6616, "\u00f7": 0.6616, "\u00e9": 0.583, "\u00e8": 0.583,
    "\u00e0": 0.5615, "\u00e7": 0.5713, "\u00f4": 0.5996, "\u00fb": 0.5913,
    "\u20ac": 0.6665, "\u00a7": 0.5684,
}

FONT_SANS = "Inter, 'Helvetica Neue', Arial, sans-serif"
FONT_MONO = "'IBM Plex Mono', ui-monospace, monospace"

# ------------------------------------------------------------------ geometry
W, H = 800, 244
BORDER, PAD = 1, 24


ROW_H = 44                                  # one factor line, label to caption
ROW_GAP = 6                                 # between factor lines
SCALE_H = 20


def geometry(with_rules: bool = False) -> dict:
    """All layout numbers, derived the same way the CSS box model does.

    The card height follows the number of factors: the grade tile sits in a fixed left
    column, and one row per factor stacks on the right. with_rules adds the Agent rules
    line under a divider; the rest of the card does not move.
    """
    x0 = BORDER + PAD                       # 25
    y0 = BORDER + PAD                       # 25
    header_h = 16
    gap = 20
    body_y = y0 + header_h + gap            # 61
    left_w = 136
    col_gap = 28
    right_x = x0 + left_w + col_gap         # 189
    right_w = W - BORDER - PAD - right_x    # 586

    rows = len(FACTOR_ORDER)
    dims_h = rows * ROW_H + (rows - 1) * ROW_GAP

    tile_h = 104
    left_block_h = tile_h + 8 + SCALE_H + 8 + 14
    body_h = max(dims_h, left_block_h)
    left_y = body_y + max(0, (body_h - left_block_h) // 2)
    scale_y = left_y + tile_h + 8
    risk_labels_y = scale_y + SCALE_H + 8

    divider_y = body_y + body_h + 16
    rules_y = divider_y + 16
    card_h = (rules_y + ROW_H + PAD + BORDER) if with_rules else (body_y + body_h + PAD + BORDER)

    return {
        "card_w": W,
        "card_h": card_h,
        "divider_y": divider_y,
        "rules_y": rules_y,
        "radius": 12,
        "x0": x0,
        "y0": y0,
        "header_h": header_h,
        "body_y": body_y,
        "body_h": body_h,
        "left_w": left_w,
        "right_x": right_x,
        "right_w": right_w,
        "tile_h": tile_h,
        "tile_r": 12,
        "left_y": left_y,
        "scale_y": scale_y,
        "scale_h": SCALE_H,
        "scale_gap": 3,
        "scale_cell_w": (left_w - 4 * 3) / 5,
        "risk_labels_y": risk_labels_y,
        "dim_y": [body_y + i * (ROW_H + ROW_GAP) for i in range(rows)],
        "dim_h": ROW_H,
        "row_h": 20,
        "label_w": 124,
        "meter_x": right_x + 124 + 16,      # 329
        "meter_w": 152,
        "seg_w": 28,
        "seg_h": 10,
        "seg_gap": 3,
        "name_x": right_x + 124 + 16 + 152 + 16,   # 497
        "caption_gap": 6,
        "edge": W - BORDER - PAD,           # 775
    }


GEO = geometry()

# ---------------------------------------------------------------- text utils


def clean(text) -> str:
    """Normalise text: NFC, whitespace to spaces, drop control chars."""
    s = unicodedata.normalize("NFC", "" if text is None else str(text))
    buf = []
    for ch in s:
        if ch in "\t\n\r\v\f":
            buf.append(" ")
        elif unicodedata.category(ch)[0] == "C":
            continue
        else:
            buf.append(ch)
    return " ".join("".join(buf).split())


def esc(text) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def text_w(text: str, size: float, tracking: float = 0.0) -> float:
    return sum(EM_WIDTH.get(ch, 0.62) for ch in text) * size + tracking * len(text)


def fit(text: str, max_w: float, size: float, tracking: float = 0.0) -> str:
    """Truncate like CSS `text-overflow: ellipsis`."""
    if max_w <= 0:
        return ""
    if text_w(text, size, tracking) <= max_w:
        return text
    if text_w("\u2026", size) > max_w:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if text_w(text[:mid].rstrip() + "\u2026", size, tracking) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "\u2026"


# The pull request must carry these three sections, named exactly, in this order. Each factor's
# one-liner points at its section instead of a numbered one, so the card and the body agree.
REQUIRED_SECTIONS = {
    "perf": "Performance",
    "merge": "Merge Danger",
    "blast": "Blast Radius",
    "security": "Security",
}
# `size` is computed from the diff, not claimed in the body, so it has no required section.


NAMED_SECTIONS = set(REQUIRED_SECTIONS.values()) | {RULES["section"]}


def ref_text(section) -> str:
    section = clean(section)
    if not section:
        return ""
    return ("See " + section) if section in NAMED_SECTIONS else ("See Section " + section)


def longest_fit(text: str, max_w: float, size: float) -> int:
    """How many characters of text fit in max_w at size (the card's widest fitting prefix)."""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if text_w(text[:mid], size) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return lo


def validate_notes(notes: dict, sections: dict, rules: dict | None = None) -> None:
    """A one-liner must fit the card whole: the card never crops a sentence. Raises ValueError."""
    problems = []
    lines = [(k, notes[k], sections.get(k)) for k in FACTOR_ORDER]
    if rules is not None:
        lines.append(("rules", rules["note"], rules["section"]))
    for k, note, section in lines:
        ref = ref_text(section)
        avail = GEO["right_w"] - (GEO["caption_gap"] + text_w(ref, 14) if ref else 0)
        note = clean(note)
        if text_w(note, 14) > avail:
            fits = longest_fit(note, avail, 14)
            problems.append(
                "%s note needs %.0f px at 14 px; the card holds %.0f px (%d characters at most): %r"
                % (k, text_w(note, 14), avail, fits, note)
            )
    if problems:
        raise ValueError(
            "the note does not fit the card; write one short sentence:\n  " + "\n  ".join(problems)
        )


# ------------------------------------------------------------------ scoring


def clamp_level(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError("level must be an integer between 0 and %d" % MAX_LEVEL)
    if not 0 <= n <= MAX_LEVEL:
        raise ValueError("level must be between 0 and %d (got %r)" % (MAX_LEVEL, value))
    return n


def total_score(levels: dict) -> float:
    return round(sum(levels[k] * WEIGHTS[k] for k in FACTOR_ORDER), 2)


def grade_for(score: float):
    """Return (letter, index) for a 0..4 score: the bands only, without the cap."""
    idx = 0
    while idx < len(GRADE_LIMITS) and score >= GRADE_LIMITS[idx]:
        idx += 1
    return "ABCDE"[idx], idx


def grade_of(levels: dict):
    """Return (letter, index, capped_by) for three factor levels.

    The weighted score picks a band; any factor at CAP_LEVEL then makes the grade D at best.
    capped_by names the factors at CAP_LEVEL when the cap changed the letter, else [].
    """
    _, idx = grade_for(total_score(levels))
    at_cap = [k for k in FACTOR_ORDER if levels[k] >= CAP_LEVEL]
    if at_cap and idx < CAP_GRADE:
        return "ABCDE"[CAP_GRADE], CAP_GRADE, at_cap
    return "ABCDE"[idx], idx, []


def parse_rules_level(value):
    """--rules takes 0-4, or 'na' when there is no agent session log (never a 0)."""
    if value is None:
        return None
    if str(value).strip().lower() in ("na", "n/a", "none"):
        return "na"
    return clamp_level(value)


def security_checks(review, trivy):
    """The two process checks as {review: bool, trivy: bool} plus the floor they impose.

    Both ran -> 0, one ran -> 2, neither (or not given) -> 3: skipping the checks can never
    yield a clean security grade. Returns None when neither flag was given.
    """
    if review is None and trivy is None:
        return None
    ran = {"review": review == "yes", "trivy": trivy == "yes"}
    count = sum(ran.values())
    floor = 0 if count == 2 else (3 if count == 0 else 2)
    ran["floor"] = floor
    return ran


def rules_line(level, note=None, section=None) -> dict | None:
    """The Agent rules line as render_svg and the JSON need it, or None when not requested."""
    if level is None:
        return None
    if level == "na":
        # no pointer: there is nothing in the pull request to point at
        return {"level": None, "label": RULES["na_label"], "note": note or RULES["na_note"],
                "section": None}
    return {"level": level, "label": RULES["levels"][level], "note": note or RULES["notes"][level],
            "section": section or RULES["section"]}


def build_caption(note: str, section) -> str:
    base = clean(note)
    ref = ref_text(section)
    if not ref:
        return base
    if base and not base.endswith((".", "\u2026", "!", "?")):
        base += "."
    return base + " " + ref


# ------------------------------------------------------------------ render


def _row(add, g, t, dy, label, lv, level_name, note, section):
    """One meter line: label, five segments, level name, then the note and its pointer.
    lv None draws every segment empty (a line that is not scored)."""
    col = RAMP[lv] if lv is not None else None
    base = dy + 10 + 15 * 0.3635
    add(
        '<text x="%s" y="%.2f" font-family="%s" font-size="15" font-weight="600" '
        'fill="%s">%s</text>'
        % (g["right_x"], base, FONT_SANS, t["ink"], esc(label))
    )
    for i in range(5):
        x = g["meter_x"] + i * (g["seg_w"] + g["seg_gap"])
        add(
            '<rect x="%s" y="%.1f" width="%d" height="%d" rx="2" fill="%s"/>'
            % (x, dy + 5, g["seg_w"], g["seg_h"], col if lv is not None and i <= lv else t["empty"])
        )
    add(
        '<text x="%s" y="%.2f" font-family="%s" font-size="15" font-weight="600" '
        'fill="%s">%s</text>'
        % (g["name_x"], base, FONT_SANS, t["ink"] if lv is not None else t["muted"], esc(level_name))
    )

    cap_y = dy + 24 + 10 + 14 * 0.328
    note = clean(note)
    ref = ref_text(section)
    avail = g["right_w"] - (g["caption_gap"] + text_w(ref, 14) if ref else 0)
    note = fit(note, avail, 14)
    add(
        '<text x="%s" y="%.2f" font-family="%s" font-size="14" fill="%s">%s</text>'
        % (g["right_x"], cap_y, FONT_SANS, t["muted"], esc(note))
    )
    if ref:
        add(
            '<text x="%.2f" y="%.2f" font-family="%s" font-size="14" '
            'font-weight="500" fill="%s">%s</text>'
            % (g["right_x"] + text_w(note, 14) + g["caption_gap"], cap_y,
               FONT_SANS, t["ink"], esc(ref))
        )


def render_svg(
    levels: dict,
    notes: dict,
    sections: dict,
    pr: str = "",
    theme: str = "light",
    rules: dict | None = None,
    checks: dict | None = None,
) -> str:
    t = THEMES[theme]
    g = geometry(rules is not None)
    h = g["card_h"]
    pr = clean(pr)
    letter, gi, capped_by = grade_of(levels)

    out = []
    add = out.append

    desc = "PR score %s on an A to E scale. " % letter + " ".join(
        "%s: %s. %s" % (FACTORS[k]["label"], FACTORS[k]["levels"][levels[k]], build_caption(notes[k], sections.get(k)))
        for k in FACTOR_ORDER
    )
    if capped_by:
        desc += " Capped at %s: %s at level %d." % (
            letter, ", ".join(FACTORS[k]["label"].lower() for k in capped_by), CAP_LEVEL)
    if checks is not None:
        desc += " Security checks: review %s, trivy %s." % (
            "ran" if checks["review"] else "not run",
            "ran" if checks["trivy"] else "not run")
    if rules is not None:
        desc += " %s, not part of the grade: %s. %s" % (
            RULES["label"], rules["label"], build_caption(rules["note"], rules["section"]))

    add(
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
        'viewBox="0 0 %d %d" role="img" aria-label="%s">' % (W, h, W, h, esc(desc))
    )
    add("<title>PR score: %s</title>" % letter)
    add("<desc>%s</desc>" % esc(desc))
    add(
        '<rect x="0.5" y="0.5" width="%d" height="%d" rx="%d" fill="%s" stroke="%s"/>'
        % (W - 1, h - 1, g["radius"], t["bg"], t["line"])
    )

    # ---- header
    label = "PR REVIEW SCORE"
    ls = 1.32
    add(
        '<text x="%s" y="%.2f" font-family="%s" font-size="11" font-weight="600" '
        'letter-spacing="%.2f" fill="%s">%s</text>'
        % (g["x0"], g["y0"] + 8 + 11 * 0.3635, FONT_SANS, ls, t["muted"], esc(label))
    )
    if pr:
        pr_max = g["edge"] - (g["x0"] + text_w(label, 11, ls) + 16)
        pr_text = fit(pr, pr_max, 12)
        add(
            '<text x="%s" y="%.2f" text-anchor="end" font-family="%s" font-size="12" '
            'fill="%s">%s</text>'
            % (g["edge"], g["y0"] + 8 + 12 * 0.3635, FONT_MONO, t["muted"], esc(pr_text))
        )

    # ---- grade tile
    ty = g["left_y"]
    add(
        '<rect x="%s" y="%s" width="%d" height="%d" rx="%d" fill="%s"/>'
        % (g["x0"], ty, g["left_w"], g["tile_h"], g["tile_r"], RAMP[gi])
    )
    add(
        '<text x="%.1f" y="%.2f" text-anchor="middle" font-family="%s" '
        'font-size="64" font-weight="700" fill="#ffffff">%s</text>'
        % (g["x0"] + g["left_w"] / 2, ty + g["tile_h"] / 2 + 64 * 0.356, FONT_SANS, letter)
    )

    # ---- A-E scale
    cell_w = g["scale_cell_w"]
    for i, ltr in enumerate("ABCDE"):
        x = g["x0"] + i * (cell_w + g["scale_gap"])
        active = i == gi
        fill = RAMP[i] if active else RAMP[i] + t["alpha"]
        fg = "#ffffff" if active else (RAMP[i] if t["scale_fg"] == "ramp" else t["muted"])
        add(
            '<rect x="%.2f" y="%s" width="%.2f" height="%d" rx="4" fill="%s"/>'
            % (x, g["scale_y"], cell_w, g["scale_h"], fill)
        )
        add(
            '<text x="%.2f" y="%.2f" text-anchor="middle" font-family="%s" '
            'font-size="11" font-weight="700" fill="%s">%s</text>'
            % (x + cell_w / 2, g["scale_y"] + 10 + 11 * 0.3635, FONT_SANS, fg, ltr)
        )
    risk_y = g["risk_labels_y"] + (14 + 10 * 0.3635) / 2
    add(
        '<text x="%s" y="%.2f" font-family="%s" font-size="10" fill="%s">Lower risk</text>'
        % (g["x0"], risk_y, FONT_SANS, t["muted"])
    )
    add(
        '<text x="%s" y="%.2f" text-anchor="end" font-family="%s" font-size="10" '
        'fill="%s">Higher risk</text>'
        % (g["x0"] + g["left_w"], risk_y, FONT_SANS, t["muted"])
    )

    # ---- factor rows
    for k, dy in zip(FACTOR_ORDER, g["dim_y"]):
        lv = levels[k]
        name_txt = FACTORS[k]["levels"][lv]
        _row(add, g, t, dy, FACTORS[k]["label"], lv, name_txt, notes[k], sections.get(k))
        # the two security process checks, drawn after the level name: review / trivy, ran or not
        if k == "security" and checks is not None:
            x = g["name_x"] + text_w(name_txt, 15) + 14
            base = dy + 10 + 15 * 0.3635
            for tag, ran in (("review", checks["review"]), ("trivy", checks["trivy"])):
                txt = "%s %s" % (tag, "ran" if ran else "no")
                add(
                    '<text x="%.1f" y="%.2f" font-family="%s" font-size="11" '
                    'font-weight="600" fill="%s">%s</text>'
                    % (x, base, FONT_SANS, RAMP[0] if ran else RAMP[4], esc(txt))
                )
                x += text_w(txt, 11) + 12

    # ---- Agent rules line: under a divider, with "Not in the grade" where the scale sits
    if rules is not None:
        add(
            '<line x1="%s" y1="%.1f" x2="%s" y2="%.1f" stroke="%s" stroke-width="1"/>'
            % (g["x0"], g["divider_y"] + 0.5, g["edge"], g["divider_y"] + 0.5, t["line"])
        )
        add(
            '<text x="%s" y="%.2f" font-family="%s" font-size="10" fill="%s">Not in the grade</text>'
            % (g["x0"], g["rules_y"] + 10 + 10 * 0.3635, FONT_SANS, t["muted"])
        )
        _row(add, g, t, g["rules_y"], RULES["label"], rules["level"], rules["label"],
             rules["note"], rules["section"])

    add("</svg>")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------- CLI


def _positive_int(value):
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer")
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="pr_score.py",
        description="Render a deterministic PR score card (SVG + PNG).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "levels: 0 = lowest risk, 4 = highest risk\n"
            "  perf      performance impact   0 none .. 4 severe\n"
            "  merge     merge danger         0 two-way door .. 4 one-way door\n"
            "  blast     blast radius         0 contained .. 4 system-wide\n"
            "  security  security            0 none .. 4 critical (Trivy + security review)\n"
            "  size      diff size           0 trivial .. 4 oversized (authored lines)\n\n"
            "notes: one short sentence that fits the card whole; a longer one is an error\n"
            "sections: the pull request must carry ## Performance, ## Merge Danger,\n"
            "  ## Blast Radius and ## Security, in this order; size is computed, not claimed\n\n"
            "examples:\n"
            "  pr_score.py 2 3 1 0 1 -o /tmp/pr-123\n"
            "  pr_score.py 2 3 1 0 1 --body body.md --json\n"
        ),
    )
    ap.add_argument("positional", nargs="*", type=int, metavar="LEVEL",
                    help="perf merge blast security size (shorthand)")
    for k in FACTOR_ORDER:
        ap.add_argument("--" + k, type=int, metavar="N", help="%s level 0-4" % k)
        ap.add_argument("--%s-section" % k, metavar="REF",
                        help="PR section for the %s one-liner" % k)
        ap.add_argument("--%s-note" % k, metavar="TEXT",
                        help="override the %s one-liner" % k)
    ap.add_argument("--security-review", choices=["yes", "no"],
                    help="did the author run /security-review before opening the PR? (shown on the Security row)")
    ap.add_argument("--security-trivy", choices=["yes", "no"],
                    help="did the author run a Trivy scan before opening the PR? (shown on the Security row)")
    ap.add_argument("--rules", metavar="N|na",
                    help="optional Agent rules line, 0-4 or na (no session log); not part of the grade")
    ap.add_argument("--rules-note", metavar="TEXT", help="override the Agent rules one-liner")
    ap.add_argument("--rules-section", metavar="REF",
                    help="PR section for the Agent rules one-liner (default: Agent Rules)")
    ap.add_argument("--section", metavar="REF", help="PR section for every factor (default: the required section names)")
    ap.add_argument("--body", metavar="FILE",
                    help="check a pull request body: ## Performance, ## Merge Danger, ## Blast Radius and ## Security, in order, each filled")
    ap.add_argument("--title", metavar="TEXT", help="top-right label, e.g. acme/api#123")
    ap.add_argument("-o", "--out", metavar="PATH",
                    help="output path without extension, outside any git repository "
                         "(default: pr-score in a new temporary directory)")
    ap.add_argument("--theme", choices=sorted(THEMES), default="light",
                    help="card theme (default: light)")
    ap.add_argument("--width", type=_positive_int, default=2, metavar="N",
                    help="PNG pixel ratio (default: 2)")
    ap.add_argument("--png", action="store_true",
                    help="fail if no PNG renderer is available")
    ap.add_argument("--no-png", action="store_true", help="only write the SVG")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 when the grade is D or E")
    ap.add_argument("--quiet", action="store_true", help="suppress warnings")
    ap.add_argument("--check", action="store_true",
                    help="validate the inputs and exit without writing files")
    ap.add_argument("--version", action="version", version="pr_score.py " + VERSION)
    return ap


def parse_args(argv):
    ap = build_parser()
    args = ap.parse_args(argv)

    for i, k in enumerate(FACTOR_ORDER):
        if i < len(args.positional) and getattr(args, k) is None:
            setattr(args, k, args.positional[i])
        if getattr(args, k) is None:
            ap.error("missing --%s (or positional #%d)" % (k, i + 1))
        try:
            setattr(args, k, clamp_level(getattr(args, k)))
        except ValueError as exc:
            ap.error(str(exc))
    if len(args.positional) > len(FACTOR_ORDER):
        ap.error("too many positional levels (expected %d)" % len(FACTOR_ORDER))
    try:
        args.rules = parse_rules_level(args.rules)
    except ValueError as exc:
        ap.error("--rules: %s, or na" % exc)
    if args.rules is None and (args.rules_note or args.rules_section):
        ap.error("--rules-note and --rules-section need --rules")
    if args.rules == "na" and args.rules_section:
        ap.error("--rules-section has no effect with --rules na: a line that is not scored points nowhere")
    if args.out is not None and not args.out.strip():
        ap.error("--out must not be empty")
    return args


def in_git_work_tree(directory: Path) -> bool:
    """Whether a file written in this directory, which may not exist yet, lands in a git repository."""
    git = shutil.which("git")
    if git is None:
        return False
    while not directory.exists():
        directory = directory.parent
    r = subprocess.run([git, "-C", str(directory), "rev-parse", "--is-inside-work-tree"],
                       capture_output=True, text=True)
    return r.stdout.strip() == "true"


def has_table(body: str) -> bool:
    """A Markdown table: a header row, a separator of dashes, and at least one data row."""
    lines = [l.strip() for l in body.splitlines()]
    for i in range(len(lines) - 1):
        if not lines[i].startswith("|") or "-" not in lines[i + 1]:
            continue
        if not re.match(r"^\|?[ :|-]+\|", lines[i + 1]):
            continue
        for row in lines[i + 2:]:
            if not row.startswith("|"):
                break
            if row.strip("| \t"):
                return True
    return False


def check_body(path, extra_sections=()) -> None:
    """The pull request body must carry the three required sections, named exactly, in order, each with
    content; the Performance section must carry the benchmark table. extra_sections come after them
    (## Agent Rules when the card carries a scored Agent rules line)."""
    text = Path(path).read_text(encoding="utf-8")
    names = list(REQUIRED_SECTIONS.values()) + list(extra_sections)
    spots = []
    for name in names:
        m = re.search(r"(?m)^##[ \t]+" + re.escape(name) + r"[ \t]*$", text)
        if not m:
            spots.append((name, None))
            continue
        nxt = re.search(r"(?m)^##[ \t]+\S", text[m.end():])
        body = text[m.end(): m.end() + (nxt.start() if nxt else len(text))]
        if not body.strip():
            raise ValueError("section %r is empty; it must say what it proves" % name)
        if name == REQUIRED_SECTIONS["perf"] and not has_table(body):
            raise ValueError(
                "## Performance needs the benchmark table: a header row, a separator and at least one "
                "measured row (| Benchmark | Before | After | Delta | n |). If no benchmark was run, run one."
            )
        spots.append((name, m.start()))
    missing = [name for name, at in spots if at is None]
    if missing:
        raise ValueError(
            "the pull request body needs these sections, named exactly: %s (missing: %s)"
            % (", ".join("## " + n for n in names), ", ".join(missing))
        )
    at = [at for _, at in spots]
    if at != sorted(at):
        raise ValueError(
            "the sections must come in this order: %s"
            % ", ".join("## " + n for n in names)
        )


def fonts_available() -> bool:
    fc = shutil.which("fc-match")
    if not fc:
        return True
    try:
        res = subprocess.run([fc, "-f", "%{family}", "Inter"], capture_output=True,
                             text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True
    return "Inter" in res.stdout


def main(argv=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)

    levels = {k: getattr(args, k) for k in FACTOR_ORDER}
    notes = {k: getattr(args, "%s_note" % k) or NOTES[k][levels[k]] for k in FACTOR_ORDER}
    sections = {k: getattr(args, "%s_section" % k) or args.section or REQUIRED_SECTIONS.get(k, "")
                for k in FACTOR_ORDER}
    rules = rules_line(args.rules, args.rules_note, args.rules_section)
    checks = security_checks(args.security_review, args.security_trivy)
    if checks is not None:
        # skipping a pre-open security check cannot yield a clean security grade
        levels["security"] = max(levels["security"], checks["floor"])
        if not args.security_note:      # keep the default note in step with the floored level
            notes["security"] = NOTES["security"][levels["security"]]
    pr = clean(args.title)

    try:
        validate_notes(notes, sections, rules)
        if args.body:
            # a scored Agent rules line points at its section, so the body must carry it
            extra = [RULES["section"]] if rules and rules["section"] == RULES["section"] else []
            check_body(args.body, extra)
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    score = total_score(levels)
    letter, _, capped_by = grade_of(levels)
    summary = "%s  %.2f/4   %s" % (letter, score,
                                   "  ".join("%s=%d" % (k, levels[k]) for k in FACTOR_ORDER))
    if capped_by:
        summary += "   capped by %s" % ", ".join("%s=%d" % (k, levels[k]) for k in capped_by)
    if rules is not None:
        summary += "   rules=%s" % ("na" if rules["level"] is None else rules["level"])
    if checks is not None:
        summary += "   checks=review:%s,trivy:%s" % (
            "yes" if checks["review"] else "no", "yes" if checks["trivy"] else "no")

    if args.check:
        print(summary)
        return 1 if (args.strict and letter in "DE") else 0

    out = Path(args.out or Path(tempfile.mkdtemp(prefix="pr-score-")) / "pr-score")
    if in_git_work_tree(out.parent):
        print("error: %s is inside a git repository; write the card outside it and attach it "
              "to the pull request with gh pr edit --attach" % out, file=sys.stderr)
        return 2

    svg = render_svg(levels, notes, sections, pr, args.theme, rules, checks)

    out.parent.mkdir(parents=True, exist_ok=True)
    svg_path = out.with_suffix(".svg")
    svg_path.write_text(svg, encoding="utf-8")
    written = [str(svg_path)]

    if not args.no_png:
        rsvg = shutil.which("rsvg-convert")
        if rsvg:
            png_path = out.with_suffix(".png")
            try:
                subprocess.run(
                    [rsvg, "-z", str(args.width), "-o", str(png_path), str(svg_path)],
                    check=True, capture_output=True,
                )
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or b"").decode("utf-8", "replace").strip()
                print("error: rsvg-convert failed%s" % (": " + detail if detail else ""),
                      file=sys.stderr)
                return 1
            written.append(str(png_path))
            if not args.quiet and not fonts_available():
                print("warning: Inter is not installed - the PNG will use a fallback font.\n"
                      "         install Inter (fonts.google.com/specimen/Inter) for an "
                      "exact match.", file=sys.stderr)
        elif args.png:
            print("error: --png requested but rsvg-convert is not installed", file=sys.stderr)
            return 1
        elif not args.quiet:
            print("warning: rsvg-convert not found - only the SVG was written",
                  file=sys.stderr)

    caption = {k: build_caption(notes[k], sections[k]) for k in FACTOR_ORDER}
    result = {
        "version": VERSION,
        "grade": letter,
        "score": score,
        "max_score": 4,
        "weights": dict(WEIGHTS),
        "capped_by": capped_by,
        "factors": {
            k: {
                "name": FACTORS[k]["label"],
                "level": levels[k],
                "label": FACTORS[k]["levels"][levels[k]],
                "section": clean(sections[k]) or None,
                "note": caption[k],
            }
            for k in FACTOR_ORDER
        },
        "sections": {k: clean(sections[k]) for k in FACTOR_ORDER},
        "rules": None if rules is None else {
            "name": RULES["label"],
            "level": rules["level"],
            "scored": rules["level"] is not None,
            "label": rules["label"],
            "section": clean(rules["section"]) or None,
            "note": build_caption(rules["note"], rules["section"]),
        },
        "security_checks": None if checks is None else {
            "review_ran": checks["review"], "trivy_ran": checks["trivy"], "floor": checks["floor"],
        },
        "title": pr or None,
        "theme": args.theme,
        "files": written,
    }

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(summary)
        print("wrote " + ", ".join(written))

    if args.strict and letter in "DE":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
