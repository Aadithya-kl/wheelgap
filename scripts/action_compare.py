"""The GitHub Action's compare-to helper (#201): the job summary, the PR comment, and safe log lines.

    python3 scripts/action_compare.py report --diff-json diff.json --exit-code 1 --lockfile uv.lock \\
        --base 1a2b3c4 --base-branch --head 9f8e7d6 --markdown report.md --payload comment.json
    python3 scripts/action_compare.py pick --comments comments.json --login 'github-actions[bot]' --lockfile uv.lock
    python3 scripts/action_compare.py log diff.err

The Action runs this with the runner's own Python, not wheelgap's, so it uses only the standard library and
doesn't import wheelgap.

- `report` writes the Markdown report (for $GITHUB_STEP_SUMMARY) and, with --payload, the JSON body for GitHub's
  comment API: the same report under a hidden marker that names the lockfile (--comment-markdown writes that body as
  Markdown too). When `wheelgap diff --fix` gave a `fix` for a cell, the table has a Fix column (an upgrade, an
  unofficial gap wheel, or none and why) and a "How to fix" list after it with the `how` of each upgrade. Its exit
  code is the step's result: 0 only when `wheelgap diff` exited 0 with a valid report listing nothing, 1 when it
  exited 1 with a valid report listing something, and 2 for anything else (no report, an error, or an exit code that
  disagrees with the report), so the step never passes on a guess.
  Targets `wheelgap diff` didn't compare (its `not_compared`: a Python a lockfile's requires-python leaves out) are
  listed after the counts with the reason, and never count as worse. A Python only the new lockfile leaves out is one
  the change dropped: its paragraph leads with "This change drops Python X.Y support", and the log gets a
  `::warning::` line naming only that version (checked to be one, never other text from the report).
  Gaps `wheelgap diff` didn't count (its `not_counted`, #808: every install that needs them already needed a package
  with no wheel or sdist on that target, its `blocked_targets`) get one paragraph per target after that, naming them in
  a collapsed list, and never count as worse either; a comment whose only gaps are those isn't marked "Resolved.".
- `pick` prints the id of this lockfile's comment from `gh api --paginate` output: the first one by `--login`
  (the token's own identity) whose body starts with the marker. Anyone else's comment is never edited.
- `log` copies wheelgap's stderr to stdout with anything the Actions runner would run as a workflow command
  defused: a line whose first non-blank text is `::`, and `##[` anywhere.

`report` also prints, after the counts, one `::error` annotation per package that got worse or is new with gaps, on its
line (`file` and `line` in the report: the lockfile, or a file it includes) as the plain check's annotations are, naming
the package, its version and targets. A name or version is printed only when it's plain package text (letters, digits
and `._/+!-`), else the annotation says "A package" (or leaves the version out), and the whole line is escaped as
workflow command data either way.

Package names, versions and wheelgap's messages come from the pull request. They reach the log only through `log` and
those annotations, and the report escapes them: every character but ASCII letters, digits, spaces and `-` becomes an
HTML character reference, inside `<code>` in a raw HTML block. Markdown doesn't parse an HTML block, so nothing can
become a table cell, a link or emphasis, and GitHub doesn't turn text inside `<code>` into @mentions or issue links.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote

# As wheelgap's own text output shows each status (check.CELL; a test keeps the two in step).
CELLS = {
    "wheel": "✓",
    "source": "● source",
    "missing": "✗ missing",
    "unknown": "? unknown",
    "n/a": "–",
    "bundled": "✓ bundled",
}
MAX_ESCAPED = 400  # characters of one escaped name, version or target
MAX_MESSAGE = 2_000  # characters of an escaped error message
MAX_COMMENT = 65_536  # GitHub refuses longer comments
MAX_UNCHECKED = 20  # names listed as unchecked
MARKER = "<!-- wheelgap-compare lockfile={} -->"
# fix.REASON_TEXT and fix.RESOLVE_NOTE, as --fix words them (a test keeps them in step).
FIX_REASONS = {
    "no_newer_release": "no newer release has a wheel",
    "loses_wheel": "every newer release with a wheel drops one it has elsewhere",
    "uv_may_fork": "every newer release with a wheel drops one it has on another Python",
    "no_binary": "--no-binary, so pip uses no wheel for it",
    "held_back": "another package's requirement on it rules out the newer release with a wheel",
}
RESOLVE_NOTE = "wheelgap doesn't resolve dependencies: the rest of them must allow these releases."
GAP_WHEEL_NOTE = (
    "Gap wheels are unofficial: built by wheelgap from the PyPI sdist, not by the package's maintainers "
    '(<a href="https://wheelgap.github.io/wheelgap/recipes/#installing-from-the-gap-wheel-index">how to use them</a>).'
)
SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
PYTHON = re.compile(r"[0-9]{1,2}\.[0-9]{1,3}t?")  # a target Python as wheelgap labels it: 3.13, 3.14t


def esc(text: object, limit: int = MAX_ESCAPED) -> str:
    """`text` as inert HTML of at most `limit` characters (then `…`): letters, digits, spaces and `-` as they
    are, everything else as `&#N;`. Control and format characters (line breaks, bidi overrides) are shown as
    `\\uXXXX` instead, so they can't reorder or split what's around them."""
    out: list[str] = []
    size = 0
    for ch in str(text):
        if ch.isascii() and (ch.isalnum() or ch in " -"):
            piece = ch
        elif unicodedata.category(ch).startswith("C"):
            piece = "".join(f"&#{ord(c)};" for c in f"\\u{ord(ch):04x}")
        else:
            piece = f"&#{ord(ch)};"
        if size + len(piece) > limit:
            out.append("…")
            break
        out.append(piece)
        size += len(piece)
    return "".join(out)


def code(text: object, limit: int = MAX_ESCAPED) -> str:
    return f"<code>{esc(text, limit)}</code>"


def versions(vs: list) -> str:
    return ", ".join(code(v) for v in vs) if vs else "?"


def cell(side: dict, prefix: str = "") -> str:
    status = side.get(f"{prefix}status")
    if status == "skipped":
        return f"skipped ({code(side.get(f'{prefix}skip_reason', '?'))})"
    if isinstance(status, str) and status in CELLS:
        return CELLS[status]
    return code(status)


def name_cell(pkg: dict, target: str) -> str:
    """The package's name, with the direct dependency that brings it in on this target, as `wheelgap diff` words it."""
    name = code(pkg.get("name"))
    direct = pkg.get("direct")
    via = direct.get(target) if isinstance(direct, dict) else None
    if isinstance(via, list) and via and all(isinstance(v, str) for v in via):
        name += f" (via {code(via[0])}{f' +{len(via) - 1}' if len(via) > 1 else ''})"
    return name


