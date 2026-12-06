"""Compare two lockfiles, or two pinned releases with --deps: which packages got worse, and which new ones have gaps.

    wheelgap diff old/uv.lock uv.lock -p 3.13 -t linux-aarch64,musl-aarch64
    python -m wheelgap.diff old/uv.lock uv.lock -p 3.13 -t linux-aarch64 --json

Both sides are checked with `check_lockfile()` and packages are matched by canonical name. Exit 1 if
anything got worse (a new package with a gap counts), 0 otherwise, and 2 on bad input.

How statuses rank, per target:

- `wheel`, `bundled` and `n/a` are all fine and rank the same; `source` is worse than them, and `missing`
  is worse than `source`.
- `unknown` (the package couldn't be checked) isn't on that scale, because it says nothing about what pip
  would do. So a change is never called "not worse" on a guess: anything → `unknown` is worse, and
  `unknown` → `source` or `missing` is worse too. Only `unknown` → `wheel`, `bundled` or `n/a` is not.
  `unknown` on both sides counts as worse if the version changed; at the same version it's unchanged, and a
  note on stderr names those packages.
- A package installed from somewhere wheelgap doesn't check (git, a path, a URL, an editable install or a
  private index) is "skipped" on that target and treated like `unknown`: anything → skipped is worse, and
  skipped → `source` or `missing` is too. Skipped on both sides is unchanged. A new skipped package counts as
  a new gap, except a uv `virtual` project, which installs nothing. This is decided per target, so a uv.lock
  fork or marker split that is checked on one target and skipped on another is compared target by target.
- A requirements-file path with no name (`./pkg`, or `-e ./pkg` without `#egg=`) is matched by its path, not
  a package name: `ranged==1.5` → `./ranged` shows `./ranged` as a new gap (still exit 1), not as `ranged`.
- A package listed more than once (a uv.lock fork) takes its worst status on each target, with `unknown`
  beating `missing`, and ignoring `n/a` unless every entry is `n/a`.
- A target whose Python either lockfile's requires-python leaves out isn't compared, and a note says so: the lock
  isn't made for that Python (uv keeps only the wheels its range can use, and packages from another index can't be
  looked up again), so its gaps there aren't the change's, and nothing there counts as worse. The same goes for a
  Python a pdm.lock's [[metadata.targets]] leave out (pdm_not_covered).
- On a uv.lock, a new gap (a new package's, or one a package didn't have) isn't counted on a target where every path
  to it runs through a package that is `missing` there in both lockfiles, and every install that can install it
  already needed such a package before the change, so it already failed there (behind_missing, #808). It's still
  shown, in its own section and `not_counted`.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import tomllib
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidName, canonicalize_name

from . import __version__, fix, gapwheels, github, origin, suggest
from .api import Result, _check_lockfile, check_packages, explain_issues_urls, make_targets, running_python
from .check import (
    CELL,
    Parent,
    Row,
    Status,
    _narrow_candidates,
    applies,
    lock_environments_note,
    marker_value,
    narrow_to_lock_environments,
    pdm_python_value,
    reachable,
)
from .cli import (
    find_pyproject,
    gap_wheel_fills,
    libc_versions,
    load_config,
    load_uv_targets,
    musl_docker_names,
    project_dir,
    read_python_version,
    release_lookups,
)
from .dockerfile import DockerfileError, ImageTarget, read_dockerfile
from .logsafe import guarded_output
from .pypi import check_index_url
from .sources import (
    Source,
    SourceError,
    file_kind,
    find_lockfile,
    parse_pdm_lock,
    parse_uv_lock,
    pythons_outside_lock,
    tool_table,
    uv_extra_names,
    uv_group_names,
)
from .targets import (
    DEFAULT_ANDROID_API,
    DEFAULT_GLIBC,
    DEFAULT_IOS,
    DEFAULT_MACOS,
    DEFAULT_MUSL,
    Target,
    TargetError,
    next_python_note,
)

# Higher is worse. UNKNOWN only orders entries of the same package on one target (see the module docstring).
RANK = {
    Status.WHEEL: 0,
    Status.BUNDLED: 0,
    Status.NOT_NEEDED: 0,
    Status.SOURCE: 1,
    Status.MISSING: 2,
    Status.UNKNOWN: 3,
}
GAPS = (Status.SOURCE, Status.MISSING, Status.UNKNOWN)


@dataclass
class Package:
    """One package name on one side: its version(s), its worst status per target, and the targets that
    install it from outside the index (git, a path, a private index...), which aren't checked."""

    name: str
    versions: list[str]
    statuses: dict[Target, Status]
    skips: dict[Target, str] = field(default_factory=dict)
    # Per target, the direct dependencies that bring the package in (from the entries with the winning status).
    direct: dict[Target, tuple[str, ...]] = field(default_factory=dict)
    # The targets where every entry of the package that is installed there is `missing` (no wheel and no sdist).
    only_missing: set[Target] = field(default_factory=set)

    @property
    def version(self) -> str:
        if self.versions:
            return ", ".join(self.versions)
        return f"({', '.join(dict.fromkeys(self.skips.values()))})" if self.skips else "?"

    def unchecked(self, t: Target) -> bool:
        return t in self.skips or self.statuses[t] is Status.UNKNOWN

    def cell(self, t: Target) -> str:
        return f"skipped ({self.skips[t]})" if t in self.skips else CELL[self.statuses[t]][0]

    def status(self, t: Target) -> str:
        """The status for --json: a Status value, or "skipped" (the reason is in skip_reason)."""
        return "skipped" if t in self.skips else self.statuses[t].value


def merge(results: list[Result], targets: list[Target]) -> dict[str, Package]:
    """The results keyed by canonical name, with entries for the same name combined."""
    grouped: dict[str, list[Result]] = {}
    for r in results:
        grouped.setdefault(canonicalize_name(r.name), []).append(r)
    merged = {}
    for key, rs in grouped.items():
        statuses = {}
        for t in targets:
            found = [r.statuses.get(t, Status.NOT_NEEDED) for r in rs]
            needed = [s for s in found if s is not Status.NOT_NEEDED]
            statuses[t] = max(needed, key=RANK.__getitem__) if needed else Status.NOT_NEEDED
        versions = list(dict.fromkeys(r.version for r in rs if r.version))
        direct: dict[Target, tuple[str, ...]] = {}
        for t in targets:
            # A uv fork can have multiple versions: retain the root(s) for the
            # status that won on this target rather than an unrelated fork.
            roots = dict.fromkeys(
                name for r in rs if r.statuses.get(t, Status.NOT_NEEDED) is statuses[t] for name in r.direct.get(t, ())
            )
            if roots:
                direct[t] = tuple(roots)
        only_missing = {
            t
            for t in targets
            if statuses[t] is Status.MISSING
            and all(r.statuses.get(t, Status.NOT_NEEDED) in (Status.MISSING, Status.NOT_NEEDED) for r in rs)
        }
        merged[key] = Package(rs[0].name, versions, statuses, direct=direct, only_missing=only_missing)
    return merged


def add_skipped(
    packages: dict[str, Package], source: Source, targets: list[Target]
) -> dict[Target, dict[int, Parent]] | None:
    """Add the source's skipped packages on the targets that install them, as check() decides that. Returns the
    reachable() it worked out per target (None without a graph), which behind_missing() reuses."""
    installed = {t: reachable(source, t) for t in targets} if source.edges is not None else None
    for i, pkg in enumerate(source.packages):
        if not pkg.skip:
            continue
        on = [t for t in targets if (i in installed[t] if installed is not None else applies(pkg, t))]
        if not on:
            continue
        entry = packages.setdefault(pkg.key, Package(pkg.name, [], dict.fromkeys(targets, Status.NOT_NEEDED)))
        entry.skips.update(dict.fromkeys(on, pkg.skip))
        if pkg.version and pkg.version not in entry.versions:
            entry.versions.append(pkg.version)
    return installed


def worse(old: Status, new: Status) -> bool:
    if new is Status.UNKNOWN:
        return old is not Status.UNKNOWN
    if old is Status.UNKNOWN:
        return new in GAPS
    return RANK[new] > RANK[old]


def worse_on(was: Package, now: Package, t: Target) -> bool:
    if t in now.skips:
        return t not in was.skips  # skipped on both sides: neither was checked, so nothing changed
    if t in was.skips:
        return now.statuses[t] in GAPS  # like unknown → a status
    if was.statuses[t] is Status.UNKNOWN and now.statuses[t] is Status.UNKNOWN:
        return was.version != now.version  # a new release may have lost a wheel
    return worse(was.statuses[t], now.statuses[t])


def new_gap(pkg: Package, t: Target) -> bool:
    if t in pkg.skips:
        return pkg.skips[t] != "virtual"  # a uv virtual project installs nothing; anything else isn't checked
    return pkg.statuses[t] in GAPS


def blocker(was: Package | None, now: Package, t: Target) -> bool:
    """A package nothing can install on `t`, before the change and after it: every entry of it installed there is
    `missing` (no wheel and no sdist) on both sides, and neither side skips it."""
    return (
        was is not None
        and t in was.only_missing
        and t in now.only_missing
        and t not in was.skips
        and t not in now.skips
    )


def _walk(
    source: Source, by_name: dict[str, list[int]], installed: Iterable[int], start: list[int], stop: frozenset[str]
) -> set[int]:
    """The entries reached from `start` along every edge of the lock (whatever its marker), to every installed entry of
    the name it names, never entering a package named in `stop`."""
    seen: set[int] = set()
    queue = deque(i for i in start if source.packages[i].key not in stop)
    while queue:
        i = queue.popleft()
        if i in seen:
            continue
        seen.add(i)
        for name, *_ in (source.edges or {}).get(i, []):
            for j in by_name.get(canonicalize_name(name), []):
                if j in installed and j not in seen and source.packages[j].key not in stop:
                    queue.append(j)
    return seen


# What the smallest `uv sync` that installs it selects: the project's dependencies (and the manifest's requirements)
# with no group (`--no-default-groups`), plus one extra (`--extra X`), or one group alone (`--only-group G`).
Entry = tuple[str, str]
MAIN: Entry = ("main", "")


def _uv_project(source: Source) -> tuple[bool, int | None]:
    """(known, the project's root): a single project (source "."), or a lock with no roots at all (a script's).
    Not known for a virtual workspace, whose members `uv sync` picks among itself, or for more than one project."""
    packages = source.uv_packages or []
    project = [
        i
        for i in source.roots
        if any(packages[i].get("source", {}).get(kind) == "." for kind in ("editable", "virtual"))
    ]
    if len(project) > 1 or (not project and source.roots):
        return False, None
    return True, project[0] if project else None


def _entry_points(source: Source, by_name: dict[str, list[int]]) -> list[tuple[Entry | None, list[int]]]:
    """Where each install starts in a uv.lock: the packages each entry (MAIN, an extra, a group) names, and `None`
    for each workspace member that isn't the project, which `uv sync --package` can install on its own."""
    packages = source.uv_packages or []
    _, root = _uv_project(source)

    def named(items: object) -> list[int]:
        found: list[int] = []
        for d in items if isinstance(items, list) else []:
            if isinstance(d, dict) and isinstance(d.get("name"), str):
                found += by_name.get(canonicalize_name(d["name"]), [])
        return found

    manifest = source.uv_manifest
    main = named(manifest.get("requirements", []))
    groups: dict[str, list[int]] = {}
    for name, items in manifest.get("dependency-groups", {}).items():
        groups.setdefault(canonicalize_name(name), []).extend(named(items))
    out: list[tuple[Entry | None, list[int]]] = []
    if root is not None:
        main += named(packages[root].get("dependencies", []))
        for name, items in packages[root].get("optional-dependencies", {}).items():
            out.append((("extra", canonicalize_name(name)), named(items)))
        for name, items in packages[root].get("dev-dependencies", {}).items():
            groups.setdefault(canonicalize_name(name), []).extend(named(items))
    out.insert(0, (MAIN, main))
    out += [(("group", name), starts) for name, starts in groups.items()]
    out += [(None, [i]) for i in source.roots if i != root]
    return out


def _installs(source: Source, entry: Entry, t: Target) -> set[str] | None:
    """The names the smallest `uv sync` of `entry` certainly installs on `t` (see Entry); None when that can't be
    worked out: not a uv.lock with a graph, a virtual workspace, a lock with
    `conflicts` (whose markers can turn an edge off when an item is on), or an extra or group this lock doesn't have."""
    if source.uv_packages is None or source.edges is None or source.uv_conflicts:
        return None
    known, root = _uv_project(source)
    if not known:
        return None
    kind, name = entry
    packages = source.uv_packages
    manifest = source.uv_manifest
    start: list[dict] = []
    if kind == "group":
        groups = {canonicalize_name(g) for g in manifest.get("dependency-groups", {})}
        if name not in groups | (uv_group_names(packages[root]) if root is not None else frozenset()):
            return None
        for g, items in manifest.get("dependency-groups", {}).items():
            start += items if canonicalize_name(g) == name else []
        for g, items in (packages[root].get("dev-dependencies", {}) if root is not None else {}).items():
            start += items if canonicalize_name(g) == name else []
    else:
        start += manifest.get("requirements", [])
        if root is not None:
            start += packages[root].get("dependencies", [])
        if kind == "extra":
            if root is None or name not in uv_extra_names(packages[root]):
                return None
            for x, items in packages[root].get("optional-dependencies", {}).items():
                start += items if canonicalize_name(x) == name else []
    by_name: dict[str, list[int]] = {}
    for i, p in enumerate(source.packages):
        by_name.setdefault(p.key, []).append(i)
    # Only what is installed for certain: an edge whose marker the target can't decide (platform_release, an extra)
    # isn't followed, and an edge two entries could answer installs that name but isn't followed further.
    names: set[str] = set()
    seen: set[tuple[int, frozenset[str]]] = set()
    queue: deque[tuple[int, frozenset[str]]] = deque()

    def follow(items: object) -> None:
        for d in items if isinstance(items, list) else []:
            if not isinstance(d, dict) or not isinstance(d.get("name"), str):
                continue
            if marker_value(d.get("marker"), t, extras=frozenset(), groups=frozenset()) is not True:
                continue
            found = _narrow_candidates(
                source, by_name.get(canonicalize_name(d["name"]), []), d.get("version"), d.get("source")
            )
            if not found:
                continue
            names.add(source.packages[found[0]].key)
            if len(found) == 1:
                extras = d.get("extra", [])
                state = (found[0], frozenset(canonicalize_name(x) for x in extras if isinstance(x, str)))
                if state not in seen:
                    seen.add(state)
                    queue.append(state)

    follow(start)
    while queue:
        i, extras = queue.popleft()
        follow(packages[i].get("dependencies", []))
        for x, items in packages[i].get("optional-dependencies", {}).items():
            if canonicalize_name(x) in extras:
                follow(items)
    return names


def behind_missing(
    before: dict[str, Package],
    after: dict[str, Package],
    old: Source,
    new: Source,
    targets: list[Target],
    installed: dict[Target, dict[int, Parent]] | None = None,
    old_of: dict[Target, Target] | None = None,
) -> dict[Target, dict[str, list[str]]]:
    """Per target, the NEW side's packages whose gap compare() shows without counting (#808), each with the nearest
    blockers (see blocker()) it's behind. Only a gap that is new on the target is looked at (a new package's, or one
    a package didn't have before), and it's excused only when both hold:

    - every dependency path to it from the project in the NEW lock runs through a blocker;
    - every install that can install it already installed a blocker it's behind before the change, so it already
      failed there. An install is told by where it starts (Entry: the project's dependencies, an extra, a group): for
      each one with a path to the package, the smallest `uv sync` of it must install such a blocker in the OLD lock,
      and a blocker in the NEW one. A package optional before (an extra, a group, another workspace member) that the
      change makes required isn't a blocker for the default install, so what it now brings in counts.

    It must never hide a gap a path around the blockers reaches, so it errs towards counting:
    - only a uv.lock's graph is used: it records every dependency, extra and group of the project and of each
      workspace member, and the manifest's requirements. Without a graph (a requirements file, `--deps`) nothing is
      excused; nor in a Poetry 1.x lock, whose project dependencies come from the pyproject.toml beside it, which may
      be missing or leave out what it can't read;
    - the paths follow every edge of the lock whatever its marker, extra or group, to every installed entry of the
      name it names: more paths than any install takes. A package one of them doesn't reach at all counts, and so does
      one a workspace member other than the project reaches, or one reached from an install _installs() can't
      work out (a lock with `conflicts`, a virtual workspace, an extra or group the OLD lock doesn't have).

    `installed`: the NEW side's reachable() per target, if already worked out (add_skipped does). `old_of`: the old
    side's own target for each new one, when the sides run on different Pythons (#870)."""
    if new.edges is None or new.uv_packages is None:
        return {}
    candidates: dict[Target, list[str]] = {}
    for t in targets:
        new_gaps = [
            key for key, pkg in after.items() if new_gap(pkg, t) and (key not in before or not new_gap(before[key], t))
        ]
        if new_gaps:
            candidates[t] = new_gaps
    if not candidates:  # nothing new to excuse: no walk at all
        return {}
    by_name: dict[str, list[int]] = {}
    for i, p in enumerate(new.packages):
        by_name.setdefault(p.key, []).append(i)
    entries = _entry_points(new, by_name)
    out: dict[Target, dict[str, list[str]]] = {}
    cache: dict[tuple[int, Entry, Target], set[str] | None] = {}

    def installs(side: Source, entry: Entry, t: Target) -> set[str] | None:
        if (id(side), entry, t) not in cache:
            cache[id(side), entry, t] = _installs(side, entry, t)
        return cache[id(side), entry, t]

    for t, keys in candidates.items():
        blockers = [key for key, pkg in after.items() if blocker(before.get(key), pkg, t)]
        if not blockers:
            continue
        on = set(installed[t] if installed is not None else reachable(new, t))
        stop = frozenset(blockers)
        # A package an install names but doesn't install on the target (its marker is false there) starts no path. A
        # workspace member's walk starts at the member itself, whatever reachable() says of it.
        here = [(entry, starts if entry is None else [i for i in starts if i in on]) for entry, starts in entries]
        reach = [(entry, _walk(new, by_name, on, starts, frozenset())) for entry, starts in here]
        everything = set().union(*(seen for _, seen in reach))
        around = set().union(*(_walk(new, by_name, on, starts, stop) for _, starts in here))
        # What each blocker leads to before another blocker, to name the nearest blockers a package is behind (torch,
        # not also the packages that need torch). The last blocker on any path through one reaches the package so.
        below = {b: _walk(new, by_name, on, by_name.get(b, []), stop - {b}) for b in blockers}
        behind: dict[str, list[str]] = {}
        for key in keys:
            ids = [i for i in by_name.get(key, []) if i in on]
            if not ids or not all(i in everything for i in ids) or any(i in around for i in ids):
                continue
            names = [b for b in blockers if any(i in below[b] for i in ids)]
            if not names:
                continue
            starts_here = [entry for entry, seen in reach if any(i in seen for i in ids)]
            if any(entry is None for entry in starts_here):
                continue
            if all(
                (was := installs(old, entry, (old_of or {}).get(t, t))) is not None
                and any(b in was for b in names)
                and (now := installs(new, entry, t)) is not None
                and any(b in now for b in blockers)
                for entry in starts_here
                if entry is not None
            ):
                behind[key] = [after[b].name for b in names]
        if behind:
            out[t] = behind
    return out