def fix_cell(fix: object) -> str:
    """One cell's way out, from `wheelgap diff --fix --json`'s `fix` (fix.to_json), in --fix's words."""
    if not isinstance(fix, dict):
        return ""  # an unknown or skipped cell: --fix has no answer for it
    kind = fix.get("kind")
    if kind == "upgrade":
        text = f"upgrade to {code(fix.get('version'))}"
        if fix.get("prerelease") is True:
            text += " (a pre-release)"
        c = fix.get("constraint")
        if isinstance(c, dict) and c.get("allows") is False and isinstance(c.get("requirements"), list):
            reqs = ", ".join(code(r) for r in c["requirements"])
            if c.get("via") == "constraint":
                text += f" (needs {reqs} in the -c constraints of {code(c.get('file'))} relaxed)"
            else:
                text += f" (needs {code(c.get('file'))}'s {reqs} relaxed)"
        if isinstance(fix.get("gap_wheel"), dict):
            text += "; if you can't, an unofficial gap wheel"
        return text
    if kind == "gap_wheel":
        return f"an unofficial gap wheel: {code(fix.get('wheel'))}"
    if kind == "none":
        reason = fix.get("reason")
        if reason == "not_looked_up":
            return "newer releases weren't looked up (the log says why)"
        text = f"no fix yet: {esc(FIX_REASONS[reason]) if reason in FIX_REASONS else code(reason)}"
        if fix.get("abi3_only") is True:
            text += "; only abi3 wheels, which free-threaded Python can't use"
        return text
    return code(kind)


def has_fixes(data: dict) -> bool:
    """Whether `wheelgap diff --fix` gave a way out for any cell, so the table gets its Fix column."""
    return any(
        isinstance(side.get("fix"), dict) for pkg in data["worse"] + data["new"] for side in pkg["targets"].values()
    )


def how_html(how: str, parts: object) -> str:
    """A `how`, each name, file and command in its own <code> and the prose around them plain, from its
    `how_parts`; all of it in one <code> when they're missing or don't spell `how`."""
    pieces = parts if isinstance(parts, list) else []
    if (
        not all(isinstance(p, dict) and isinstance(p.get("text"), str) for p in pieces)
        or "".join(p["text"] for p in pieces) != how
        or len(how) > MAX_MESSAGE
    ):
        return code(how, MAX_MESSAGE)
    return "".join(
        code(p["text"], MAX_MESSAGE) if p.get("code") is True else esc(p["text"], MAX_MESSAGE) for p in pieces
    )