@dataclass
class Report:
    """What compare() found, for the text report and --json."""

    lines: list[str] = field(default_factory=list)
    worse: list[dict] = field(default_factory=list)
    new: list[dict] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    # The targets left out of the comparison (see not_covered): each one's `target` label, `sides` and `reason`.
    not_compared: list[dict] = field(default_factory=list)
    # The gaps behind_missing() excused (#808): shown, in their own section and `not_counted`, but never counted. Each
    # entry is like one of `new` or `worse` (its `change` says which), with the blockers in each target's `behind`.
    not_counted: list[dict] = field(default_factory=list)
    not_counted_lines: list[str] = field(default_factory=list)
    # Per target with something in not_counted: its `target` label, the `blockers` and a `reason`.
    blocked_targets: list[dict] = field(default_factory=list)
    # When the two sides run on different Pythons or images (#870): each side's `pythons`, where they came `from`, and
    # its `image` with --dockerfile. None when both sides are checked on the same targets.
    interpreter: dict | None = None
    # The Python wheelgap runs on, when neither side named one (no -p, no --dockerfile, and no [tool.wheelgap] python
    # or .python-version on either side): both were checked on it, which may not be where the project runs.
    running_python: str | None = None


SIDES = ("old", "new")


def not_covered(
    sources: list[Source], targets: list[Target], old_of: dict[Target, Target] | None = None
) -> dict[Target, dict]:
    """The targets whose Python either side's requires-python leaves out, as the main command finds them
    (pythons_outside_lock), each with the sides that leave it out and why, for compare()'s `skip`.

    A lock isn't made for those Pythons: uv keeps only the wheels its range can use, so the locked files may lack the
    wheels a Python outside it needs. The main command looks the PyPI packages up again and notes that the others (from
    another index, or whose lookup failed) may show false gaps; diff would compare those as if they were real, and a
    lock that moves its packages to a mirror would then lose every wheel at once (#807). uv sync refuses a lock on a
    Python outside its requires-python, so what such a target means depends on the sides:

    - both leave it out: neither lock installs there, so no gap there is the change's;
    - only the new one: the change itself dropped that Python (`uv sync` there now fails). That's said as the change's
      doing (not_compared_note, and the Action's warning), but it stays a note: exit 1 means `worse` or `new` lists
      something, and a lock's own range isn't a wheel gap;
    - only the old one: the range widened, and the new lock's gaps on that Python aren't shown.

    `old_of` (pair_targets): when the sides run on different Pythons (#870), the old side's target for each new one;
    the old lock is then judged on its own Python. A new Python the lock leaves out is said as such: the change moved
    to a Python the lock wasn't made for, and `uv sync` there fails."""
    # Each new target's own target on each side: the same one, or with `old_of`, the old side's.
    own: list[dict[Target, Target]] = [
        {t: t for t in targets} if old_of is None else {t: old_of[t] for t in targets if t in old_of},
        {t: t for t in targets},
    ]
    left_out: dict[Target, list[int]] = {}
    for i, source in enumerate(sources):
        outside = set(pythons_outside_lock(source, list(own[i].values())))
        for t, side_target in own[i].items():
            if side_target.python in outside:
                left_out.setdefault(t, []).append(i)
    out = {}
    for t, sides in left_out.items():
        specs = {sources[i].requires_python for i in sides}
        was = own[0].get(t, t)
        moved = was.python != t.python
        if sides == [1] and moved:  # the change moved to a Python the new lock leaves out
            reason = (
                f"the new side runs Python {t.python} (the old one {was.python}), which the new lockfile's "
                f"requires-python ({sources[1].requires_python}) leaves out"
            )
            out[t] = {"sides": ["new"], "python": t.python, "reason": reason, "moved": True}
            continue
        if sides == [1]:  # the change dropped this Python: say it as the change's doing
            old = sources[0].requires_python or (
                _pdm_pythons(sources[0].pdm_targets) if sources[0].pdm_targets else "any"
            )
            reason = (
                f"the new lockfile no longer supports Python {t.python} (old: {old}, new: {sources[1].requires_python})"
            )
            out[t] = {"sides": ["new"], "python": t.python, "reason": reason}
            continue
        if len(sides) == 2 and len(specs) == 1:
            locked = f"both lockfiles are locked for Python {specs.pop()}"
        else:
            locked = " and ".join(
                f"the {SIDES[i]} lockfile is locked for Python {sources[i].requires_python}" for i in sides
            )
        python = was.python if sides == [0] else t.python
        reason = f"{locked}, which leaves out Python {python}"
        out[t] = {"sides": [SIDES[i] for i in sides], "python": t.python, "reason": reason}
    return out


def _pdm_pythons(entries: list[dict]) -> str:
    return " or ".join(dict.fromkeys(entry.get("requires_python") or "any" for entry in entries))


def pdm_not_covered(
    locked: list[list[dict]],
    targets: list[Target],
    ranges: list[str | None] | None = None,
    old_of: dict[Target, Target] | None = None,
) -> dict[Target, dict]:
    """not_covered for pdm.lock sides: the targets whose Python none of a side's `[[metadata.targets]]` takes, on any
    platform (`locked` is each side's targets, empty for a side that isn't a pdm.lock or records none). As for a
    uv.lock's requires-python, `pdm install` refuses the lock there, so its gaps there aren't the change's; diff leaves
    the target out, with a note, rather than refusing the run as the main command does. A Python only some patch
    releases of which a target takes (pdm_python_value None) isn't left out here: the check says it can't tell.
    `ranges`: each side's requires-python when it isn't a pdm.lock (a uv.lock's), for the reason's "old: ...".
    `old_of` (pair_targets): the old side is judged on its own target, as in not_covered()."""
    out: dict[Target, dict] = {}
    for t in targets:
        was = (old_of or {}).get(t, t)
        sides = [
            i
            for i, entries in enumerate(locked)
            if entries
            and (i == 1 or old_of is None or t in old_of)
            and not any(
                pdm_python_value(entry.get("requires_python", ""), t if i == 1 else was) is not False
                for entry in entries
            )
        ]
        if not sides:
            continue
        if sides == [1] and was.python != t.python:  # the change moved to a Python the new lock's targets leave out
            reason = (
                f"the new side runs Python {t.python} (the old one {was.python}), which the new lockfile's "
                f"`pdm lock` targets ({_pdm_pythons(locked[1])}) leave out"
            )
            out[t] = {"sides": ["new"], "python": t.python, "reason": reason, "moved": True}
            continue
        if sides == [1]:
            old = _pdm_pythons(locked[0]) if locked[0] else (ranges or [None])[0] or "any"
            reason = (
                f"the new lockfile's `pdm lock` targets no longer take Python {t.python} "
                f"(old: {old}, new: {_pdm_pythons(locked[1])})"
            )
            out[t] = {"sides": ["new"], "python": t.python, "reason": reason}
            continue
        locked_for = " and ".join(
            f"the {SIDES[i]} lockfile's `pdm lock` targets are for Python {_pdm_pythons(locked[i])}" for i in sides
        )
        out[t] = {
            "sides": [SIDES[i] for i in sides],
            "python": t.python,
            "reason": f"{locked_for}, which leaves out Python {was.python if sides == [0] else t.python}",
        }
    return out


def _lock_python_range(path: Path) -> str | None:
    """A uv.lock side's requires-python, for pdm_not_covered's reason; None for any other input."""
    try:
        lock = find_lockfile(path) if path.is_dir() else path
        return parse_uv_lock(lock).requires_python if file_kind(lock) == "uv" and lock.is_file() else None
    except (OSError, ValueError):
        return None


def _pdm_lock_targets(path: Path) -> list[dict]:
    """A side's pdm.lock `[[metadata.targets]]`, or [] (not a pdm.lock, or one the check will report as unreadable)."""
    try:
        lock = find_lockfile(path) if path.is_dir() else path
        return parse_pdm_lock(lock).pdm_targets if file_kind(lock) == "pdm" and lock.is_file() else []
    except (OSError, ValueError):
        return []


def not_compared_notes(report: Report) -> list[str]:
    """The stderr notes for the targets compare() left out, grouped by reason: first each Python the change dropped
    (only the new lock leaves it out), said as the change's doing, then the others."""
    dropped: dict[tuple[str, str], list[str]] = {}
    other: dict[str, list[str]] = {}
    moved: dict[str, list[str]] = {}
    unpaired: list[str] = []
    for entry in report.not_compared:
        if entry.get("unpaired"):
            unpaired.append(entry["target"])
        elif entry.get("moved"):
            moved.setdefault(entry["reason"], []).append(entry["target"])
        elif entry["sides"] == ["new"]:
            dropped.setdefault((entry["python"], entry["reason"]), []).append(entry["target"])
        else:
            other.setdefault(entry["reason"], []).append(entry["target"])
    notes = [
        f"this change drops Python {python} support: {reason}, so installing the new lock there now fails ("
        + (
            "pdm install refuses a lock none of whose targets take the Python"
            if "`pdm lock` targets" in reason  # pdm_not_covered's
            else "uv sync refuses a lock on a Python outside its requires-python"
        )
        + f"). Not compared: {', '.join(labels)}; the drop doesn't count as worse"
        for (python, reason), labels in dropped.items()
    ]
    notes += [
        f"{reason}, so installing the new lock there fails ("
        + (
            "pdm install refuses a lock none of whose targets take the Python"
            if "`pdm lock` targets" in reason
            else "uv sync refuses a lock on a Python outside its requires-python"
        )
        + f"). Not compared: {', '.join(labels)}"
        for reason, labels in moved.items()
    ]
    if unpaired:
        notes.append(
            f"didn't compare {', '.join(unpaired)}: the old side has no target on that platform to compare with, so "
            "nothing there counts as worse"
        )
    if other:
        reasons = "; ".join(f"{', '.join(labels)}: {reason}" for reason, labels in other.items())
        notes.append(
            f"didn't compare {reasons}. A lock isn't made for a Python outside its requires-python (it may lack the "
            "wheels that Python needs, and packages from other indexes can't be looked up again), so nothing there "
            "counts as worse"
            + (
                "; where only the old lockfile leaves a Python out, the new one's gaps there aren't shown"
                if any(entry["sides"] == ["old"] for entry in report.not_compared)
                else ""
            )
        )
    return notes


def _side(pkg: Package, t: Target, prefix: str = "") -> dict[str, str]:
    out = {f"{prefix}status": pkg.status(t)}
    if t in pkg.skips:
        out[f"{prefix}skip_reason"] = pkg.skips[t]
    return out


def _direct(pkg: Package, targets: list[Target], multi_py: bool) -> dict[str, list[str]]:
    """The direct dependencies that bring the package in, per changed target (empty for a direct dependency)."""
    return {t.label(multi_py): list(pkg.direct[t]) for t in targets if pkg.direct.get(t)}


def _with_direct(pkg: Package, targets: list[Target]) -> str:
    """The name with the same `(via parent +N)` hint as the main command's table, spelled as the lockfile has it."""
    roots: dict[str, str] = {}
    for t in targets:
        for name in pkg.direct.get(t, ()):
            roots.setdefault(canonicalize_name(name), name)
    if not roots:
        return pkg.name
    first = next(iter(roots.values()))
    extra = f" +{len(roots) - 1}" if len(roots) > 1 else ""
    return f"{pkg.name} (via {first}{extra})"


def _and(names: list[str], word: str = "and") -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {word} {names[-1]}"


def verdict(label: str, blockers: list[str]) -> str:
    """What behind_missing() made sure of, for a target with something in not_counted."""
    return (
        f"every install on {label} that needs these packages already needed {_and(blockers, 'or')}, which has no "
        "wheel or sdist there in either lockfile, so it couldn't be installed there before this change either"
    )


def _behind_text(names: list[str], label: str) -> str:
    return f"behind {_and(names)}, which already had no wheel or sdist on {label}"


def compare(
    before: dict[str, Package],
    after: dict[str, Package],
    targets: list[Target],
    skip: dict[Target, dict] | None = None,
    behind: dict[Target, dict[str, list[str]]] | None = None,
) -> Report:
    """Packages that got worse and new packages with gaps, with the names that couldn't be checked at the
    same version on either side. The targets in `skip` (see not_covered) aren't compared; they're listed in
    `not_compared` instead. Labels are the same as for every target, compared or not.

    `behind` (behind_missing's answer): on a target where it lists a package, a new package's gap, or a gap an
    existing package didn't have before, is in `not_counted` instead of `new` or `worse` (#808). Any other change
    behind a blocker still counts (`source` → `missing`, say), as does every gap on another target."""
    multi_py = len({t.python for t in targets}) > 1
    report = Report()
    skip = skip or {}
    behind = behind or {}
    report.not_compared = [{"target": t.label(multi_py), **skip[t]} for t in targets if t in skip]
    targets = [t for t in targets if t not in skip]
    used: dict[Target, dict[str, None]] = {}

    def excuse(pkg: Package, key: str, ts: list[Target], entry: dict, sides: dict[Target, dict]) -> None:
        names = {t: behind[t][key] for t in ts}
        for t in ts:
            used.setdefault(t, {}).update(dict.fromkeys(names[t]))
        entry["targets"] = {t.label(multi_py): sides[t] | {"behind": names[t]} for t in ts}
        if direct := _direct(pkg, ts, multi_py):
            entry["direct"] = direct
        report.not_counted.append(entry)

    for key, pkg in after.items():
        if key not in before:
            all_gaps = [t for t in targets if new_gap(pkg, t)]
            excused = [t for t in all_gaps if key in behind.get(t, {})]
            gaps = [t for t in all_gaps if t not in excused]
            if excused:
                report.not_counted_lines.append(f"{_with_direct(pkg, excused)} {pkg.version} (new)")
                report.not_counted_lines += [
                    f"  {t.label(multi_py)}: {pkg.cell(t)}, {_behind_text(behind[t][key], t.label(multi_py))}"
                    for t in excused
                ]
                excuse(
                    pkg,
                    key,
                    excused,
                    {"name": pkg.name, "change": "new", "versions": pkg.versions},
                    {t: _side(pkg, t) for t in excused},
                )
            if gaps:
                report.lines.append(f"{_with_direct(pkg, gaps)} {pkg.version} (new)")
                report.lines += [f"  {t.label(multi_py)}: {pkg.cell(t)}" for t in gaps]
                added: dict = {
                    "name": pkg.name,
                    "versions": pkg.versions,
                    "targets": {t.label(multi_py): _side(pkg, t) for t in gaps},
                }
                if direct := _direct(pkg, gaps, multi_py):
                    added["direct"] = direct
                report.new.append(added)
            continue
        was = before[key]
        all_changed = [t for t in targets if worse_on(was, pkg, t)]
        # Only a gap the package didn't have before is excused: `source` → `missing` behind a blocker still counts.
        excused = [t for t in all_changed if key in behind.get(t, {}) and not new_gap(was, t) and new_gap(pkg, t)]
        changed = [t for t in all_changed if t not in excused]
        if excused:
            version = pkg.version if pkg.version == was.version else f"{was.version} → {pkg.version}"
            report.not_counted_lines.append(f"{_with_direct(pkg, excused)} {version}")
            report.not_counted_lines += [
                f"  {t.label(multi_py)}: {was.cell(t)} → {pkg.cell(t)}, "
                f"{_behind_text(behind[t][key], t.label(multi_py))}"
                for t in excused
            ]
            excuse(
                pkg,
                key,
                excused,
                {"name": pkg.name, "change": "worse", "old_versions": was.versions, "new_versions": pkg.versions},
                {t: _side(was, t, "old_") | _side(pkg, t, "new_") for t in excused},
            )
        if any(
            was.statuses[t] is Status.UNKNOWN and pkg.statuses[t] is Status.UNKNOWN and t not in changed
            for t in targets
        ):
            report.unchecked.append(pkg.name)
        if changed:
            version = pkg.version if pkg.version == was.version else f"{was.version} → {pkg.version}"
            report.lines.append(f"{_with_direct(pkg, changed)} {version}")
            report.lines += [f"  {t.label(multi_py)}: {was.cell(t)} → {pkg.cell(t)}" for t in changed]
            worsened: dict = {
                "name": pkg.name,
                "old_versions": was.versions,
                "new_versions": pkg.versions,
                "targets": {t.label(multi_py): _side(was, t, "old_") | _side(pkg, t, "new_") for t in changed},
            }
            if direct := _direct(pkg, changed, multi_py):
                worsened["direct"] = direct
            report.worse.append(worsened)
    for t in targets:
        if t in used:
            label, names = t.label(multi_py), list(used[t])
            report.blocked_targets.append({"target": label, "blockers": names, "reason": verdict(label, names)})
    if report.not_counted:
        report.not_counted_lines.insert(
            0, "Not counted, behind a package that already had no wheel or sdist on the target:"
        )
        report.not_counted_lines += [
            f"{entry['reason'][0].upper()}{entry['reason'][1:]}." for entry in report.blocked_targets
        ]
    return report