def how_lines(data: dict) -> list[str]:
    """After the table: what to run or change for each upgrade (--fix's `how`, once each), and the notes --fix adds."""
    hows: dict[str, str] = {}
    gap_wheels = False
    for pkg in data["worse"] + data["new"]:
        for side in pkg["targets"].values():
            fix = side.get("fix")
            if not isinstance(fix, dict):
                continue
            how = fix.get("how")
            if fix.get("kind") == "upgrade" and isinstance(how, str) and how not in hows:
                hows[how] = how_html(how, fix.get("how_parts"))
            gap_wheels = gap_wheels or fix.get("kind") == "gap_wheel" or isinstance(fix.get("gap_wheel"), dict)
    items = [f"<li>{shown}</li>" for shown in hows.values()]
    if hows:
        items.append(f"<li>{esc(RESOLVE_NOTE)}</li>")
    if gap_wheels:
        items.append(f"<li>{GAP_WHEEL_NOTE}</li>")
    return ["", "<p>How to fix:</p>", "<ul>", *items, "</ul>"] if items else []


def rows(data: dict, *, suggestions: bool = False, fixes: bool = False) -> list[str]:
    """One table row per package and target that got worse, then the new packages' gaps; with `fixes`, each row
    ends with its Fix cell."""
    out = []
    span = 4 if fixes else 3

    def fixed(side: dict) -> str:
        return f"<td>{fix_cell(side.get('fix'))}</td>" if fixes else ""

    for pkg in data["worse"]:
        old, new = versions(pkg.get("old_versions", [])), versions(pkg.get("new_versions", []))
        version = new if old == new else f"{old} → {new}"
        for target, side in pkg["targets"].items():
            out.append(
                f"<tr><td>{name_cell(pkg, target)}</td><td>{version}</td><td>{code(target)}</td>"
                f"<td>{cell(side, 'old_')} → {cell(side, 'new_')}</td>{fixed(side)}</tr>"
            )
        lines = pkg.get("suggestions") if suggestions else None
        if isinstance(lines, list):
            hint = "; ".join(line for line in lines if isinstance(line, str))
            if hint:
                out.append(f'<tr><td></td><td colspan="{span}">{code(hint, MAX_MESSAGE)}</td></tr>')
    for pkg in data["new"]:
        version = f"(new) {versions(pkg.get('versions', []))}"
        for target, side in pkg["targets"].items():
            out.append(
                f"<tr><td>{name_cell(pkg, target)}</td><td>{version}</td><td>{code(target)}</td>"
                f"<td>(new) → {cell(side)}</td>{fixed(side)}</tr>"
            )
    return out


def counts(n_worse: int, n_new: int, compared: bool = True, partial: bool = False) -> str:
    """As `wheelgap diff` words its last line: `compared` False when every target was left out, `partial` when some
    were."""
    if not compared:
        return "Nothing was compared."
    if not n_worse and not n_new:
        return "Nothing got worse on the compared targets." if partial else "Nothing got worse."
    parts = []
    if n_worse:
        parts.append(f"{n_worse} package{'s' * (n_worse != 1)} got worse")
    if n_new:
        parts.append(f"{n_new} new package{'s' * (n_new != 1)} {'has' if n_new == 1 else 'have'} gaps")
    return ", ".join(parts) + "."


def _valid(data: object) -> bool:
    """A `wheelgap diff --json` report: `worse` and `new` lists of packages with per-target dicts."""
    if not isinstance(data, dict) or not isinstance(data.get("worse"), list) or not isinstance(data.get("new"), list):
        return False
    for pkg in data["worse"] + data["new"]:
        if not isinstance(pkg, dict) or not isinstance(pkg.get("targets"), dict) or not pkg["targets"]:
            return False
        if not all(isinstance(side, dict) for side in pkg["targets"].values()):
            return False
        if not all(isinstance(pkg.get(k, []), list) for k in ("versions", "old_versions", "new_versions")):
            return False
    if not isinstance(data.get("unchecked", []), list) or not isinstance(data.get("not_compared", []), list):
        return False
    if not isinstance(data.get("not_counted", []), list) or not isinstance(data.get("blocked_targets", []), list):
        return False
    if not all(isinstance(e, dict) and isinstance(e.get("targets"), dict) for e in data.get("not_counted", [])):
        return False
    if not all(
        isinstance(e, dict)
        and isinstance(e.get("target"), str)
        and isinstance(e.get("blockers"), list)
        and e["blockers"]
        and all(isinstance(name, str) for name in e["blockers"])
        for e in data.get("blocked_targets", [])
    ):
        return False
    return all(
        isinstance(entry, dict)
        and isinstance(entry.get("target"), str)
        and isinstance(entry.get("reason"), str)
        and isinstance(entry.get("python", ""), str)
        and isinstance(entry.get("sides", []), list)
        for entry in data.get("not_compared", [])
    )