def json_report(report: Report, targets: list[Target], fixes: Fixes | None = None) -> str:
    """--json: one object. Its keys are a public interface, like the main command's --json. Versions are
    lists: empty when the input gives no version (an unpinned or unknown package, or a requirements line
    installing from git, a path or a URL); several for a uv.lock fork. With --fix, `fix_summary` counts the
    listed gap cells as the main command's does (the `fix` entries are in `worse` and `new`)."""
    multi_py = len({t.python for t in targets}) > 1
    out: dict[str, object] = {
        "version": __version__,
        "targets": [{"label": t.label(multi_py), "python": t.python, "platform": t.platform} for t in targets],
        # Only when the sides run on different Pythons or images (#870): `targets` are the new side's.
        **({"interpreter": report.interpreter} if report.interpreter else {}),
        # Only when neither side named a Python, so both were checked on the one wheelgap runs on.
        **({"running_python": report.running_python} if report.running_python else {}),
        "worse": report.worse,
        "new": report.new,
        "unchecked": report.unchecked,
        "not_compared": report.not_compared,
        "not_counted": report.not_counted,
        "blocked_targets": report.blocked_targets,
        "summary": {"worse": len(report.worse), "new": len(report.new)},
    }
    if fixes is not None:
        out["fix_summary"] = fix.counts(fixes.cells)
    return json.dumps(out, indent=2)


def add_lines(report: Report, rows: list[Row], source: Source) -> None:
    """Add `file` and `line` to each entry of `worse` and `new`: where the package is written, as
    --github-annotations finds it (github.Locator), when every entry of the name is on that one line. `file` is
    relative to the new lockfile's folder, with forward slashes: the lockfile's own name, or a requirements file it
    includes with -r. The Action's compare-to annotates that line."""
    if source.path is None:
        return
    folder = source.path.parent
    locator = github.Locator([source])
    for entry in report.worse + report.new:
        key = canonicalize_name(entry["name"])
        found = {locator.locate(r.package) for r in rows if r.package.key == key}
        if len(found) != 1 or (location := found.pop()) is None or location[1] is None:
            continue
        try:
            file = Path(os.path.relpath(location[0], folder)).as_posix()
        except ValueError:  # another drive on Windows
            continue
        entry["file"] = file
        entry["line"] = location[1]


def add_comment_suggestions(report: Report, rows: list[Row], sources: list[Source], targets: list[Target]) -> None:
    """Add the check's release suggestions for worsened wheels, using the actual head lockfile's provenance."""
    if not report.worse or origin.other_index() is not None:
        return
    private = origin.private_names(sources)
    worse: dict[str, dict] = {canonicalize_name(entry["name"]): entry for entry in report.worse}
    multi_py = len({t.python for t in targets}) > 1
    wanted: dict[str, list[tuple[str, list[Target], list[Target]]]] = {}
    for row in rows:
        pkg = row.package
        entry = worse.get(pkg.key)
        if entry is None or not pkg.version or pkg.no_binary:
            continue
        changed = entry["targets"]
        gaps = [
            t
            for t, status in row.results.items()
            if status in (Status.SOURCE, Status.MISSING)
            and changed.get(t.label(multi_py), {}).get("new_status") == status.value
        ]
        if not gaps or not origin.known_pypi(pkg, sources[-1], private=private):
            continue
        try:
            key = canonicalize_name(pkg.name, validate=True)
        except InvalidName:
            continue
        keep = [t for t, status in row.results.items() if status is Status.WHEEL]
        wanted.setdefault(key, []).append((pkg.version, gaps, keep))

    found, _ = suggest.look_up_all({name: requests for name, requests in wanted.items()})
    hints = {}
    for name, answers in found.items():
        entry = worse[name]
        lines = []
        for (version, gaps, _), answer in zip(wanted[name], answers, strict=True):
            actionable = [t for t in gaps if t in answer.found or t in answer.last]
            lines.extend(suggest.suggest_lines(entry["name"], version, actionable, answer, multi_py))
        if lines:
            hints[name] = list(dict.fromkeys(lines))
    for name, lines in hints.items():
        worse[name]["suggestions"] = lines


@dataclass
class Fixes:
    """--fix: the way out of each gap cell the report lists, as `wheelgap NEW --fix` plans it, and what the text
    report needs to show it."""

    cells: list[fix.Cell]
    fills: list[gapwheels.Fill]
    not_looked_up: dict[int, str]
    issues_urls: dict[int, str | None]


def add_fixes(report: Report, rows: list[Row], sources: list[Source], targets: list[Target]) -> Fixes:
    """Add `fix` (fix.to_json, as `wheelgap NEW --fix --json` has it) to each target entry of `worse` and `new` that
    is a `source` or `missing` gap, and return the cells. The lookups and the plan are --fix's own (cli.release_lookups,
    cli.gap_wheel_fills, fix.plan) on the NEW lockfile's rows, for the packages the report lists only, with names
    judged by the NEW input alone, as `wheelgap NEW --fix` judges them."""
    multi_py = len({t.python for t in targets}) > 1
    entries = {canonicalize_name(e["name"]): e for e in report.worse + report.new}
    listed = [r for r in rows if not r.ok and canonicalize_name(r.package.name) in entries]
    if not listed:
        return Fixes([], [], {}, {})
    # The rows are the NEW input's, so only it decides which names are PyPI's, as with `wheelgap NEW --fix`: the OLD
    # side is an earlier copy of the same file, not another input of the run, and a REF:PATH copy (always pypi_only
    # False) would otherwise keep every name it shares with NEW in, though NEW places it on PyPI.
    new_side = sources[-1:]
    fills = gap_wheel_fills(listed, targets, new_side, None, "--index-url", False)
    upgrades, not_looked_up = release_lookups(listed, targets, new_side, None, False, flag="--fix")
    source_of = {id(p): s for s in sources for original in s.packages for p in original.variants}
    cells = []
    for cell in fix.plan(listed, targets, source_of, upgrades, fills, not_looked_up):
        side = entries[canonicalize_name(cell.row.package.name)]["targets"].get(cell.target.label(multi_py))
        # Only the cells the report lists, from the entry whose status it shows (a uv.lock fork has several).
        if side is None or "fix" in side:
            continue
        if side.get("new_status", side.get("status")) != cell.row.results[cell.target].value:
            continue
        side["fix"] = fix.to_json(cell)
        cells.append(cell)
    shown = {(id(c.row), c.target) for c in cells}
    fills = [f for f in fills if (id(f.row), f.target) in shown]
    return Fixes(cells, fills, not_looked_up, explain_issues_urls([c.row for c in cells], new_side))


def fix_text(fixes: Fixes, targets: list[Target]) -> list[str]:
    """--fix's section of the text report, as the main command prints it for these cells."""
    multi_py = len({t.python for t in targets}) > 1
    return [
        *fix.text_lines(fixes.cells, multi_py, fixes.not_looked_up, fixes.issues_urls),
        *gapwheels.text_lines(fixes.fills, multi_py, fix.alternatives(fixes.cells), fix.any_upgrade(fixes.cells)),
    ]


def summary(n_worse: int, n_new: int, compared: bool = True, partial: bool = False) -> str:
    """The last line. `compared` False: every target was left out (not_covered); `partial`: some were."""
    if not compared:  # "nothing got worse" would claim a comparison
        return "Nothing was compared."
    if not n_worse and not n_new:
        return "Nothing got worse on the compared targets." if partial else "Nothing got worse."
    parts = []
    if n_worse:
        parts.append(f"{n_worse} package{'s' * (n_worse != 1)} got worse")
    if n_new:
        parts.append(f"{n_new} new package{'s' * (n_new != 1)} {'has' if n_new == 1 else 'have'} gaps")
    return ", ".join(parts) + "."


class GitInputError(Exception):
    """A REF:PATH input git can't read, or no git to read it with."""


# A Windows drive path (C:\\x, C:/x) has a colon but isn't a ref.
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def git_ref_input(arg: str) -> tuple[str, str] | None:
    """(REF, PATH) when `arg` isn't an existing path and looks like REF:PATH (origin/main:uv.lock), else None."""
    if os.path.exists(arg) or _DRIVE.match(arg):
        return None
    ref, sep, path = arg.partition(":")
    if not sep or not ref or not path or path.endswith(("/", "\\")):
        return None
    return ref, path


def _pinned_spec(text: str) -> tuple[str, str]:
    """A single exact requirement for --deps, not a path, range, URL or unpinned name."""
    try:
        req = Requirement(text)
    except InvalidRequirement:
        raise SourceError(f"--deps needs a pinned package spec such as name==1.2, not {text!r}") from None
    specs = list(req.specifier)
    if req.url is not None or req.marker is not None or len(specs) != 1:
        raise SourceError(f"--deps needs an exact PyPI package version (name==1.2), not {text!r}")
    (spec,) = specs
    if spec.operator != "==" or "*" in spec.version:
        raise SourceError(f"--deps needs an exact PyPI package version (name==1.2), not {text!r}")
    name = req.name + (f"[{','.join(sorted(req.extras))}]" if req.extras else "")
    return name, spec.version


def _git_blob(ref: str, path: str) -> subprocess.CompletedProcess[bytes]:
    # `git cat-file blob`: plumbing, so no textconv, filters or pager, and a tree (a folder) is refused rather
    # than listed. An argument list, never a shell, and --end-of-options keeps a ref that starts with `-` from
    # being read as an option.
    try:
        return subprocess.run(
            ["git", "cat-file", "blob", "--end-of-options", f"{ref}:{path}"], capture_output=True, check=False
        )
    except FileNotFoundError:
        raise GitInputError(f"{ref}:{path} looks like a git ref, but git isn't on PATH") from None


def read_git_ref(ref: str, path: str, into: Path) -> str:
    """Write the file at REF:PATH to a file named like PATH in `into` (so its format is detected) and return it.

    The pyproject.toml and uv.toml next to it at that ref come along when there are some: an older poetry.lock
    takes its direct dependencies from pyproject.toml, and a uv.lock its no-build and no-binary settings from either,
    so leaving them behind would change the answer for that side. So does its .python-version, which (without -p)
    says which Python that side runs on (#870).
    """
    done = _git_blob(ref, path)
    if done.returncode != 0:
        message = done.stderr.decode(errors="replace").strip() or f"git exited {done.returncode}"
        raise GitInputError(f"can't read {ref}:{path} from git: {message}")
    side = into / str(len(list(into.iterdir())))
    side.mkdir()
    posix = path.replace("\\", "/")
    out = side / posixpath.basename(posix)
    out.write_bytes(done.stdout)
    folder = posixpath.dirname(posix)
    for config in ("pyproject.toml", "uv.toml", ".python-version"):
        if out.name == config:
            continue
        found = _git_blob(ref, f"{folder}/{config}" if folder else config)
        if found.returncode == 0:  # none at that ref is normal: nothing to bring along
            (side / config).write_bytes(found.stdout)
    return str(out)


def _config_inputs(new_input: str, *, deps: bool) -> list[str]:
    """Working-tree path(s) to search for the NEW input's shared project settings."""
    if deps:
        return []
    if (ref := git_ref_input(new_input)) is not None:
        working = Path(ref[1])
        if working.is_file() or working.is_dir():
            return [str(working)]
        if working.parent.is_dir():
            return [str(working.parent)]
        return []
    return [new_input]


def main(argv: list[str] | None = None, prog: str = "python -m wheelgap.diff") -> int:
    for stream in (sys.stdout, sys.stderr):
        # As in cli.main: write UTF-8 to a non-UTF-8 pipe (Windows cp1252) instead of crashing on ✓ and →.
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if encoding != "utf8" and not stream.isatty() and not os.environ.get("PYTHONIOENCODING"):
                reconfigure(encoding="utf-8", errors="replace")
            else:
                reconfigure(errors="replace")
    with guarded_output():  # as in cli.main: lockfile text must never run as a workflow command in a CI log
        return _main(argv, prog)


def lock_default_targets(paths: list[Path], targets: list[Target]) -> tuple[list[Target], str | None]:
    """The default targets without the platforms both sides' uv.lock `[tool.uv] environments` or pdm.lock targets
    leave out (a platform only one side leaves out stays, and is refused), with the note to print. A side that is
    neither leaves out nothing, so then nothing goes; a file that can't be read here is left for the check to report."""
    sources = []
    for path in paths:
        try:
            lock = find_lockfile(path) if path.is_dir() else path
            kind = file_kind(lock)
            if kind not in ("uv", "pdm") or not lock.is_file():
                return targets, None
            sources.append(parse_uv_lock(lock) if kind == "uv" else parse_pdm_lock(lock))
        except (OSError, ValueError):
            return targets, None
    narrowed, left_out = narrow_to_lock_environments(sources, targets, every=True)
    return narrowed, lock_environments_note(sources, left_out, narrowed, "default targets") if left_out else None


# Each side's Python (#870). With -p both sides are checked on the Pythons given, as before. Without it, a side takes
# its Python from its own image (--dockerfile), else its own project ([tool.wheelgap] python, else .python-version),
# else the other side's, else the running Python: so a pull request that only moves the project to a new Python (a
# base image bump, a .python-version bump) is compared across that move, and one that changes neither compares as
# before.


@dataclass
class SideSetting:
    """What one side itself says about where it runs: its image's, else its project's Pythons, and where from."""

    pythons: list[str] | None = None
    where: str | None = None  # "the Dockerfile", "[tool.wheelgap] python", ".python-version"
    image: ImageTarget | None = None
    dockerfile: str | None = None  # the Dockerfile as named, for notes