def dropped(entry: dict) -> bool:
    """A target only the new lockfile leaves out: the change dropped its Python (not a move to a new Python)."""
    return entry.get("sides") == ["new"] and not entry.get("moved")


def moved(entry: dict) -> bool:
    """A target on the Python the change moved to (#870), which the new lockfile's requires-python leaves out."""
    return entry.get("sides") == ["new"] and entry.get("moved") is True


def moved_pythons(data: dict) -> list[str]:
    """The Pythons the change moved to that the new lockfile leaves out, once each."""
    return list(dict.fromkeys(str(entry.get("python", "?")) for entry in data.get("not_compared", []) if moved(entry)))


def interpreter_text(data: dict) -> str:
    """The line saying the two sides ran on different Pythons or images (diff's `interpreter`, #870), or "". Its
    values come from the pull request's files, so each is escaped, and a malformed entry is left out."""
    info = data.get("interpreter")
    if not isinstance(info, dict):
        return ""
    sides = [info.get("old"), info.get("new")]
    if not all(isinstance(side, dict) for side in sides):
        return ""
    old, new = sides
    images = [side.get("image") for side in sides]
    if all(isinstance(image, str) and image for image in images) and images[0] != images[1]:
        what = f"from {code(images[0])} to {code(images[1])}"
    else:
        pythons = [side.get("pythons") for side in sides]
        if not all(isinstance(ps, list) and ps and all(isinstance(p, str) for p in ps) for ps in pythons):
            return ""
        what = " to ".join(f"Python {', '.join(code(p) for p in ps[:MAX_UNCHECKED])}" for ps in pythons)
        what = f"from {what}"
    where = {side.get("from") for side in sides if isinstance(side.get("from"), str)}
    said = f" (read from {' and '.join(sorted(esc(w) for w in where))})" if where else ""
    return (
        f"<p>This change moves {what}{said}, so each side is checked on its own Python: a package that has no wheel "
        "for the new one counts as worse.</p>"
    )


def dropped_pythons(data: dict) -> list[str]:
    """The Pythons the change dropped, once each, from the `python` of each dropped target."""
    return list(
        dict.fromkeys(str(entry.get("python", "?")) for entry in data.get("not_compared", []) if dropped(entry))
    )


def compared(data: dict) -> bool:
    """False only when the report says it left out every target it was given (`not_compared`)."""
    targets = data.get("targets")
    labels = [t.get("label") for t in targets if isinstance(t, dict)] if isinstance(targets, list) else []
    left_out = [entry.get("target") for entry in data.get("not_compared", [])]
    return not labels or any(label not in left_out for label in labels)


def not_compared_lines(data: dict) -> list[str]:
    """The targets `wheelgap diff` left out, grouped by its reason: a note, not a failure. The Pythons the change
    dropped come first, each said as the change's doing."""

    def names(targets: list[str]) -> str:
        shown = ", ".join(code(t) for t in targets[:MAX_UNCHECKED])
        return shown + (f" and {len(targets) - MAX_UNCHECKED} more" if len(targets) > MAX_UNCHECKED else "")

    drops: dict[tuple[str, str], list[str]] = {}
    other: dict[str, list[str]] = {}
    moves: dict[str, list[str]] = {}
    unpaired: list[str] = []
    for entry in data.get("not_compared", []):
        if dropped(entry):
            drops.setdefault((str(entry.get("python", "?")), entry["reason"]), []).append(entry["target"])
        elif moved(entry):
            moves.setdefault(entry["reason"], []).append(entry["target"])
        elif entry.get("unpaired") is True:
            unpaired.append(entry["target"])
        else:
            other.setdefault(entry["reason"], []).append(entry["target"])
    out = [
        f"<p><b>The new lockfile isn't made for the Python this change moves to.</b> {code(reason, MAX_MESSAGE)}, so "
        f"installing it there fails. Not compared: {names(targets)}.</p>"
        for reason, targets in moves.items()
    ]
    out += [
        f"<p><b>This change drops Python {esc(python)} support.</b> {code(reason, MAX_MESSAGE)}, so installing the "
        f"new lock there now fails. Not compared: {names(targets)}; the drop doesn't count as worse.</p>"
        for (python, reason), targets in drops.items()
    ]
    if unpaired:
        out.append(
            f"<p>Not compared: {names(unpaired)}. The base side has no target on that platform to compare with, so "
            "nothing there counts as worse.</p>"
        )
    for reason, targets in other.items():
        out.append(
            f"<p>Not compared: {names(targets)}. {code(reason, MAX_MESSAGE)}: a lock isn't made for a Python outside "
            "its requires-python, so nothing there counts as worse.</p>"
        )
    return out