def project_python(path: str, *, strict: bool = False) -> SideSetting:
    """The Python the project beside an input sets: [tool.wheelgap] python in its pyproject.toml, else its
    .python-version. Use strict mode for the new side so invalid settings fail the check."""
    pyproject = find_pyproject([path])
    if pyproject is not None:
        try:
            python = load_config(pyproject).get("python")
            if python:
                make_targets(list(python), ["linux-x86_64"])  # a value -p would refuse: same note
        except (SourceError, TargetError, tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
            if strict:
                if isinstance(e, SourceError) and str(pyproject) in str(e):
                    raise
                raise SourceError(f"{pyproject}: {e}") from None  # name the file, as a Python error doesn't
            # Only the old side's Python is wanted from it: a table the change fixes mustn't fail the check.
            print(f"wheelgap: note: the old side's [tool.wheelgap] isn't read ({e})", file=sys.stderr)
            python = None
        if python:
            return SideSetting(list(python), "[tool.wheelgap] python")
    versions = read_python_version(project_dir([path]))
    return SideSetting(versions, ".python-version") if versions else SideSetting()


def _image(path: Path, shown: str) -> ImageTarget:
    """--dockerfile's final image, with the Dockerfile named as typed in any error."""
    try:
        return read_dockerfile(path)
    except DockerfileError as e:
        raise DockerfileError(str(e).replace(str(path), shown, 1)) from None


def old_dockerfile(dockerfile: str, old_dockerfile: str | None, old_ref: str | None, into: Path) -> Path | None:
    """The OLD side's copy of --dockerfile: --old-dockerfile, else the same path at the OLD input's git ref (None when
    the Dockerfile isn't there at that ref), else the same file (two plain paths share it)."""
    if old_dockerfile is not None:
        return Path(old_dockerfile)
    if old_ref is None:
        return Path(dockerfile)
    posix = dockerfile.replace("\\", "/")
    if posixpath.isabs(posix) or _DRIVE.match(dockerfile):
        return Path(dockerfile)  # not a path in the repository: both sides read it as it is
    found = _git_blob(old_ref, posix if posix.startswith("./") else f"./{posix}")
    if found.returncode != 0:
        return None  # added by the change: the old side has no image of its own
    folder = into / "old-dockerfile"
    folder.mkdir(exist_ok=True)
    out = folder / "Dockerfile"
    out.write_bytes(found.stdout)
    return out


def side_targets(
    args: argparse.Namespace,
    config: dict,
    platforms: list[str],
    sides: list[SideSetting],
    defaults: dict,
) -> list[list[Target]]:
    """Each side's targets. Its Pythons: -p, else its own (see SideSetting), else the other side's, else the running
    Python. Its platforms: -t or [tool.wheelgap] targets (with an Alpine image, Docker names mean musl), else its
    image's platform, else the other side's, else the defaults. glibc and musl: the flags, else its image's."""
    images = [side.image or other.image for side, other in zip(sides, sides[::-1], strict=True)]
    out = []
    for side, other, image in zip(sides, sides[::-1], images, strict=True):
        pythons = args.python or (([image.python] if image else None) or side.pythons or other.pythons) or None
        side_platforms = list(platforms)
        side_config = dict(config)
        if image is not None:
            if side_platforms and image.platform.startswith("musl-"):
                side_platforms = [musl_docker_names(item) for item in side_platforms]
            elif not side_platforms:
                side_platforms = [image.platform]
            side_config.update({k: v for k, v in (("glibc", image.glibc), ("musl", image.musl)) if v})
        glibc, musl = libc_versions(args, side_config)
        out.append(make_targets(pythons, side_platforms or None, glibc=glibc, musl=musl, **defaults))
    return out


def _arch(platform: str) -> str:
    """A Linux platform's architecture whatever its libc (`linux-x86_64` and `musl-x86_64` are both `x86_64`), so an
    image that moved between Debian and Alpine pairs its targets; any other platform is itself."""
    family, _, arch = platform.partition("-")
    return f"linux:{arch}" if family in ("linux", "musl") else platform


def pair_targets(new: list[Target], old: list[Target]) -> dict[Target, Target]:
    """For each new target, the old target it's compared with.

    The platform: the same one, else the same architecture across a change of libc (an image moved from Debian to
    Alpine: musl-x86_64 with linux-x86_64), else, when each side has one platform, that one. The Python: the same one,
    else the old side's newest of the same kind (a GIL Python with a GIL one, a free-threaded one with a free-threaded
    one: many packages have a 3.14 wheel and no 3.14t one, so 3.15 compared with 3.14t would hide their gaps), else the
    newest of the other kind (3.14t with 3.14). A new target with no old one is left out of the comparison."""

    def newest(t: Target) -> tuple[int, int]:
        return t.major, t.minor

    one = len({t.platform for t in old}) == 1 and len({t.platform for t in new}) == 1
    out = {}
    for t in new:
        same = [o for o in old if o.platform == t.platform]
        same = same or [o for o in old if _arch(o.platform) == _arch(t.platform)] or (list(old) if one else [])
        if not same:
            continue
        exact = [o for o in same if (o.major, o.minor, o.freethreaded) == (t.major, t.minor, t.freethreaded)]
        kind = [o for o in same if o.freethreaded == t.freethreaded]
        out[t] = exact[0] if exact else max(kind or same, key=newest)
    return out


def rekey(packages: dict[str, Package], old_of: dict[Target, Target], targets: list[Target]) -> dict[str, Package]:
    """The OLD side's packages keyed by the new side's targets: each new target gets what its old target had."""
    out = {}
    for key, pkg in packages.items():
        out[key] = Package(
            pkg.name,
            pkg.versions,
            {t: pkg.statuses.get(old_of[t], Status.NOT_NEEDED) if t in old_of else Status.NOT_NEEDED for t in targets},
            skips={t: pkg.skips[old_of[t]] for t in targets if t in old_of and old_of[t] in pkg.skips},
            direct={t: pkg.direct[old_of[t]] for t in targets if t in old_of and old_of[t] in pkg.direct},
            only_missing={t for t in targets if t in old_of and old_of[t] in pkg.only_missing},
        )
    return out


def interpreter_line(info: dict) -> str:
    """The text report's first line when the sides run on different Pythons or images."""
    old, new = info["old"], info["new"]
    if "image" in old and "image" in new and old["image"] != new["image"]:
        moved = f"{old['image']} → {new['image']}"
    else:
        moved = f"Python {', '.join(old['pythons'])} → {', '.join(new['pythons'])}"
    where = {side["from"] for side in (old, new) if side.get("from")}
    return f"{moved}" + (f" (from {' and '.join(sorted(where))})" if where else "") + ":"


# The main command's way to a simple index, which diff doesn't have.
_SIMPLE_ADVICE = "To use a simple index, pass --index-url instead."


def _check_index_url() -> None:
    """pypi.check_index_url's error, with advice diff can follow: it has no --index-url."""
    try:
        check_index_url()
    except SourceError as e:
        raise SourceError(
            str(e).replace(
                _SIMPLE_ADVICE,
                "wheelgap diff can't use a simple index (it has no --index-url): check each lockfile with "
                "wheelgap --index-url instead.",
            )
        ) from None


def _refuse_index_url(table: dict, where: str) -> None:
    """diff looks packages up on PyPI (or a WHEELGAP_INDEX_URL mirror) only, so the simple index the main command
    would use for `index-url` in [tool.wheelgap] would be ignored without a word: refuse it instead."""
    if table.get("index-url") is not None:  # set at all, as the main command reads it (an empty value is its error)
        raise SourceError(
            f"{where} sets index-url in [tool.wheelgap], which wheelgap diff doesn't read yet, so it would check "
            "PyPI instead of that index; check each lockfile with wheelgap instead, which uses it"
        )


def _input_index_url(path: str, label: str) -> None:
    """Refuse `index-url` in the pyproject.toml the main command would read for this input (for a REF:PATH, the
    copy from that ref). Only that key is read: diff takes its other settings from the NEW input's project."""
    pyproject = find_pyproject([path])
    if pyproject is None:
        return
    try:
        # Named as typed: a REF:PATH's copy sits in a temporary folder that's gone after the run.
        data = tomllib.loads(pyproject.read_text(encoding="utf-8-sig"))
        table = tool_table(data, f"the pyproject.toml beside {label}").get("wheelgap", {})
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SourceError(
            f"the pyproject.toml beside {label} can't be read, so its index-url isn't known: {e}"
        ) from None
    if not isinstance(table, dict):  # as load_config() says it for the NEW side's file
        raise SourceError(f"the pyproject.toml beside {label}: [tool.wheelgap] must be a table")
    _refuse_index_url(table, f"the pyproject.toml beside {label}")


def _main(argv: list[str] | None, prog: str) -> int:
    p = argparse.ArgumentParser(prog=prog, description=__doc__.splitlines()[0])
    p.add_argument(
        "old",
        metavar="OLD",
        help="the lockfile before the change (or a directory, or git's REF:PATH, e.g. origin/main:uv.lock; "
        "with --deps, a pinned name==1.2)",
    )
    p.add_argument("new", metavar="NEW", help="the lockfile after the change (in the same forms)")
    p.add_argument(
        "-p",
        "--python",
        action="append",
        default=[],
        metavar="VER",
        help="target Python, e.g. 3.13, 3.14t, or next / next-t for the newest CPython wheelgap knows "
        "(repeatable; default: [tool.wheelgap] python, else .python-version, else the running Python)",
    )
    p.add_argument(
        "-t", "--target", action="append", default=[], metavar="PLATFORM", help="target platform (repeatable)"
    )
    p.add_argument("--glibc", metavar="X.Y", help=f"glibc version for linux-* targets (default: {DEFAULT_GLIBC})")
    p.add_argument("--musl", metavar="X.Y", help=f"musl version for musl-* targets (default: {DEFAULT_MUSL})")
    p.add_argument(
        "--distro",
        metavar="NAME",
        help="default glibc/musl version from a distro, e.g. ubuntu-22.04 (does not select -t)",
    )
    p.add_argument("--macos", metavar="X.Y", help=f"minimum macOS for macos-* targets (default: {DEFAULT_MACOS})")
    p.add_argument("--ios", metavar="X.Y", help=f"minimum iOS for ios-* targets (default: {DEFAULT_IOS})")
    p.add_argument(
        "--android-api",
        metavar="N",
        help=f"minimum Android API level for android-* targets (default: {DEFAULT_ANDROID_API})",
    )
    p.add_argument(
        "--dockerfile",
        metavar="PATH",
        help="take each side's Python, platform and glibc or musl from this Dockerfile's final image, as wheelgap "
        "--dockerfile does: the new side's from PATH, the old side's from PATH at the old input's git ref "
        "(REF:PATH), so a base image bump is compared across the move. -p and -t still win",
    )
    p.add_argument(
        "--old-dockerfile",
        metavar="PATH",
        help="with --dockerfile, the old side's Dockerfile when the old input isn't a git ref",
    )
    p.add_argument("--json", action="store_true", help="print one JSON object instead of the text report")
    p.add_argument(
        "--deps",
        action="store_true",
        help="resolve two pinned PyPI package specs and compare their full dependency trees",
    )
    p.add_argument(
        "--fix",
        action="store_true",
        help="also say how to fix each listed gap, as wheelgap NEW --fix does: an upgrade first, else an unofficial "
        "gap wheel (looks the gap packages up on PyPI and reads wheelgap's gap wheel list)",
    )
    args = p.parse_args(argv)
    if args.old_dockerfile is not None and args.dockerfile is None:
        p.error("--old-dockerfile needs --dockerfile")
    if args.dockerfile is not None and args.deps:
        p.error("--dockerfile works on two lockfiles, not with --deps")
    if args.fix and args.deps:
        print("wheelgap: error: --fix works on two lockfiles, not with --deps", file=sys.stderr)
        if args.json:
            print(
                json.dumps(
                    {"error": {"message": "--fix works on two lockfiles, not with --deps", "type": "UsageError"}}
                )
            )
        return 2
    try:
        # As in the main command, before any lookup: a /simple URL there would make every package `unknown`.
        _check_index_url()
        config_inputs = _config_inputs(args.new, deps=args.deps)
        pyproject = find_pyproject(config_inputs)
        config = load_config(pyproject) if pyproject else {}
        if pyproject:
            _refuse_index_url(config, str(pyproject))
        glibc, musl = libc_versions(args, config)
        with tempfile.TemporaryDirectory(prefix="wheelgap-diff-") as tmp:
            read = []
            if not args.deps:
                for path in (args.old, args.new):
                    ref = git_ref_input(path)
                    if ref is None and not os.path.exists(path):
                        # As the main command says it: the argument as typed, not Python's FileNotFoundError.
                        raise SourceError(f"{path}: no such file")
                    read.append((read_git_ref(*ref, Path(tmp)) if ref is not None else path, ref))
                for (path, _), label in zip(read, (args.old, args.new), strict=True):
                    _input_index_url(path, label)  # before any lookup, for either side
            # The old side's own Python, read now so it can stand in for an unpinned new side's when markers are
            # matched below, as it does when the targets are made.
            old_set = project_python(read[0][0]) if read and not args.python else SideSetting()
            local_pythons = config.get("python") or read_python_version(project_dir(config_inputs))
            where = "[tool.wheelgap] python" if config.get("python") else ".python-version"
            local_set = SideSetting(local_pythons, where) if local_pythons else SideSetting()
            if args.python:
                new_set = SideSetting()
            elif read and (new_ref := read[1][1]) is not None:
                try:
                    new_set = project_python(read[1][0], strict=True)
                except SourceError as e:
                    # Name the ref's file as typed, not the temporary copy that's gone after the run.
                    folder = posixpath.dirname(new_ref[1].replace("\\", "/"))
                    shown = f"{new_ref[0]}:{folder}/" if folder else f"{new_ref[0]}:"
                    copy = str(Path(read[1][0]).parent) + os.sep
                    raise SourceError(str(e).replace(copy, shown)) from None
                if not new_set.pythons and not old_set.pythons:
                    # Neither ref names a Python: the working tree's (an uncommitted or ignored .python-version)
                    # still sets both sides', as before.
                    new_set = local_set
            else:
                new_set = local_set
            pythons = args.python or new_set.pythons
            platforms = args.target or config.get("targets", [])
            if not platforms and pyproject:
                # An unpinned new side runs on the old side's Python (side_targets), so match markers on that.
                platforms = load_uv_targets(pyproject, pythons or old_set.pythons or [running_python()])
                if platforms:
                    note = (
                        f"wheelgap: note: targets from {pyproject} [tool.uv] required-environments: "
                        f"{', '.join(platforms)}"
                    )
                    if any(p.startswith("musl-") for p in platforms):
                        note += "; Linux markers select both glibc and musl targets"
                    print(note, file=sys.stderr)
            apple_android = {
                "macos": args.macos or config.get("macos", DEFAULT_MACOS),
                "ios": args.ios or config.get("ios", DEFAULT_IOS),
                "android_api": args.android_api or config.get("android-api", DEFAULT_ANDROID_API),
            }
            targets = make_targets(pythons, platforms or None, glibc=glibc, musl=musl, **apple_android)
            if next_note := next_python_note(pythons or []):
                print(f"wheelgap: note: {next_note}", file=sys.stderr)
            new_file: Source | None = None  # the new side's source, when it's a file on disk (not git's REF:PATH)
            sides = []
            sources = []
            rows: list[Row] = []
            pdm_skip: dict[Target, dict] = {}
            installed: dict[Target, dict[int, Parent]] | None = None  # the NEW side's, from add_skipped
            old_of: dict[Target, Target] | None = None  # the old side's own target for each new one (#870)
            interpreter: dict | None = None
            # Neither side named a Python: no -p, no --dockerfile, no [tool.wheelgap] python or .python-version (#870).
            fallback = not args.python and not pythons
            if args.deps:
                if (index_variable := origin.index_env()) is not None:
                    raise SourceError(
                        f"--deps resolves from PyPI, but {index_variable} may point to another index; "
                        "unset it or compare lockfiles instead"
                    )
                pins = []
                for spec in (args.old, args.new):  # both checked before either is looked up
                    if Path(spec).exists():
                        raise SourceError(
                            "--deps takes two pinned package specs, not local files; omit --deps for lockfiles"
                        )
                    pins.append(_pinned_spec(spec))
                for pin in pins:
                    # A resolver refusal raises DepsError (exit 2); a package it couldn't read is `unknown`, which
                    # compares as it does for lockfiles.
                    results = check_packages([pin], targets, deps=True)
                    # A release PyPI doesn't have isn't an error to the resolver (it's `unknown`), but here it would
                    # report the other side's whole tree, or the package itself, as a change.
                    root = canonicalize_name(Requirement(pin[0]).name)
                    if not any(canonicalize_name(r.name) == root and r.version for r in results):
                        raise SourceError(f"--deps couldn't find {pin[0]}=={pin[1]} on PyPI")
                    sides.append(merge(results, targets))
                    # rows stays empty: comment suggestions are only for lockfiles.
                    sources.append(Source("api", pypi_only=True))
            else:
                old_targets = targets
                if args.dockerfile is not None or not args.python:
                    if args.dockerfile is not None:
                        if not Path(args.dockerfile).is_file():
                            raise SourceError(f"--dockerfile {args.dockerfile}: no such file")
                        new_set.image, new_set.dockerfile = _image(Path(args.dockerfile), args.dockerfile), "new"
                        old_ref = read[0][1][0] if read[0][1] is not None else None
                        old_path = old_dockerfile(args.dockerfile, args.old_dockerfile, old_ref, Path(tmp))
                        if old_path is None:
                            print(
                                f"wheelgap: note: {args.dockerfile} isn't in {old_ref}, so the old side is "
                                "checked on the new side's image",
                                file=sys.stderr,
                            )
                        else:
                            shown = args.old_dockerfile or (
                                f"{old_ref}:{args.dockerfile}" if old_ref is not None else args.dockerfile
                            )
                            try:
                                old_set.image, old_set.dockerfile = _image(old_path, shown), "old"
                            except DockerfileError as e:
                                # The base's image is only what the change is compared with: one wheelgap can't
                                # read (a FROM ubuntu the change replaced) mustn't fail the new side's check.
                                print(
                                    f"wheelgap: note: the old side is checked on the new side's image: {e}",
                                    file=sys.stderr,
                                )
                        for side in (old_set, new_set):
                            if side.image is not None:
                                side.where = "the Dockerfile"
                    targets, old_targets = side_targets(args, config, platforms, [new_set, old_set], {**apple_android})
                    fallback = fallback and not old_set.pythons and new_set.image is None and old_set.image is None
                    if set(old_targets) != set(targets):  # the order of .python-version's lines isn't a move
                        old_of = pair_targets(targets, old_targets)
                        interpreter = {
                            name: {
                                "pythons": list(dict.fromkeys(t.python for t in side_targets_)),
                                **({"from": side.where} if side.where else {}),
                                **({"image": side.image.image} if side.image is not None and side.image.image else {}),
                            }
                            for name, side, side_targets_ in (
                                ("old", old_set if old_set.pythons or old_set.image else new_set, old_targets),
                                ("new", new_set if new_set.pythons or new_set.image else old_set, targets),
                            )
                        }
                # With --dockerfile the image's platform is chosen, as -t is (the main command reads it so too).
                if not platforms and args.dockerfile is None:
                    targets, narrowed = lock_default_targets([Path(path) for path, _ in read], targets)
                    if narrowed is not None:
                        print(f"wheelgap: note: {narrowed}", file=sys.stderr)
                    if old_of is not None:
                        old_targets, _ = lock_default_targets([Path(path) for path, _ in read], old_targets)
                        old_of = pair_targets(targets, old_targets)
                # A Python a pdm.lock side's targets leave out isn't compared (as a uv.lock's requires-python), so it
                # isn't checked either: the main command's check would refuse it.
                pdm_skip = pdm_not_covered(
                    [_pdm_lock_targets(Path(path)) for path, _ in read],
                    targets,
                    [_lock_python_range(Path(path)) for path, _ in read],
                    old_of,
                )
                if old_of is not None:
                    # A new target with no old one to compare with isn't compared (pair_targets).
                    for t in targets:
                        if t not in old_of and t not in pdm_skip:
                            pdm_skip[t] = {
                                "sides": ["old"],
                                "python": t.python,
                                "reason": f"the old side has no target like {t.label(True)} to compare it with",
                                "unpaired": True,
                            }
                checked = [t for t in targets if t not in pdm_skip]
                for side_index, (path, ref) in enumerate(read):
                    if not checked:  # every target left out: nothing to check or compare
                        sides.append({})
                        sources.append(Source(str(path)))
                        continue
                    on = targets
                    if side_index == 0 and old_of is not None:
                        on = list(dict.fromkeys(old_of[t] for t in checked))
                    results, source, side_rows = _check_lockfile(
                        path, on if on is not targets else checked, online=False, offline=False
                    )
                    if ref is not None:
                        # An omitted parent or pdm.toml may name an index, so don't assume PyPI provenance.
                        source.pypi_only = False
                    packages = merge(results, on)
                    side_installed = add_skipped(packages, source, on)
                    if side_index == 0 and old_of is not None:
                        packages = rekey(packages, old_of, targets)
                    else:
                        rows, installed = side_rows, side_installed
                    sides.append(packages)
                    sources.append(source)
                if checked and read[1][1] is None:
                    new_file = sources[1]
    except Exception as e:  # unknown targets, unreadable or malformed lockfiles, a REF:PATH git can't read
        # The main command prints these without the exception's name, and their text is written for people.
        prefix = "" if isinstance(e, (SourceError, TargetError, DockerfileError)) else f"{type(e).__name__}: "
        print(f"wheelgap: error: {prefix}{e}", file=sys.stderr)
        if args.json:  # as the main command does, so scripts needn't parse stderr
            print(json.dumps({"error": {"message": str(e), "type": type(e).__name__}}))
        return 2

    report = compare(
        sides[0],
        sides[1],
        targets,
        {**pdm_skip, **not_covered(sources, targets, old_of)},
        behind_missing(sides[0], sides[1], sources[0], sources[1], targets, installed, old_of),
    )
    report.interpreter = interpreter
    if fallback:
        report.running_python = running_python()
        print(
            f"wheelgap: note: neither side names a Python (no -p, --dockerfile, [tool.wheelgap] python or "
            f".python-version), so both are checked on the Python wheelgap runs on, {report.running_python}",
            file=sys.stderr,
        )
    fixes = None
    if args.fix:
        try:
            fixes = add_fixes(report, rows, sources, targets)
        except Exception as e:  # like the suggestions below, --fix never changes the comparison or the exit code
            print(f"wheelgap: note: --fix couldn't work out the fixes ({type(e).__name__})", file=sys.stderr)
            for entry in report.worse + report.new:
                for side in entry["targets"].values():
                    side.pop("fix", None)
    if args.json:
        if new_file is not None:
            try:
                add_lines(report, rows, new_file)
            except Exception:
                pass  # a line only places an annotation: it must not change the comparison's report or exit code
        # The comment's release hints say what the Fix column already does, so they're only for a run without --fix.
        if os.environ.get("_WHEELGAP_ACTION_SUGGEST") == "1" and fixes is None:
            try:
                add_comment_suggestions(report, rows, sources, targets)
            except Exception:
                pass  # An optional lookup must not change the comparison's report or exit code.
        print(json_report(report, targets, fixes))
    else:
        if report.interpreter is not None:
            print(interpreter_line(report.interpreter))
        for line in report.lines + report.not_counted_lines:
            print(line)
        left_out = len(report.not_compared)
        print(summary(len(report.worse), len(report.new), left_out < len(targets), partial=left_out > 0))
        for line in fix_text(fixes, targets) if fixes is not None else []:
            print(line)
    for note in not_compared_notes(report):
        print(f"wheelgap: note: {note}", file=sys.stderr)
    if report.unchecked:
        print(f"wheelgap: note: couldn't check {', '.join(report.unchecked)} in either lockfile", file=sys.stderr)
    return 1 if report.worse or report.new else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