def not_counted_lines(data: dict) -> list[str]:
    """Per target, the gaps `wheelgap diff` showed but didn't count (`not_counted`, #808): every install that needs
    them already needed a package with no wheel or sdist there (`blocked_targets`). The packages are named in a
    collapsed list."""

    def joined(names: list[str], word: str) -> str:
        return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {word} {names[-1]}"

    out = []
    for entry in data.get("blocked_targets", []):
        listed = [pkg for pkg in data.get("not_counted", []) if entry["target"] in pkg["targets"]]
        blockers = [code(name) for name in entry["blockers"][:MAX_UNCHECKED]]
        if len(entry["blockers"]) > MAX_UNCHECKED:
            blockers.append(f"{len(entry['blockers']) - MAX_UNCHECKED} more")
        n = len(listed)
        names = ", ".join(code(pkg.get("name", "?")) for pkg in listed[:MAX_UNCHECKED])
        if n > MAX_UNCHECKED:
            names += f" and {n - MAX_UNCHECKED} more (<code>wheelgap diff</code> lists them all)"
        out += [
            f"<p>Not counted on {code(entry['target'])}: {n} package{'s' * (n != 1)} with gaps behind "
            f"{joined(blockers, 'and')}. Every install there that needs them already needed {joined(blockers, 'or')}, "
            "which has no wheel or sdist there in either lockfile, so it couldn't be installed before this change "
            "either.</p>",
            f"<details><summary>The {n} package{'s' * (n != 1)}</summary><p>{names}</p></details>",
        ]
    return out


def load(path: str, exit_code: int) -> tuple[dict | None, str]:
    """The diff's report when it and the exit code agree, else None and why not (escaped)."""
    diff = "<code>wheelgap diff</code>"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None, f"{diff} exited {int(exit_code)} without a report; the log says why."
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return None, f"{diff} couldn't compare them: {code(data['error'].get('message', '?'), MAX_MESSAGE)}"
    if not _valid(data):
        return None, f"{diff} exited {int(exit_code)} and printed something other than its report."
    if "running_python" in data:
        # Neither side named a Python, so the runner's own was checked: a pass would say nothing about where the
        # project runs, and a Python bump would go unseen (#870). Fixed text only; the version isn't quoted.
        return None, (
            "no Python to check: <code>args</code> has no <code>-p</code> or <code>--dockerfile</code>, and "
            "wheelgap found no Python it can read in a <code>.python-version</code> beside the lockfile or in "
            "<code>python</code> under <code>[tool.wheelgap]</code>, so only the runner's own Python would be "
            "checked. Add one of those (<code>-p 3.13</code> is the quickest)."
        )
    listed = bool(data["worse"] or data["new"])
    if exit_code not in (0, 1) or listed != (exit_code == 1):
        return None, f"{diff} exited {int(exit_code)}, which doesn't match its report, so neither is trusted."
    return data, ""


def report(
    data: dict | None,
    problem: str,
    lockfile: str,
    base: str,
    base_branch: bool = False,
    head: str = "",
    budget: int = MAX_COMMENT,
    *,
    suggestions: bool = False,
    comment: bool = False,
) -> str:
    """The Markdown report, at most `budget` characters. `comment`: the pull request comment's wording, which only
    replaces an earlier comment when nothing got worse, so it says the gaps are resolved."""
    at = f" at {code(head)}" if head else ""
    if base_branch:
        with_ = f"the base branch ({code(base)})" if base else "the base branch"
    else:
        with_ = code(base)
    compared_with = f"Compared {code(lockfile)}{at} with {with_}."
    header = ["### wheelgap diff", ""]
    if data is None:
        return "\n".join([*header, f"<p>{compared_with} The check couldn't run: {problem}</p>", ""])
    listed = bool(data["worse"] or data["new"])
    # Gaps that are only not counted (#808) aren't a fix of what the comment reported: no "Resolved." for them.
    resolved = "<b>Resolved.</b> " if comment and not listed and not data.get("not_counted") else ""
    said = counts(len(data["worse"]), len(data["new"]), compared(data), bool(data.get("not_compared")))
    header.append(f"<p>{resolved}{compared_with} {said}</p>")
    if moved_to := interpreter_text(data):
        header += ["", moved_to]
    if skipped := not_compared_lines(data):
        header += ["", *skipped]
    if excused := not_counted_lines(data):
        header += ["", *excused]
    footer = [""]
    unchecked = data.get("unchecked", [])
    if unchecked:
        names = ", ".join(code(n) for n in unchecked[:MAX_UNCHECKED])
        if len(unchecked) > MAX_UNCHECKED:
            names += f" and {len(unchecked) - MAX_UNCHECKED} more"
        footer = ["", f"<p>Couldn't check at the same version on either side: {names}</p>", ""]
    fixes = has_fixes(data)
    table = rows(data, fixes=fixes)
    if not table:
        return "\n".join(header + footer)
    fix_th = "<th>Fix</th>" if fixes else ""
    head_rows = ["", "<table>", f"<tr><th>Package</th><th>Version</th><th>Target</th><th>Status</th>{fix_th}</tr>"]
    more_row = f'<tr><td colspan="{5 if fixes else 4}">and {{}} more rows</td></tr>'
    # Room for the joins, the closing tag and the "more rows" line, whose count has at most 7 digits.
    size = sum(len(line) + 1 for line in header + head_rows + footer) + len("</table>") + len(more_row) + 10
    shown = []
    for row in table:
        if size + len(row) + 1 > budget:
            break
        shown.append(row)
        size += len(row) + 1
    after: list[str] = []
    if len(shown) < len(table):
        shown.append(more_row.format(len(table) - len(shown)))
    else:
        # Every comparison row fit: then how to fix them, then the optional release hints, each only if it fits.
        how = how_lines(data) if fixes else []
        if size + sum(len(line) + 1 for line in how) <= budget:
            after = how
            size += sum(len(line) + 1 for line in how)
        if suggestions:
            with_hints = rows(data, suggestions=True, fixes=fixes)
            extra = sum(len(row) + 1 for row in with_hints) - sum(len(row) + 1 for row in table)
            if size + extra <= budget:
                shown = with_hints
    return "\n".join(header + head_rows + shown + ["</table>"] + after + footer)


def marker(lockfile: str) -> str:
    """The hidden marker that finds this lockfile's comment again: the path percent-encoded, `-` included, so
    it can't close the HTML comment."""
    return MARKER.format(quote(lockfile, safe="/._").replace("-", "%2D"))


def comments(text: str) -> list:
    """The comments in `gh api --paginate` output: one JSON array per page, one after the other."""
    found: list = []
    decoder = json.JSONDecoder()
    i = 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i == len(text):
            return found
        page, i = decoder.raw_decode(text, i)
        if not isinstance(page, list):
            raise ValueError("not a list of comments")
        found += page


def pick(listing: list, login: str, lockfile: str) -> int | None:
    """The id of the first comment by `login` whose body starts with this lockfile's marker."""
    start = marker(lockfile)
    for c in listing:
        if not isinstance(c, dict) or not isinstance(c.get("user"), dict) or not isinstance(c.get("id"), int):
            continue
        author = c["user"].get("login")
        body = c.get("body")
        if isinstance(author, str) and author.lower() == login.lower() and isinstance(body, str):
            if body.startswith(start):
                return c["id"]
    return None


# --github-annotations' words for each gap status (github.GAP_WORDS), plus skipped; worst first.
GAP_WORDS = {
    "missing": ("can't install", "can't install on"),
    "unknown": ("couldn't be checked", "couldn't be checked on"),
    "source": ("builds from source", "builds from source on"),
    "skipped": ("isn't checked", "isn't checked on"),
}
ANNOTATION_LIMIT = 10  # GitHub shows at most 10 error annotations per step
PLAIN = re.compile(r"[A-Za-z0-9._/+!-]{1,100}")  # a name or version safe to print as it is
PLAIN_TARGET = re.compile(r"[A-Za-z0-9._ -]{1,60}")  # a target label: linux-x86_64, 3.14t win-arm64


def escape_data(text: str) -> str:
    """As github.escape_data: workflow command data with `%`, CR and LF escaped."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def plain(text: object, pattern: re.Pattern = PLAIN) -> str | None:
    return text if isinstance(text, str) and pattern.fullmatch(text) else None


def annotation_file(lockfile: str) -> str | None:
    """The lockfile's path as GitHub wants it for an annotation (github.relative_path): relative to GITHUB_WORKSPACE,
    with forward slashes. None outside it."""
    base = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    try:
        return Path(lockfile).resolve().relative_to(Path(base).resolve()).as_posix()
    except (OSError, ValueError):
        return None


def annotation(pkg: dict, change: str, lockfile: str) -> str:
    """One `::error` for a package `wheelgap diff` counted: `change` is "worse" or "new". It goes on the line the
    report gives (`file`, relative to the lockfile's folder, and `line`), else names the lockfile without a line."""
    name = plain(pkg.get("name"))
    if change == "worse":
        old, new = pkg.get("old_versions", []), pkg.get("new_versions", [])
    else:
        old, new = [], pkg.get("versions", [])
    shown = [plain(v) for v in new]
    version = ", ".join(v for v in shown if v) if new and all(shown) else ""
    was = [plain(v) for v in old]
    if change == "worse" and old and all(was) and old != new and version:
        version = f"{', '.join(v for v in was if v)} -> {version}"
    what = f"{name} {version}".strip() if name else "A package"
    by_status: dict[str, list[str]] = {}
    for target, side in pkg["targets"].items():
        status = side.get("new_status" if change == "worse" else "status")
        by_status.setdefault(status if status in GAP_WORDS else "unknown", []).append(
            plain(target, PLAIN_TARGET) or "a target"
        )
    parts = "; ".join(f"{GAP_WORDS[s][1]} {', '.join(by_status[s])}" for s in GAP_WORDS if s in by_status)
    how = "got worse in this change: it now" if change == "worse" else "is new in this change and"
    message = f"{what} {how} {parts}."
    fixes = [side.get("fix") for side in pkg["targets"].values()]
    upgrades = {plain(f.get("version")) for f in fixes if isinstance(f, dict) and f.get("kind") == "upgrade"}
    if len(upgrades) == 1 and (to := upgrades.pop()) and all(isinstance(f, dict) for f in fixes):
        message += f" Upgrading to {to} fixes it: the job summary says how."
    else:
        message += " The job summary has the details."
    file, line = annotation_file(lockfile), None
    where, number = pkg.get("file"), pkg.get("line")
    if isinstance(where, str) and where and "\0" not in where and type(number) is int and number > 0:
        # A -r include can be anywhere, so it's annotated only inside the workspace, as the lockfile is.
        if (included := annotation_file(os.path.join(os.path.dirname(lockfile), where))) is not None:
            file, line = included, number
    props = [("file", file), ("line", line)]
    props.append(("title", f"{what}: {GAP_WORDS[next(s for s in GAP_WORDS if s in by_status)][0]}"))
    head = ",".join(f"{key}={escape_property(str(value))}" for key, value in props if value)
    return f"::error {head}::{escape_data(message)}"


def annotations(data: dict, lockfile: str) -> list[str]:
    """An `::error` on its lockfile line for each package that got worse or is new with gaps, at most
    ANNOTATION_LIMIT: past that, the last one says how many more there are."""
    entries = [(pkg, "worse") for pkg in data["worse"]] + [(pkg, "new") for pkg in data["new"]]
    shown = entries if len(entries) <= ANNOTATION_LIMIT else entries[: ANNOTATION_LIMIT - 1]
    out = [annotation(pkg, change, lockfile) for pkg, change in shown]
    if more := len(entries) - len(shown):
        what = f"{more} more packages got worse or are new with gaps"
        title = escape_property(f"wheelgap: {what}")
        out.append(f"::error title={title}::{escape_data(what)}; the job summary lists them all.")
    return out


_LEADING = re.compile(r"^(?:\s|\ufeff|\x1b\[[0-9;]*m)*")


def defuse(line: str) -> str:
    """`line` with nothing the Actions runner reads as a workflow command: it acts on a line whose first
    non-whitespace text is `::` and on `##[` anywhere (actions/runner's ActionCommand.TryParseV2 and TryParse).
    Colour codes and a byte order mark are skipped too, to be safe."""
    line = line.replace("##[", "#\\#[")
    start = _LEADING.match(line).end()  # type: ignore[union-attr]
    if line.startswith("::", start):
        line = line[: start + 1] + "\\" + line[start + 1 :]
    return line


def safe_log(text: str) -> str:
    # The runner splits lines at LF, CR and CRLF.
    return "\n".join(defuse(line) for line in re.split(r"\r\n|\r|\n", text))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("report", help="write the report; exit 0, 1 or 2 as the step should")
    r.add_argument("--diff-json", help="what `wheelgap diff --json` printed")
    r.add_argument("--exit-code", type=int, default=2, help="wheelgap diff's exit code")
    r.add_argument("--problem", help="diff didn't run: report this reason instead")
    r.add_argument("--lockfile", required=True)
    r.add_argument("--base", default="", help="the git ref or commit the lockfile was compared with")
    r.add_argument("--base-branch", action="store_true", help="--base is the pull request's base commit")
    r.add_argument("--head", default="", help="the commit checked, shown in the report")
    r.add_argument("--markdown", required=True, help="write the report here")
    r.add_argument("--payload", help="also write the comment API's JSON body here")
    r.add_argument("--comment-markdown", help="also write the comment's body here, as Markdown")
    k = sub.add_parser("pick", help="print the id of this lockfile's comment, if there is one")
    k.add_argument("--comments", required=True, help="what `gh api --paginate` printed")
    k.add_argument("--login", required=True, help="the token's identity: only its comments are edited")
    k.add_argument("--lockfile", required=True)
    g = sub.add_parser("log", help="print a file with workflow commands defused")
    g.add_argument("path")
    args = p.parse_args(argv)
    try:
        return run(args)
    except Exception as e:  # never a traceback in the log: it could quote the pull request's text
        print(f"wheelgap: the compare-to helper failed ({type(e).__name__})", file=sys.stderr)
        return 3


def run(args: argparse.Namespace) -> int:
    if args.command == "log":
        # UTF-8 whatever the runner's code page (cp1252 on Windows), so no message is lost to an encoding error.
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        with open(args.path, encoding="utf-8", errors="replace", newline="") as f:
            text = f.read()
        if text:
            print(safe_log(text.removesuffix("\n").removesuffix("\r")))
        return 0
    if args.command == "pick":
        with open(args.comments, encoding="utf-8") as f:
            found = pick(comments(f.read()), args.login, args.lockfile)
        if found is not None:
            print(found)
        return 0

    head = args.head if SHA.match(args.head) else ""
    if args.problem is not None or args.diff_json is None:
        data, problem = None, esc(args.problem or "no report", MAX_MESSAGE)
    else:
        data, problem = load(args.diff_json, args.exit_code)
    budget = MAX_COMMENT - len(marker(args.lockfile)) - 1
    text = report(data, problem, args.lockfile, args.base, args.base_branch, head[:7], budget)
    with open(args.markdown, "w", encoding="utf-8") as f:
        f.write(text)
    if args.payload or args.comment_markdown:
        body = report(
            data, problem, args.lockfile, args.base, args.base_branch, head[:7], budget, suggestions=True, comment=True
        )
        body = f"{marker(args.lockfile)}\n{body}"
        if args.payload:
            with open(args.payload, "w", encoding="utf-8") as f:
                json.dump({"body": body}, f)
        if args.comment_markdown:
            with open(args.comment_markdown, "w", encoding="utf-8") as f:
                f.write(body)
    # Counts, then the annotations: names and versions in the log could be read as workflow commands, so they're
    # only printed as plain package text, inside an annotation's escaped data.
    if data is None:
        print("wheelgap: couldn't compare the lockfiles; the job summary and the log above say why.")
        return 2
    left_out = len(data.get("not_compared", []))
    skipped = f" {left_out} target{'s' * (left_out != 1)} not compared." if left_out else ""
    said = counts(len(data["worse"]), len(data["new"]), compared(data), left_out > 0)
    print(f"wheelgap: {said}{skipped} The job summary has the details.")
    for line in annotations(data, args.lockfile):
        print(line)
    for python in moved_pythons(data):
        # As for a dropped Python: fixed text and a checked version only.
        what = f"Python {python}" if PYTHON.fullmatch(python) else "a new target Python"
        print(
            f"::warning::wheelgap: This change moves to {what}, which the new lockfile isn't made for, so installing "
            "it there fails. The job summary has the details."
        )
    for python in dropped_pythons(data):
        # A workflow command on purpose, so it can't be missed: fixed text and a version checked to be one, never
        # the reason (it quotes the pull request's lockfile).
        what = f"Python {python}" if PYTHON.fullmatch(python) else "a target Python"
        print(
            f"::warning::wheelgap: This change drops {what} support: the new lockfile's requires-python leaves it "
            "out. The job summary has the details."
        )
    return 1 if data["worse"] or data["new"] else 0


if __name__ == "__main__":
    sys.exit(main())
