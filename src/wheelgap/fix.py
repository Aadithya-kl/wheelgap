"""--fix: for each gap cell (a package on a target, `source` or `missing`, not --ignore'd), the way out, in order of
preference:

1. an upgrade to an official release: the one --suggest names for that target (suggest.suggest: the lowest newer
   release with a live, compatible wheel whose Requires-Python admits the target's Python, no pre-release unless the
   pin is one, and that keeps a wheel on every target the package has one on now);
2. an unofficial gap wheel of the pinned version from wheelgap's gap wheel index (gapwheels.fillable), the fallback;
3. none, with the reason, and the package's issue tracker where wheelgap has it; with --build-info, for a `source`
   cell on a Linux target, also the distro packages its sdist's build requirements prove the build needs
   (build.system_packages).

The releases come from the same lookups as --suggest (cli.release_lookups), so only names origin.known_pypi accepts
are looked up. Like the rest of --fix, nothing here changes a status, the summary or the exit code.
"""

from __future__ import annotations

import email.parser
import posixpath
import re
import shlex
import tomllib
import urllib.error
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from . import cache, gapwheels, pypi
from .build import RUST, BuildInfo, SystemPackages, system_packages
from .check import (
    ABI3_ON_FREETHREADED,
    Row,
    Status,
    _parsed_marker,
    _quote,
    _Value,
    _Variable,
    marker_value,
    reachable,
    rejection,
)
from .cutoff import before_cutoff, current_time, describe, is_duration, parse_cutoff
from .deps import METADATA_MAX_BYTES, _os_family
from .origin import known_pypi
from .sources import Package, Source, SourceError, _find_uv_settings, _script_metadata
from .suggest import DEADLINE, TIMEOUT, Suggestion, _has_wheel, _Seen
from .targets import Target

UPGRADE, GAP_WHEEL, NONE = "upgrade", "gap_wheel", "none"
# Why a cell has no fix (`reason` in --json).
NO_NEWER = "no_newer_release"  # looked up: no newer release has a wheel for the target (and no gap wheel fits)
LOSES = "loses_wheel"  # every newer release with a wheel for the target drops one the package has elsewhere
NOT_LOOKED_UP = "not_looked_up"  # the releases weren't looked up (see the why line), and no gap wheel fits
NO_BINARY = "no_binary"  # --no-binary: pip uses no wheel for it, so neither an upgrade nor a gap wheel helps
# uv.lock only, instead of LOSES: what the newer releases drop is only another Python's wheel, and uv may lock a
# release per Python (a fork), so `uv lock --upgrade-package NAME` may still fix it. wheelgap can't tell: try it.
UV_MAY_FORK = "uv_may_fork"
# --deps (#821) and uv.lock (#840): a dependency of another package whose requirement leaves the upgrade out.
HELD_BACK = "held_back"
# The reasons that mean no fix is known; NOT_LOOKED_UP and UV_MAY_FORK don't, so the summary counts them apart.
NO_FIX = (NO_NEWER, LOSES, NO_BINARY, HELD_BACK)

RESOLVE_NOTE = "wheelgap doesn't resolve dependencies: the rest of them must allow these releases."
# Inputs whose ranged requirement (Package.spec) is the user's own constraint, written in that input.
SPEC_KINDS = frozenset({"requirements", "pyproject", "script", "conda-env", None})


@dataclass(frozen=True)
class Cell:
    row: Row
    target: Target
    source: Source
    kind: str  # UPGRADE, GAP_WHEEL or NONE
    version: str | None = None  # UPGRADE: the release to move to (HELD_BACK: the newer release with the wheel)
    fill: gapwheels.Fill | None = None  # an unofficial gap wheel of the pinned version (for UPGRADE, the fallback)
    reason: str | None = None  # NONE: one of the reasons above
    abi3_only: bool = False  # NONE, on a free-threaded target: the release has abi3 wheels for its platform only
    # LOSES and UV_MAY_FORK: the nearest newer release with a wheel for the target, and the targets it has none for
    drops: tuple[str, tuple[Target, ...]] | None = None
    # LOSES: the project's own requirement that leaves that release out, where it would otherwise be UV_MAY_FORK
    blocked: Constraint | None = None
    # UPGRADE: when the release was uploaded after uv's exclude-newer for the package (#822), the cutoff and the time
    # it must be moved past (the upload of the release's last live file); uv can't pick the release before then.
    cutoff: tuple[datetime, datetime] | None = None
    # HELD_BACK: the packages whose requirement on it leaves `version` out, with that requirement. UPGRADE (a uv.lock,
    # #687): those packages, which the project doesn't pin to one release, so uv lock upgrades them with it.
    held: tuple[tuple[str, str], ...] = ()
    # NONE with a NO_FIX reason, --build-info: what to install to build it from source on the target's distro
    build: SystemPackages | None = None


@dataclass(frozen=True)
class Constraint:
    """The user's own requirement for an upgrade cell's package, as wheelgap read it, and whether the release fits."""

    file: str
    requirements: tuple[str, ...]  # NAME + specifier; when `allows` is False, only the ones that exclude the release
    allows: bool
    via: str = "requirement"  # or "constraint": a requirements file's -c constraints, which pip applies too


def gap_targets(row: Row, targets: list[Target]) -> list[Target]:
    return [t for t in targets if row.results[t] in (Status.SOURCE, Status.MISSING) and t not in row.ignored]


def abi3_only(row: Row, target: Target) -> bool:
    """Whether a free-threaded target's gap is down to abi3 wheels, by --explain's reason (check.rejection)."""
    pkg = row.package
    return target.freethreaded and any(
        f.endswith(".whl") and f not in pkg.yanked and rejection(f, target) == ABI3_ON_FREETHREADED
        for f in pkg.files or []
    )


def plan(
    gaps: list[Row],
    targets: list[Target],
    source_of: dict[int, Source],
    suggestions: dict[int, Suggestion],
    fills: list[gapwheels.Fill],
    not_looked_up: dict[int, str],
    parents: UvParents | None = None,
) -> list[Cell]:
    """One Cell per gap cell, in row and target order. `suggestions` and `not_looked_up` (why a package's releases
    weren't looked up) are by id() of the package; `fills` are gapwheels.fillable's. `parents` reads a uv.lock's
    packages' requirements (#840); without one, only what the lock itself records is read."""
    filled = {(id(f.row), f.target): f for f in fills}
    parents = parents if parents is not None else UvParents()
    cells = []
    held_instead: dict[int, Cell] = {}  # by id() of a cell upgraded with its holders: the cell it is otherwise
    for r in gaps:
        source = source_of[id(r.package)]
        found = suggestions.get(id(r.package))
        for t in gap_targets(r, targets):
            fill = filled.get((id(r), t))
            newer = None if found is None else found.found.get(t) or found.beyond.get(t, (None,))[0]
            blockers: tuple[tuple[str, str], ...] = ()
            if newer is not None and found is not None:
                if source.deps_imposed is not None:
                    blockers = held_by(r, t, source, newer)
                elif source.uv_packages is not None:
                    blockers = parents.held_by(r, t, source, found.wheeled.get(t, ()))
            landing = (
                _holders_let_in(source, r.package.key, t, targets, parents, blockers)
                if blockers and found is not None and t in found.found and _movable(source, blockers, t, parents)
                else None
            )
            if landing is not None:
                # #687: in a uv.lock, a parent from PyPI that the project doesn't pin to one release goes into the same
                # uv lock --upgrade-package command, when the release of it uv would pick lets in a release of the gap
                # package with the wheel: the one uv would land on, which the check line names (not the nearest).
                cells.append(Cell(r, t, source, UPGRADE, version=landing, fill=fill, held=blockers))
                held_instead[id(cells[-1])] = (
                    Cell(r, t, source, GAP_WHEEL, fill=fill)
                    if fill is not None
                    else Cell(r, t, source, NONE, version=newer, reason=HELD_BACK, held=blockers)
                )
                continue
            if blockers:
                # Another package in the tree requires a range that leaves the upgrade out (#821, #840).
                if fill is not None:
                    cells.append(Cell(r, t, source, GAP_WHEEL, fill=fill))
                else:
                    cells.append(Cell(r, t, source, NONE, version=newer, reason=HELD_BACK, held=blockers))
                continue
            if found is not None and t in found.found:
                cells.append(Cell(r, t, source, UPGRADE, version=found.found[t], fill=fill))
                continue
            if found is not None and t in found.beyond and found.cutoff is not None:  # only past exclude-newer
                version, uploaded = found.beyond[t]
                cells.append(Cell(r, t, source, UPGRADE, version=version, fill=fill, cutoff=(found.cutoff, uploaded)))
                continue
            if fill is not None:
                cells.append(Cell(r, t, source, GAP_WHEEL, fill=fill))
                continue
            if r.package.no_binary:
                reason = NO_BINARY
            elif id(r.package) in not_looked_up or found is None:
                reason = NOT_LOOKED_UP
            elif t in found.loses:
                drops = found.drops.get(t)
                # The release leaves the lost wheels' older Pythons out by Requires-Python: uv may lock the old release
                # there and the new one here (a fork per Python). pip can't, so only for a uv.lock.
                forks = source.kind == "uv" and t in found.python_drops
                blocked = None
                if forks and drops is not None:
                    # Not when the project's own requirement (as wheelgap reads it) leaves that release out: then
                    # uv lock --upgrade-package can't reach it, fork or not.
                    own = constraint(Cell(r, t, source, UPGRADE, version=drops[0]))
                    forks, blocked = own is None or own.allows, own if own is not None and not own.allows else None
                reason = UV_MAY_FORK if forks else LOSES
                cells.append(Cell(r, t, source, NONE, reason=reason, drops=drops, blocked=blocked))
                continue
            else:
                reason = NO_NEWER
            cells.append(Cell(r, t, source, NONE, reason=reason, abi3_only=abi3_only(r, t)))
    return _one_landing(cells, held_instead, parents)


def _one_landing(cells: list[Cell], held_instead: dict[int, Cell], parents: UvParents) -> list[Cell]:
    """#914: `uv lock --upgrade-package NAME` upgrades a package once, for every Python and platform of the lock, so
    when a gap upgraded with its holders lands on a release, the package's other upgrade cells get that release too,
    where it has their wheel (not their own nearest one, which would read as a split). When it hasn't, or another
    cell lands elsewhere, or one needs uv's exclude-newer moved, the cells that land through holders stay held."""
    by_row: dict[int, list[int]] = {}
    for i, c in enumerate(cells):
        if c.kind == UPGRADE:
            by_row.setdefault(id(c.row), []).append(i)
    out = list(cells)
    for indexes in by_row.values():
        landed = [i for i in indexes if id(cells[i]) in held_instead]
        if not landed:
            continue
        versions = {cells[i].version for i in landed}
        rest = [i for i in indexes if i not in landed]
        landing = next(iter(versions))
        if (
            len(versions) == 1
            and landing is not None
            and all(
                cells[i].cutoff is None
                and (
                    cells[i].version == landing
                    or parents.has_wheel(cells[i].source, cells[i].row.package.key, landing, cells[i].target)
                )
                for i in rest
            )
        ):
            for i in rest:
                out[i] = replace(cells[i], version=landing)
        else:
            for i in landed:
                out[i] = held_instead[id(cells[i])]
    return out


def _pinned_spec(spec: str) -> bool:
    """Whether a specifier on a holding package pins it (`==`, with or without a wildcard, or `===`): then `uv lock
    --upgrade-package` can't move it past that, so the hold stays. Any other bound (`<`, `<=`, `~=`, `>`, `>=`, `!=`)
    UvParents.upgrade applies when it picks the release uv would, as uv applies it, whatever its marker (uv 0.13.1
    doesn't fork the lock for a bound alone). Unreadable counts as a pin."""
    try:
        return any(s.operator in ("==", "===") for s in SpecifierSet(spec))
    except InvalidSpecifier:
        return True


def _movable(source: Source, blockers: tuple[tuple[str, str], ...], target: Target, parents: UvParents) -> bool:
    """A uv.lock (#687): whether every package holding a gap package back can be upgraded with it by name: each one
    is locked only from an index (not a path, a git repository or a URL, whose requirements upgrading doesn't change),
    nothing pins it to a release (see _holder_specs and _pinned_spec), the lock's [manifest] has no
    dependency-metadata at all (uv uses it instead of the requirements wheelgap reads), and uv resolves as it does by
    default (see _default_resolution). Anything unsure is not movable. Whether a release of it lets the newer one in is
    _holders_let_in's to say."""
    if source.kind != "uv" or source.uv_packages is None or not _default_resolution(source):
        return False
    manifest = source.uv_manifest if isinstance(source.uv_manifest, dict) else {}
    declared = manifest.get("dependency-metadata", [])
    # Any declared metadata stays held: uv uses it in place of what wheelgap reads from PyPI for the holder or for any
    # other package that requires the gap package or the holder, so a hold may hide there.
    if not isinstance(declared, list) or declared:
        return False
    for parent in dict.fromkeys(p for p, _ in blockers):
        key = canonicalize_name(parent)
        locked = [
            p for p in source.uv_packages if isinstance(p.get("name"), str) and canonicalize_name(p["name"]) == key
        ]
        if not locked or any(not isinstance(p.get("source"), dict) or "registry" not in p["source"] for p in locked):
            return False
        specs = _holder_specs(source, key, target, parents)
        if specs is None or any(_pinned_spec(s) for s in specs):
            return False
    return True


# The settings that change which release `uv lock --upgrade-package NAME` picks, each with the values that keep uv's
# default choice (the newest final release the constraints allow, one per fork as the default fork strategy
# forks), as the lock's [options] and as [tool.uv] (or a uv.toml, or a script's block) spell them.
_RESOLUTION_SETTINGS = (
    (("resolution-mode", "resolution"), ("highest",)),
    (("fork-strategy",), ("requires-python",)),
    (("prerelease-mode", "prerelease"), ("if-necessary-or-explicit", "if-necessary", "explicit", "disallow")),
)


def _default_resolution(source: Source) -> bool:
    """A uv.lock (#687): whether uv picks a holder's release as wheelgap reads it: the lock's [options], and the uv
    settings uv finds for the project (the lock folder's uv.toml or pyproject.toml [tool.uv], else a folder above it;
    for a script's lock, also the script's own [tool.uv]), set no resolution mode but `highest` (`lowest` and
    `lowest-direct` keep the lowest release the constraints allow), no fork strategy but `requires-python` (`fewest`
    may keep the release already locked for another Python), and no pre-release mode but those that pick a final release
    where one fits and a pre-release only where a specifier asks for one (`allow` picks pre-releases unasked; a
    specifier that asks is UvParents.upgrade's to refuse). Settings that can't be read count as set."""
    tables: list[object] = [] if source.uv_options is None else [source.uv_options]
    try:
        if source.uv_script is not None:
            script = Path(source.uv_script)
            tool = _script_metadata(script).get("tool", {})
            tables.append(tool.get("uv", {}) if isinstance(tool, dict) else None)
            folder = script.absolute().parent
        elif source.path is not None:
            folder = source.path.absolute().parent
        else:
            return False
        found = _find_uv_settings(folder)
    except (OSError, SourceError):
        return False
    if found is not None:
        tables.append(found[1])
    for table in tables:
        if not isinstance(table, dict):
            return False
        for names, defaults in _RESOLUTION_SETTINGS:
            if any(n in table and table[n] not in defaults for n in names):
                return False
    return True


def _holder_specs(
    source: Source,
    key: str,
    target: Target,
    parents: UvParents,
    moving: Collection[str] = (),
    registry: list[str] | None = None,
) -> list[str] | None:
    """A uv.lock (#687): every specifier uv applies to the holding package `key` when it upgrades it: the project's own
    requirements and dependency groups, the lock's [manifest] requirements, dependency groups and constraints, and
    the requirements of every other locked package that lists it among its dependencies, on any platform (uv lock
    resolves for every platform and Python at once, so a bound from a package installed only on Linux holds on Windows
    too). None when an override replaces them, one can't be read, or one's marker leaves unsure whether uv applies it
    at all (see _bound_applies): neither applying it nor leaving it out is safe then. `moving`: the packages upgraded
    with it, whose locked requirements are left out (their new release's are the caller's to apply). `registry`: a
    list that gets the specifiers from dependents locked from an index instead of the result (uv may move those
    dependents too, so the caller judges the pick with and without them); path and workspace ones stay in it."""
    entries = _uv_entries(source, key)
    if entries is None:
        return None
    # The lock's [manifest] requirements (a script's block, or a root with no [project] table) and its dependency
    # groups (a [dependency-groups]-only root) are the project's own requirements too.
    manifest = source.uv_manifest if isinstance(source.uv_manifest, dict) else {}
    groups = manifest.get("dependency-groups", {})
    for listed in [manifest.get("requirements", []), *(groups.values() if isinstance(groups, dict) else [])]:
        entries += (
            [(None, e) for e in listed if isinstance(e, dict) and _key(e) == key] if isinstance(listed, list) else []
        )
    specs = []
    for _, e in entries:
        spec, marker = e.get("specifier", ""), e.get("marker")
        if not isinstance(spec, str) or (marker is not None and not isinstance(marker, str)):
            return None
        if spec and not _bound_applies(marker, source):
            return None
        specs.append(spec)
    packages = source.uv_packages or []
    if len(packages) != len(source.packages):
        return None
    for i in range(len(packages)):
        p = packages[i]
        src, name = p.get("source"), p.get("name")
        if not isinstance(src, dict) or not isinstance(name, str):
            return None
        if "editable" in src or "virtual" in src or canonicalize_name(name) == key:
            continue  # the project's own members: _uv_entries read them
        if canonicalize_name(name) in moving or not _lists(p, key):
            continue
        requires = parents._requires_of(source, i, target)
        if requires is None:
            return None
        for k, spec, marker in requires:
            if k == key and spec:
                if not _bound_applies(marker, source):
                    return None
                (registry if registry is not None and "registry" in src else specs).append(spec)
    return specs


_PYTHON_MARKERS = frozenset({"python_version", "python_full_version"})


def _bound_applies(marker: str | None, source: Source) -> bool:
    """#687: whether uv surely applies a requirement on a holding package under `marker` when it locks, as wheelgap
    applies it (on every platform, as uv 0.13.1 does for a marker that only narrows the platform). Not when the
    marker names an extra (uv drops a requirement under an extra nothing asks for) or an unreadable marker, nor when
    it compares the Python version in a way that doesn't hold for every Python the lock's requires-python covers (uv
    drops a requirement whose marker can't hold there): with the marker's other comparisons taken as holding, it must
    hold for each such Python, at its first and a late patch release."""
    if not marker:
        return True
    parsed = _parsed_marker(marker)
    if parsed is None or _Variable is None or _Value is None:
        return False
    atoms: list[tuple] = []

    def walk(items: list) -> None:
        for item in items:
            if isinstance(item, list):
                walk(item)
            elif isinstance(item, tuple):
                atoms.append(item)

    walk(parsed._markers)
    names = {n.value for a in atoms for n in a if isinstance(n, _Variable)}
    if not names or names & {"extra", "extras", "dependency_groups"}:
        return False
    if not names & _PYTHON_MARKERS:
        return True
    requires = source.requires_python
    pythons = [
        p
        for p in ("2.7", *(f"3.{minor}" for minor in range(50)))
        if requires is not None and pypi._supports_python({"requires_python": requires}, p)
    ]
    if not pythons:
        return False

    def holds(items: list, environment: dict[str, str]) -> bool | None:
        groups: list[list[bool | None]] = [[]]
        for item in items:
            if item == "or":
                groups.append([])
            elif isinstance(item, list):
                groups[-1].append(holds(item, environment))
            elif isinstance(item, tuple):
                groups[-1].append(atom(item, environment))
        results = [False if False in g else None if None in g else True for g in groups]
        return True if True in results else None if None in results else False

    def atom(node: tuple, environment: dict[str, str]) -> bool | None:
        if not {n.value for n in node if isinstance(n, _Variable)} & _PYTHON_MARKERS:
            return True  # another comparison (the platform): taken as holding
        parts = []
        for n in node:
            quoted = _quote(n.value) if isinstance(n, _Value) else str(n.value)
            if quoted is None:
                return None
            parts.append(quoted)
        try:
            return Marker(" ".join(parts)).evaluate(environment)
        except Exception:  # an operator or version packaging can't compare
            return None

    for python in pythons:
        for patch in ("0", "99"):
            if (
                holds(parsed._markers, {"python_version": python, "python_full_version": f"{python}.{patch}"})
                is not True
            ):
                return False
    return True


def _lists(package: dict, key: str) -> bool:
    """Whether a uv.lock [[package]] lists `key` among its dependencies, under any extra or marker."""
    listed = package.get("dependencies", [])
    edges = [d for d in listed if isinstance(d, dict)] if isinstance(listed, list) else []
    optional = package.get("optional-dependencies", {})
    for group in optional.values() if isinstance(optional, dict) else []:
        edges += [d for d in group if isinstance(d, dict)] if isinstance(group, list) else []
    return any(_key(d) == key for d in edges)


def _holders_let_in(
    source: Source,
    key: str,
    target: Target,
    targets: list[Target],
    parents: UvParents,
    holders: tuple[tuple[str, str], ...],
) -> str | None:
    """A uv.lock (#687): the release of the gap package `key` that `uv lock --upgrade-package` lands on when the
    packages holding it back are upgraded with it, when that release has the wheel for the target; else None, and the
    hold stays. For each holder, the release uv would pick (UvParents.pick: looked up on PyPI) must admit the target's
    Python, keep a wheel on every target the locked release has one on, and require nothing that leaves out a locked
    release of another package (uv may then keep everything where it is, if the project bounds that package; wheelgap
    doesn't resolve, so the hold stays either way). Then `key` lands where uv would take it (see _land). A holder that
    pins it exactly (pydantic pins pydantic-core) moves it to that pin, often past the nearest release with the
    wheel. A dependent locked from an index may be moved by uv too, so its locked bound may or may not hold: the pick
    is made with and without such bounds, and both must pass (the lower one is named). When a lookup can't run (no
    requests: offline, another index, a mirror; a failed fetch) or anything is unsure, the hold stays."""
    moving = {canonicalize_name(p) for p, _ in holders}
    moved: dict[str, str] = {}
    wanted: list[str] = []
    for holder in sorted(moving):
        registry: list[str] = []
        specs = _holder_specs(source, holder, target, parents, registry=registry)
        if specs is None:
            return None
        picked = parents.pick(source, holder, [*specs, *registry], target, targets)
        if picked is None:
            return None
        if registry:
            alone = parents.pick(source, holder, specs, target, targets)
            if alone is None or alone[1] != picked[1]:
                return None  # uv may move the dependent that bounds it, and pick another release of it
        upgraded = parents.release_requires(source, holder, picked, target)
        if upgraded is None:
            return None
        moved[holder] = picked[1]
        for k, spec, marker in upgraded:
            if not spec or k == holder:
                continue
            if k == key:
                if not _bound_applies(marker, source):
                    return None
                wanted.append(spec)
                continue
            if _leaves_out_locked(source, [(k, spec, marker)], key, {}) is not False:
                return None
    # The project's own and every other locked dependent's requirements on it: the holders' are replaced above.
    registry = []
    others = _holder_specs(source, key, target, parents, moving=moving, registry=registry)
    if others is None:
        return None
    landing = _land(source, key, target, targets, parents, [*wanted, *others, *registry], moved)
    if registry:
        unbounded = _land(source, key, target, targets, parents, [*wanted, *others], moved)
        if landing is None or unbounded is None:
            return None
        landing = min(landing, unbounded, key=Version)
    return landing


_STEPS = 20  # releases _land steps down past before it gives up


def _land(
    source: Source,
    key: str,
    target: Target,
    targets: list[Target],
    parents: UvParents,
    specs: list[str],
    moved: dict[str, str],
) -> str | None:
    """#914: the release of the locked package `key` uv lands on under `specs`, with the holders moved to `moved`:
    pick's release, unless its own requirements leave out the locked release of a package the command doesn't move
    (uv keeps that one and takes an older release of `key`, so this steps down too). It must be newer than the
    locked release and have the wheel for the target; else, or when anything is unsure, None."""
    try:
        locked = [Version(str(p.get("version"))) for p in source.uv_packages or [] if _key(p) == key]
    except InvalidVersion:
        return None
    passed: list[str] = []
    for _ in range(_STEPS):
        picked = parents.pick(source, key, [*specs, *passed], target, targets)
        if picked is None:
            return None
        releases, text, cutoff = picked
        if not locked or not all(Version(text) > v for v in locked):
            return None  # not an upgrade
        requires = parents.release_requires(source, key, picked, target)
        if requires is None:
            return None
        conflict = _leaves_out_locked(source, requires, key, moved)
        if conflict is None:
            return None
        if conflict:
            passed.append(f"!={text}")
            continue
        return text if _has_wheel(releases, text, target, {}, cutoff) else None
    return None


def _leaves_out_locked(source: Source, requires: list[_Req], key: str, moved: dict[str, str]) -> bool | None:
    """Whether any of `requires` (but those on `key`) leaves out the locked release of another package, or for a
    package in `moved`, the release it moves to. None when that can't be told: an unreadable specifier or version, or
    one that leaves a release out under a marker uv may drop (see _bound_applies)."""
    for k, spec, marker in requires:
        if not spec or k == key:
            continue
        versions = [moved[k]] if k in moved else [p.get("version") for p in source.uv_packages or [] if _key(p) == k]
        try:
            if all(SpecifierSet(spec).contains(Version(str(v)), prereleases=True) for v in versions):
                continue
        except (InvalidSpecifier, InvalidVersion):
            return None
        return True if _bound_applies(marker, source) else None
    return False


def _buildable(c: Cell) -> bool:
    """A cell with no fix (a NO_FIX reason) whose target builds the release from source."""
    return c.kind == NONE and c.reason in NO_FIX and c.row.results[c.target] == Status.SOURCE


def buildable_rows(cells: list[Cell]) -> list[Row]:
    """The rows with a cell with_build can answer for: --fix --build-info reads only these rows' sdists, not those of
    packages an upgrade or a gap wheel already fixes."""
    return list({id(c.row): c.row for c in cells if _buildable(c)}.values())


def with_build(cells: list[Cell], build_info: dict[int, BuildInfo]) -> list[Cell]:
    """The cells, with `build` set on each one with no fix (a NO_FIX reason) whose target builds the release from
    source, where `build_info` (--build-info's answers, by id() of the package) proves what the build needs."""
    out = []
    for c in cells:
        info = build_info.get(id(c.row.package))
        if info is not None and _buildable(c):
            c = replace(c, build=system_packages(info, c.target))
        out.append(c)
    return out


def held_by(row: Row, target: Target, source: Source, version: str) -> tuple[tuple[str, str], ...]:
    """--deps: the other packages in the resolved tree whose requirement on the row's package leaves `version` out,
    with that requirement (#821). Empty without --deps, and when none does: then what holds it back is a -c constraint,
    the cutoff or the user's own range, which the upgrade line names. For a uv.lock, see UvParents.held_by."""
    if source.deps_imposed is None:
        return ()
    index = next((i for i, p in enumerate(source.packages) if p is row.package), None)
    out = []
    for parent, spec in source.deps_imposed.get(target, {}).get(index, []) if index is not None else []:
        try:
            if spec and not SpecifierSet(spec).contains(Version(version), prereleases=True):
                out.append((parent, f"{row.package.name}{spec}"))
        except (InvalidSpecifier, InvalidVersion):
            continue
    return tuple(dict.fromkeys(out))


# A parent's requirement as (canonical name, specifier, marker): from a wheel's METADATA, PyPI's JSON or the lock.
_Req = tuple[str, str, str | None]
_PYPI_FILES = "files.pythonhosted.org"


def _pypi_file(url: object) -> bool:
    """Whether a lock's file URL is plainly a file on PyPI's own file host (https, no port, user, query or fragment):
    the only host a parent's metadata file is fetched from, so a private index's URL never gets a request."""
    if not isinstance(url, str) or "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == _PYPI_FILES
        and parts.netloc == _PYPI_FILES
        and port is None
        and not parts.query
        and not parts.fragment
        and parts.path.endswith(".whl")
    )


def _lock_requires(listed: object) -> list[_Req] | None:
    """A uv.lock [package.metadata] requires-dist (a source tree's: directory, path, URL), as uv read it when it
    locked; None when it isn't there or isn't the shape uv writes."""
    if not isinstance(listed, list):
        return None
    out: list[_Req] = []
    for d in listed:
        if not isinstance(d, dict) or not isinstance(d.get("name"), str):
            return None
        spec, marker = d.get("specifier", ""), d.get("marker")
        if not isinstance(spec, str) or (marker is not None and not isinstance(marker, str)):
            return None
        out.append((canonicalize_name(d["name"]), spec, marker))
    return out


def _parsed(listed: list[str]) -> list[_Req]:
    """Requires-Dist lines as _Req; InvalidRequirement for one that doesn't parse."""
    out: list[_Req] = []
    for line in listed:
        req = Requirement(line)
        out.append((canonicalize_name(req.name), str(req.specifier), str(req.marker) if req.marker else None))
    return out


def _newest_first(releases: dict) -> list[str]:
    """The final releases of a project's `releases` mapping, newest first; invalid versions are skipped."""
    found = []
    for text in releases:
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        if not version.is_prerelease:
            found.append((version, text))
    return [text for _, text in sorted(found, reverse=True)]


def _lowest_python(requires: str | None) -> str | None:
    """The lowest Python ("3.9") a lock's requires-python admits, as wheelgap compares a file's Requires-Python with
    one (pypi._supports_python); None when it has none or it can't be read."""
    try:
        SpecifierSet(requires or "")
    except InvalidSpecifier:
        return None
    if requires is None:
        return None
    pythons = ("2.7", *(f"3.{minor}" for minor in range(50)))
    return next((p for p in pythons if pypi._supports_python({"requires_python": requires}, p)), None)


def _filename(url: str) -> str:
    return posixpath.basename(unquote(urlsplit(url).path))


def _narrows_to(edge: dict, package: dict) -> bool:
    """Whether a uv.lock edge names this [[package]] entry: its name, and its version and source where the edge gives
    them (uv writes them when the name has more than one entry)."""
    if _key(edge) is None or _key(edge) != _key(package):
        return False
    if "version" in edge and edge["version"] != package.get("version"):
        return False
    return "source" not in edge or edge["source"] == package.get("source")


def _edges(package: dict, extras: frozenset[str]) -> list[dict]:
    """A uv.lock package's dependency edges, and those of its optional dependencies for `extras`."""
    deps = package.get("dependencies", [])
    out = [d for d in deps if isinstance(d, dict)] if isinstance(deps, list) else []
    optional = package.get("optional-dependencies", {})
    for name, group in optional.items() if isinstance(optional, dict) else []:
        if isinstance(name, str) and canonicalize_name(name) in extras and isinstance(group, list):
            out += [d for d in group if isinstance(d, dict)]
    return out


def _fork_holds(package: dict, target: Target) -> bool:
    """Whether uv locked this [[package]] entry for the target, by its resolution-markers (a fork per Python or
    platform): only when one of them holds there, or it has none. Undecided counts as not, so no claim is made."""
    markers = package.get("resolution-markers")
    if markers is None:
        return True
    if not isinstance(markers, list) or not all(isinstance(m, str) for m in markers):
        return False
    return not markers or any(marker_value(m, target) is True for m in markers)


@dataclass
class UvParents:
    """--fix on a uv.lock (#840): which locked packages hold a gap package back, by their requirement on it. A hold is
    claimed only when wheelgap is sure of it, since it replaces the upgrade line: anything unsure leaves that line.

    A parent's requirements come from the lock for a source tree ([package.metadata] requires-dist), and otherwise,
    for a package from PyPI only, as deps.py reads them: the METADATA of the wheel the target installs (else a pure
    one), else two other platforms' wheels that must agree, and PyPI's JSON only for a release with no wheel at all.
    Metadata files are fetched only from files.pythonhosted.org; each fetch is tried once, within suggest.TIMEOUT, and
    all of them within suggest.DEADLINE. `failed` collects the parents whose requirements a fetch couldn't read, by
    name, for a note."""

    private: Collection[str] | None = None  # origin.private_names; None: nothing is fetched
    simple_index: str | None = None
    read_cache: bool = True
    write_cache: bool = True
    failed: dict[str, str] = field(default_factory=dict)
    _requires: dict[tuple[str, ...], list[_Req] | None] = field(default_factory=dict)
    _installed: dict[tuple[int, Target], frozenset[int]] = field(default_factory=dict)
    _release_lists: dict[str, dict | None] = field(default_factory=dict)
    _now: datetime | None = None
    _end: float | None = None

    def held_by(
        self, row: Row, target: Target, source: Source, releases: tuple[str, ...]
    ) -> tuple[tuple[str, str], ...]:
        """The locked packages installed on `target` whose requirement on the row's package (under the markers and
        extras they're installed with there) leaves out every one of `releases`, the newer releases with a wheel for
        the target, with that requirement. Empty when none is certain to."""
        pkg, packages = row.package, source.uv_packages or []
        manifest = source.uv_manifest if isinstance(source.uv_manifest, dict) else {}
        overrides = manifest.get("overrides", [])
        if any(isinstance(o, dict) and _key(o) == pkg.key for o in (overrides if isinstance(overrides, list) else [])):
            return ()  # uv takes the override's range in place of every package's requirement
        if pkg.version is None or not releases or len(packages) != len(source.packages):
            return ()
        try:
            current, newer = Version(pkg.version), [Version(v) for v in releases]
        except InvalidVersion:
            return ()
        same = [j for j, p in enumerate(source.packages) if p.key == pkg.key and p.version == pkg.version]
        if len(same) != 1:  # none, or one per source: which entry the edges name can't be told apart here
            return ()
        installed, child = self.installed(source, target), packages[same[0]]
        out: list[tuple[str, str]] = []
        for i in sorted(installed):
            p = packages[i]
            src, name = p.get("source"), p.get("name")
            # A workspace member's requirement is the project's own: constraint() names it on the upgrade line.
            if not isinstance(src, dict) or "editable" in src or "virtual" in src or not isinstance(name, str):
                continue
            if canonicalize_name(name) == pkg.key or not _fork_holds(p, target):
                continue
            extras = self._extras(source, i, target, installed)
            if not any(
                _narrows_to(d, child) and marker_value(d.get("marker"), target) is True for d in _edges(p, extras)
            ):
                continue  # the lock doesn't say this package installs the row's release here
            requires = self._requires_of(source, i, target)
            if requires is None:
                continue
            specs = [s for k, s, m in requires if k == pkg.key and s and marker_value(m, target, extras=extras) is True]
            try:
                allowed = SpecifierSet(",".join(specs))
            except InvalidSpecifier:
                continue
            # What was read must allow the locked release, as uv's did; then it rules out every newer one with a wheel.
            if not specs or not allowed.contains(current, prereleases=True):
                continue
            if not any(allowed.contains(v, prereleases=True) for v in newer):
                out.append((name, f"{pkg.name}{','.join(dict.fromkeys(specs))}"))
        return tuple(dict.fromkeys(out))

    def installed(self, source: Source, target: Target) -> frozenset[int]:
        if (id(source), target) not in self._installed:
            self._installed[id(source), target] = frozenset(reachable(source, target))
        return self._installed[id(source), target]

    def _extras(self, source: Source, i: int, target: Target, installed: frozenset[int]) -> frozenset[str]:
        """The extras a locked package is certainly installed with on `target`: those asked for by a plain dependency
        edge (not an optional one) of an installed package whose marker holds there. Fewer extras only leave
        requirements out, so a hold is never claimed on an extra that may be off."""
        packages = source.uv_packages or []
        found: set[str] = set()
        for j in installed:
            deps = packages[j].get("dependencies", [])
            for d in deps if isinstance(deps, list) else []:
                if not isinstance(d, dict) or not _narrows_to(d, packages[i]):
                    continue
                asked = d.get("extra", d.get("extras", []))
                if isinstance(asked, list) and marker_value(d.get("marker"), target) is True:
                    found |= {canonicalize_name(e) for e in asked if isinstance(e, str)}
        return frozenset(found)

    def _requires_of(self, source: Source, i: int, target: Target) -> list[_Req] | None:
        p, pkg = (source.uv_packages or [])[i], source.packages[i]
        src, name, version = p.get("source"), p.get("name"), p.get("version")
        if not isinstance(src, dict) or not isinstance(name, str) or not isinstance(version, str):
            return None
        if "registry" not in src:  # a source tree: uv recorded what it read
            meta = p.get("metadata")
            return _lock_requires(meta.get("requires-dist") if isinstance(meta, dict) else None)
        if (
            self.private is None
            or pypi.index_url() != pypi.DEFAULT_INDEX
            or not pypi.is_pypi(src.get("registry"))
            or not known_pypi(pkg, source, simple_index=self.simple_index, private=self.private)
        ):
            return None
        wheels = p.get("wheels", [])
        if not isinstance(wheels, list) or not all(isinstance(w, dict) for w in wheels):
            return None
        return self._requires_in(name, version, [w.get("url") for w in wheels], target)

    def _requires_in(
        self, name: str, version: str, urls: list[object], target: Target, note: bool = True
    ) -> list[_Req] | None:
        """A PyPI release's requirements, from the METADATA of the wheel among `urls` (its wheels' URLs) that the
        target installs, else a pure one, else two other platforms' that must agree; from PyPI's JSON only when it
        has no wheel at all. `note`: a fetch that fails is named in `failed`."""
        if not all(_pypi_file(u) for u in urls):
            return None  # a wheel on another host, or a local one: its metadata isn't fetched
        files = [(u, _filename(u)) for u in urls if isinstance(u, str)]
        own = [f for f in files if rejection(f[1], target) is None]
        pure = [f for f in files if f[1].endswith("-none-any.whl")]
        if own or pure:
            chosen = [(own or pure)[0]]
        elif files:
            # As deps.py does: one wheel per operating system, the target's own first, and two that must agree.
            by_os: dict[str, tuple[str, str]] = {}
            for f in files:
                by_os.setdefault(_os_family(f[1].removesuffix(".whl").rsplit("-", 1)[-1]), f)
            mine = _os_family(target.platform.replace("-", "_"))
            chosen = sorted(by_os.values(), key=lambda f: _os_family(f[1].rsplit("-", 1)[-1]) != mine)[:2]
            if len(chosen) < 2:
                return None
        else:
            chosen = []
        key = (name, version, *(u for u, _ in chosen))
        if key not in self._requires:
            self._requires[key] = self._read(name, version, [u for u, _ in chosen], note)
        return self._requires[key]

    def _read(self, name: str, version: str, urls: list[str], note: bool = True) -> list[_Req] | None:
        why = None
        try:
            if not urls:
                return self._from_json(name, version)
            answers = [self._metadata(u + ".metadata") for u in urls]
            if any(sorted(a) != sorted(answers[0]) for a in answers):
                return None  # its wheels for other platforms list different dependencies
            return _parsed(answers[0])
        except InvalidRequirement:
            return None
        except urllib.error.HTTPError as e:
            why = f"HTTP {e.code}"
        except pypi.DeadlineExceeded:
            why = "out of time"
        except pypi.ResponseTooLarge:
            why = "answer too large"
        except Exception:  # no connection, a slow or cut-off answer, a page that isn't a metadata file
            why = "no usable answer"
        if note:
            self.failed.setdefault(name, why)
        return None

    def upgrade(
        self, source: Source, key: str, specs: list[str], target: Target, targets: list[Target]
    ) -> list[_Req] | None:
        """#687: the requirements of the release of the locked package `key` that `uv lock --upgrade-package` would
        pick (see pick), read from its wheel's METADATA on PyPI. None, and the hold stays, when there's no such
        release or its requirements can't be read."""
        picked = self.pick(source, key, specs, target, targets)
        return None if picked is None else self.release_requires(source, key, picked, target)

    def release_requires(
        self, source: Source, key: str, picked: tuple[dict, str, datetime | None], target: Target
    ) -> list[_Req] | None:
        """The requirements of a release pick() picked, from its wheel's METADATA on PyPI; None when unread."""
        releases, text, cutoff = picked
        live = [e for e in before_cutoff(pypi._files(releases[text]), cutoff) if not e.get("yanked")]
        name = next((p.get("name") for p in source.uv_packages or [] if _key(p) == key), None)
        wheels = [e.get("url") for e in live if e["filename"].endswith(".whl")]
        return self._requires_in(name if isinstance(name, str) else key, text, wheels, target, note=False)

    def has_wheel(self, source: Source, key: str, version: str, target: Target) -> bool:
        """Whether a release of the locked package `key`, looked up by pick(), has a live wheel for `target` that was
        uploaded before uv's exclude-newer for it. False when that can't be told."""
        releases = self._release_lists.get(key)
        locked = next((i for i, p in enumerate(source.uv_packages or []) if _key(p) == key), None)
        if releases is None or locked is None or version not in releases or len(source.packages) <= locked:
            return False
        try:
            cutoff = upload_cutoff(source, source.packages[locked], self._time())
        except ValueError:
            return False
        return _has_wheel(releases, version, target, {}, cutoff)

    def pick(
        self, source: Source, key: str, specs: list[str], target: Target, targets: list[Target]
    ) -> tuple[dict, str, datetime | None] | None:
        """#687: the release of the locked package `key` that uv lock would move it to, looked up on PyPI: the newest
        final release with a live file uploaded before uv's exclude-newer for it, that every one of `specs` allows,
        with its project's releases and that cutoff. None, and the hold stays, when that release's Requires-Python
        leaves out the lowest Python the lock's requires-python admits (uv forks the lock by Python then) or the
        target's Python, when it has no wheel for a target the locked release has one for (it would trade one gap for
        another), or when it can't be told: nothing is fetched (offline), the package or the run's index isn't PyPI,
        the fetch fails, a specifier asks for a pre-release, an upload time can't be read."""
        packages = source.uv_packages or []
        locked = [i for i, p in enumerate(packages) if _key(p) == key]
        floor = _lowest_python(source.requires_python)
        if (
            not locked
            or floor is None
            or self.private is None
            or pypi.index_url() != pypi.DEFAULT_INDEX
            or len(packages) != len(source.packages)
        ):
            return None
        for i in locked:
            src = packages[i].get("source")
            if not (
                isinstance(src, dict)
                and pypi.is_pypi(src.get("registry"))
                and known_pypi(source.packages[i], source, simple_index=self.simple_index, private=self.private)
            ):
                return None
        try:
            allowed = [SpecifierSet(s) for s in specs]
            if any(Version(one.version.removesuffix(".*")).is_prerelease for s in allowed for one in s):
                return None  # uv may pick a pre-release a specifier asks for
        except (InvalidSpecifier, InvalidVersion):
            return None
        releases = self._releases(key)
        if releases is None:
            return None
        try:
            cutoff = upload_cutoff(source, source.packages[locked[0]], self._time())
        except ValueError:
            return None
        if any(upload_cutoff(source, source.packages[i], self._time()) != cutoff for i in locked[1:]):
            return None
        picked = None
        for text in _newest_first(releases):
            try:
                live = [e for e in before_cutoff(pypi._files(releases[text]), cutoff) if not e.get("yanked")]
            except ValueError:  # an unreadable file list, or a file of unknown age: which release uv picks is unsure
                return None
            if not live or not all(s.contains(text, prereleases=True) for s in allowed):
                continue  # uv doesn't see it, or a specifier leaves it out
            # A release that leaves out an older Python the lock covers makes uv fork the lock by Python (the default
            # fork strategy), with this release only on the newer side and another on the older: wheelgap doesn't
            # follow a fork, and a pin on either side holds the gap package back on every side, so the hold stays.
            if not all(pypi._supports_python(e, floor) for e in live):
                return None
            picked = text, live
            break
        if picked is None:
            return None
        text, live = picked
        python = f"{target.major}.{target.minor}"
        if not all(pypi._supports_python(e, python) for e in live):
            return None
        # Keep every wheel: on each target where a locked release has a wheel, the new one must have one too.
        now_seen: _Seen = {}
        new_seen: _Seen = {}
        for i in locked:
            version = packages[i].get("version")
            if not isinstance(version, str) or version not in releases:
                return None
            for k in targets:
                if _has_wheel(releases, version, k, now_seen) and not _has_wheel(releases, text, k, new_seen, cutoff):
                    return None
        return releases, text, cutoff

    def _releases(self, key: str) -> dict | None:
        """The package's releases (pypi.fetch_releases), fetched once, within the run's limits; None on a failure."""
        if key not in self._release_lists:
            try:
                timeout, end = self._left()
                self._release_lists[key] = pypi.fetch_releases(key, timeout=timeout, deadline=end)
            except Exception:  # an HTTP error, no connection, out of time, too large, no release list
                self._release_lists[key] = None
        return self._release_lists[key]

    def _time(self) -> datetime:
        """One time for every exclude-newer duration the holders' lookups count back from."""
        if self._now is None:
            self._now = current_time()
        return self._now

    def _left(self) -> tuple[float, float]:
        """(timeout, deadline) for the next fetch; DeadlineExceeded once the run's lookups are out of time."""
        if self._end is None:
            self._end = pypi._clock() + DEADLINE
        left = self._end - pypi._clock()
        if left <= 0:
            raise pypi.DeadlineExceeded()
        return min(TIMEOUT, left), self._end

    def _metadata(self, url: str) -> list[str]:
        index = pypi.index_url()
        if self.read_cache and (cached := cache.load_metadata(index, url)) is not None:
            return cached
        timeout, end = self._left()
        text = pypi.fetch_text(url, max_bytes=METADATA_MAX_BYTES, timeout=timeout, attempts=1, deadline=end)
        parsed = email.parser.Parser().parsestr(text)
        if not parsed.get("Metadata-Version"):  # a proxy's or captive portal's page answers 200 too
            raise ValueError("not a metadata file")
        requires = parsed.get_all("Requires-Dist") or []
        if self.write_cache:
            cache.save_metadata(index, url, requires)
        return requires

    def _from_json(self, name: str, version: str) -> list[_Req] | None:
        """PyPI's `requires_dist`, read from the release's first upload: only for a release with no wheel at all."""
        timeout, end = self._left()
        data = pypi.fetch_json(
            f"{pypi.index_url()}/{quote(canonicalize_name(name))}/{quote(version)}/json",
            timeout=timeout,
            attempts=1,
            max_bytes=pypi.RELEASES_MAX_BYTES,
            deadline=end,
        )
        files = data.get("urls") if isinstance(data, dict) else None
        info = data.get("info") if isinstance(data, dict) else None
        listed = info.get("requires_dist") if isinstance(info, dict) else None
        if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
            return None
        if any(not isinstance(f.get("filename"), str) or f["filename"].endswith(".whl") for f in files):
            return None  # it has wheels the lock doesn't list: their metadata is what counts
        if not isinstance(listed, list) or not all(isinstance(r, str) for r in listed):
            return None  # an old sdist's metadata may leave them out even when setup.py has some
        return _parsed(listed)


def transitive(row: Row, target: Target, source: Source) -> bool:
    """--deps: whether the row's package is reached through another package on the target (not a direct requirement)."""
    return source.deps_paths is not None and len(row.via.get(target, ())) > 1


def upload_cutoff(source: Source, pkg: Package, now: datetime | None = None) -> datetime | None:
    """uv's exclude-newer for a package, which `uv lock --upgrade-package` applies too (#822): from a uv.lock's
    [options] (exclude-newer-package, else exclude-newer-span, a duration counted back from now as uv counts it each
    time it locks, else exclude-newer), or as a pyproject.toml or script sets it (Package.exclude_newer); None for
    other inputs. ValueError, naming the setting, when one uv recorded in a uv.lock can't be read. A duration counts
    back from `now` (default: the current time): pass one time for the whole run."""
    return _cutoff(source, pkg, now)[0]


def cutoff_span(source: Source, pkg: Package) -> str | None:
    """The duration a package's cutoff counts back from now, as written (P850D, "850 days"); None for a fixed time."""
    try:
        return _cutoff(source, pkg)[1]
    except ValueError:
        return None


def _cutoff(source: Source, pkg: Package, now: datetime | None = None) -> tuple[datetime | None, str | None]:
    if source.kind != "uv":
        setting = cutoff_setting(source, pkg.key)
        span = next(
            (
                d[len(setting) + 4 : d.index('" is ')]
                for d in source.exclude_newer_durations
                if d.startswith(f'{setting} = "')
            ),
            None,
        )
        return pkg.exclude_newer, span
    options = source.uv_options
    if options is None:
        return None, None
    recorded = f"that uv recorded in {source.label}"
    if not isinstance(options, dict):
        raise ValueError(f"the [options] {recorded}")
    per = options.get("exclude-newer-package", {})
    if not isinstance(per, dict):
        raise ValueError(f"the exclude-newer-package table {recorded}")
    named: dict[str, tuple[str, object]] = {canonicalize_name(n): (n, v) for n, v in per.items()}
    try:
        if pkg.key in named:
            value = named[pkg.key][1]
            if value is False:
                return None, None
            # uv records a duration as { timestamp = "0001-01-01T00:00:00Z", span = "P850D" }: the span counts.
            if isinstance(value, dict):
                value = value["span"] if "span" in value else value.get("timestamp")
            return parse_cutoff(value, now), value if isinstance(value, str) and is_duration(value) else None
        if (span := options.get("exclude-newer-span")) is not None:
            return parse_cutoff(span, now), span if isinstance(span, str) else None
        if (value := options.get("exclude-newer")) is not None:
            return parse_cutoff(value, now), value if isinstance(value, str) and is_duration(value) else None
    except ValueError:
        what = f"exclude-newer-package for {named[pkg.key][0]}" if pkg.key in named else "exclude-newer"
        raise ValueError(f"the {what} {recorded}") from None
    return None, None


def cutoff_setting(source: Source, key: str) -> str:
    """The uv setting that gives a package its cutoff: exclude-newer-package NAME, or exclude-newer."""
    options = source.uv_options if source.kind == "uv" else None
    per = options.get("exclude-newer-package", {}) if isinstance(options, dict) else source.exclude_newer_package
    named: dict[str, str] = {canonicalize_name(n): n for n in per} if isinstance(per, dict) else {}
    return f"exclude-newer-package {named[key]}" if key in named else "exclude-newer"


def cutoff_text(cell: Cell, code: Callable[[str], str]) -> str:
    """What an upgrade past exclude-newer needs, for its line (empty for one within it). For a duration, which uv
    counts back from the time it locks, the release's upload time only: the cutoff itself moves every run."""
    if cell.cutoff is None:
        return ""
    setting = cutoff_setting(cell.source, cell.row.package.key)
    past = describe(cell.cutoff[1])
    if (span := cutoff_span(cell.source, cell.row.package)) is not None:
        return f"needs uv's {code(setting)} span ({span}) shortened, or set to a time past {past}"
    return f"needs uv's {code(setting)} moved past {past}"


def _uv_entries(source: Source, key: str) -> list[tuple[str | None, dict]] | None:
    """A uv.lock's entries for `key` in its own projects' (editable or virtual) dependencies and dependency groups,
    each with that project's name, and in its [manifest] constraints (no name); None when an override replaces them
    (uv then ignores them)."""
    manifest = source.uv_manifest if isinstance(source.uv_manifest, dict) else {}
    if any(isinstance(o, dict) and _key(o) == key for o in manifest.get("overrides", [])):
        return None
    entries: list[tuple[str | None, dict]] = []
    for p in source.uv_packages or []:
        src, meta, name = p.get("source"), p.get("metadata"), p.get("name")
        if not (isinstance(src, dict) and ("editable" in src or "virtual" in src) and isinstance(meta, dict)):
            continue
        owner = name if isinstance(name, str) else None
        entries += [(owner, d) for d in meta.get("requires-dist", []) if isinstance(d, dict)]
        groups = meta.get("requires-dev", {})
        for group in groups.values() if isinstance(groups, dict) else []:
            entries += [(owner, d) for d in group if isinstance(d, dict)] if isinstance(group, list) else []
    entries += [(None, c) for c in manifest.get("constraints", []) if isinstance(c, dict)]
    return [(owner, e) for owner, e in entries if _key(e) == key]


def _uv_specifiers(source: Source, key: str, target: Target) -> list[str] | None:
    """The specifiers a uv.lock's own projects (workspace members: editable or virtual) write for `key` in their
    dependencies and dependency groups, plus the lock's [manifest] constraints, that apply on `target` by their
    markers (#823); None when there are none to go by, when a marker can't be decided there, or when an override
    replaces them (uv then ignores them). An `extra == ...` marker counts as holding: uv locks every extra."""
    listed = _uv_entries(source, key)
    if listed is None:
        return None
    found = []
    for e in (e for _, e in listed):
        marker = e.get("marker")
        if marker is not None and not isinstance(marker, str):
            return None
        # Each extra the marker names counts as selected (uv locks them all); any other unknown leaves it undecided.
        extras = frozenset(_EXTRA_RE.findall(marker)) if marker else None
        holds = marker_value(marker, target, extras=extras or None)
        if holds is None:
            return None
        if holds:
            found.append(e)
    if not found or any(not isinstance(e.get("specifier", ""), str) for e in found):
        return None
    return [e.get("specifier", "") for e in found]


_EXTRA_RE = re.compile(r"""\bextra\s*==\s*['"]([^'"]+)['"]""")


PRERELEASE_TEXT = "a pre-release"


def prerelease(version: str | None) -> bool:
    """Whether an upgrade's release is a pre-release (suggest names one only for a pre-release pin: one final release
    for every target comes first, then one pre-release for every target, then a split)."""
    try:
        return version is not None and Version(version).is_prerelease
    except InvalidVersion:
        return False


def _key(entry: dict) -> str | None:
    name = entry.get("name")
    return canonicalize_name(name) if isinstance(name, str) else None


def constraint(cell: Cell, shown: bool = True) -> Constraint | None:
    """The user's own constraint on an upgrade cell's package, only where wheelgap already reads one: a uv.lock's
    project requirements, or a ranged requirement in a requirements file, pyproject.toml, script or the command line.
    None otherwise (a transitive dependency, a Poetry or PDM lock, ...): then nothing is said. The file is named as
    the text names it (Source.shown), or with `shown` false as --json's sources labels the input."""
    pkg, source = cell.row.package, cell.source
    if cell.version is None:
        return None
    if source.kind == "uv" and source.uv_script is None:
        specs = _uv_specifiers(source, pkg.key, cell.target)
        file = source.uv_pyproject.name if source.uv_pyproject is not None else "pyproject.toml"
    elif source.kind == "requirements" and (pinned := source.constraint_specs.get(pkg.key)):
        # pip applies the file's -c constraints too: one there holds the package back whatever its line says.
        specs, file = sorted(pinned), _name(source, shown)
        reqs_shown = [f"{pkg.name}{s}" for s in specs]
        return _judged(cell, specs, reqs_shown, file, "constraint")
    elif source.deps_paths is not None and (pkg.spec or pkg.written_spec) and source.kind in SPEC_KINDS:
        # --deps: a direct requirement's range, as its input writes it (a dependency's is never the user's own).
        if transitive(cell.row, cell.target, source):
            return None
        specs, file = [pkg.written_spec or pkg.spec or ""], _name(source, shown)
    elif pkg.spec and source.kind in SPEC_KINDS:
        written = pkg.written_spec
        try:
            same = written is not None and SpecifierSet(written) == SpecifierSet(pkg.spec)
        except InvalidSpecifier:
            same = False
        # A requirements file names the file whose line it is: a -r include's, not the top file's (#826).
        file = _origin_file(pkg.origin, source, shown) if source.kind == "requirements" else _name(source, shown)
        specs = [written if same and written else pkg.spec]
    else:
        return None
    if not specs:
        return None
    specs = [s for s in specs if s]  # a bare name bounds nothing
    return _judged(cell, specs, [f"{pkg.name}{s}" for s in specs], file, "requirement")


def _name(source: Source, shown: bool = True) -> str:
    return source.shown if shown else source.label


def _origin_file(origin: str | None, source: Source, shown: bool = True) -> str:
    """The requirements file whose line it is, as the source's label names files: the top file is the label itself
    (a subfolder's is `svc/requirements.txt`), and an include's path, relative to the top file, sits in the label's
    folder. `shown`: the label the text uses (Source.shown), else --json's."""
    label = _name(source, shown)
    if not origin or origin == "--deps" or (source.path is not None and origin == source.path.name):
        return label  # the top file, or a --deps dependency, which has no line of its own
    folder = posixpath.dirname(label)
    return posixpath.normpath(posixpath.join(folder, origin)) if folder else origin


def _judged(cell: Cell, specs: list[str], shown: list[str], file: str, via: str) -> Constraint | None:
    """Whether cell's release is within each of specs (shown as `shown`); None when one can't be read."""
    try:
        version = Version(cell.version or "")
        sets = [SpecifierSet(s) for s in specs]
    except (InvalidVersion, InvalidSpecifier):
        return None
    out = [text for text, ss in zip(shown, sets, strict=True) if not ss.contains(version, prereleases=True)]
    if out:
        return Constraint(file, tuple(dict.fromkeys(out)), allows=False, via=via)
    return Constraint(file, tuple(dict.fromkeys(shown)), allows=True, via=via)


def counts(cells: list[Cell]) -> dict[str, int]:
    """--json's fix_summary: gaps is the sum of the others. `none` counts only the gaps with no known fix; a gap whose
    releases weren't looked up (not_looked_up) or that uv may fork (uv_may_fork) is counted apart."""
    return {
        "gaps": len(cells),
        UPGRADE: sum(c.kind == UPGRADE for c in cells),
        GAP_WHEEL: sum(c.kind == GAP_WHEEL for c in cells),
        NONE: sum(c.kind == NONE and c.reason in NO_FIX for c in cells),
        NOT_LOOKED_UP: sum(c.kind == NONE and c.reason == NOT_LOOKED_UP for c in cells),
        UV_MAY_FORK: sum(c.kind == NONE and c.reason == UV_MAY_FORK for c in cells),
    }


def _once(cells: list[Cell]) -> list[Cell]:
    """One cell per package, version, target and way out: a package that two inputs pin at the same version is
    listed once (_by_package), so it's counted once too (#868)."""
    seen: dict[tuple[object, ...], Cell] = {}
    for c in cells:
        key = (c.row.package.key, c.row.package.version, c.target, c.kind, c.reason, c.version)
        seen.setdefault(key, c)
    return list(seen.values())


def summary_line(cells: list[Cell]) -> str:
    """Only upgrades count as fixed: a gap wheel is unofficial, so it's counted on its own, and so are the gaps that
    weren't checked for an upgrade, which aren't known to have no fix. A package two inputs pin is counted once, as
    it's listed (--json's fix_summary counts each input's entry in `packages`)."""
    cells = _once(cells)
    n = counts(cells)
    packages = len({(c.row.package.key, c.row.package.version) for c in cells})
    gaps = f"{n['gaps']} gap{'s' * (n['gaps'] != 1)} ({packages} package{'s' * (packages != 1)} × "
    gaps += f"{'its' if packages == 1 else 'their'} targets)"
    line = (
        f"--fix: {gaps}: {n[UPGRADE]} can be fixed by upgrading to an official release; "
        f"{n[GAP_WHEEL]} only by an unofficial gap wheel; "
        f"{n[NONE]} {'has' if n[NONE] == 1 else 'have'} no fix yet"
    )
    if unchecked := n[NOT_LOOKED_UP]:
        line += f"; {unchecked} {'was' if unchecked == 1 else 'were'}n't checked for an upgrade"
    if forks := n[UV_MAY_FORK]:
        line += f"; {forks} may be fixed by an upgrade uv locks per Python"
    return line + "."


def _plain(text: str) -> str:
    return text


def _code(text: str) -> str:
    return f"`{text}`"  # names, versions, specifiers, file labels and commands made of them: no backticks in them


def _by_package(cells: list[Cell]) -> dict[tuple[str, str, str | None], list[Cell]]:
    """Cells grouped by (name as the first input writes it, pinned version, upgrade version), in order: one group for
    a package that two inputs pin, however each spells its name (#868)."""
    grouped: dict[tuple[str, str | None, str | None], list[Cell]] = {}
    for c in cells:
        grouped.setdefault((c.row.package.key, c.row.package.version, c.version), []).append(c)
    return {
        (cs[0].row.package.name, cs[0].row.package.version or "?", version): cs
        for (_, _, version), cs in grouped.items()
    }


def _labels(cells: list[Cell], multi_py: bool) -> str:
    return ", ".join(dict.fromkeys(c.target.label(multi_py) for c in cells))


def _pins(cells: list[Cell]) -> list[str]:
    """NAME==VERSION per upgrade, each once, in order."""
    return list(dict.fromkeys(f"{c.row.package.name}=={c.version}" for c in cells))


def _hashed(cells: list[Cell]) -> bool:
    return any(c.row.package.hashes for c in cells)


_UV_EXPORT_HEADER = "autogenerated by uv via the following command:"
_PDM_HEADER = "@generated by PDM"
_PLAIN_PATH = re.compile(r"[A-Za-z0-9._/+@:~-]+")
_UV_LOCK_OPTIONS = ("--script", "--project", "--directory")  # export options that pick which lock `uv lock` updates


def _export_header(source: Source) -> tuple[str, str] | None:
    """("uv", its `uv export` command) or ("pdm", "") when a requirements file comes from a lock export (#824).

    `uv export` writes "This file is autogenerated by uv via the following command:" with the command on the next
    comment line; `pdm export` writes "This file is @generated by PDM." with no command. Those files are regenerated
    from a lock, not edited or pip-compiled: pip-compile has no .in file to work from, so its command fails.
    `poetry export` writes no header, so it can't be told apart. Only the first lines are read.
    """
    path = source.path
    if path is None:
        return None
    lines: list[str] = []
    try:
        with path.open(encoding="utf-8-sig") as f:  # a BOM (Windows editors) mustn't hide line 1
            for _ in range(10):
                line = f.readline(1000)
                if not line:
                    break
                lines.append(line.strip())
    except (OSError, UnicodeError):
        return None
    comments = [line.lstrip("#").strip() for line in lines if line.startswith("#")]
    for i, text in enumerate(comments):
        if text.endswith(_UV_EXPORT_HEADER) and i + 1 < len(comments) and comments[i + 1].startswith("uv export"):
            return "uv", comments[i + 1].replace("`", "")  # shown inside a Markdown code span
        if text.startswith("This file is " + _PDM_HEADER):
            return "pdm", ""
    return None


def _uv_lock_options(command: str) -> str | None:
    """The --script / --project / --directory options of a `uv export` command, for the matching `uv lock`.

    None when one of their values isn't a plain path (quotes, spaces, `$(...)`): the header is someone else's text,
    and wheelgap mustn't hand it back inside a command of its own to copy and run."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    kept: list[str] = []
    for i, word in enumerate(words):
        name, eq, value = word.partition("=")
        if name not in _UV_LOCK_OPTIONS:
            continue
        if not eq:
            value = words[i + 1] if i + 1 < len(words) else ""
        if not _PLAIN_PATH.fullmatch(value):
            return None
        kept += [word] if eq else [word, value]
    return "".join(f" {w}" for w in kept)


@dataclass
class _Advice:
    """The text and exact, optional machine-readable steps from the same decision."""

    lines: list[str]
    command: list[str] | None = None
    cwd: str | None = None
    edits: tuple[Edit, ...] = ()
    then: list[list[str]] = field(default_factory=list)
    reason: str | None = None


def how(source: Source, cells: list[Cell], code: Callable[[str], str] = _plain) -> list[str]:
    """What to run or change to move the packages to the releases of these upgrade cells."""
    return _advice(source, cells, code).lines


def _advice(source: Source, cells: list[Cell], code: Callable[[str], str] = _plain) -> _Advice:
    first = _cutoff_lines(cells, code)
    edits = [c for c in cells if not _no_edit(c)]
    # A -c constraint that leaves the release out holds it back whatever the line says: relax it first.
    relax = _relax_lines([c for c in cells if _no_edit(c) or _blocking(c, "constraint")], code)
    if not (first or relax or edits):  # a --deps dependency nothing seen holds back: pin it in the input
        edits = cells
    plan = _how(source, edits, code) if edits else _Advice([])
    if first or relax:
        return _Advice(
            first + relax + plan.lines,
            reason="The cutoff or a constraint must be changed before an exact command can be given.",
        )
    if len(edits) != len(cells):
        return _Advice(plan.lines, reason="Some dependencies have no exact edit or command of their own.")
    return plan


def _no_edit(c: Cell) -> bool:
    """Whether the input has nothing to change for this cell beyond what the cutoff and relax lines say: a --deps
    dependency, which has no line of its own, or a pyproject.toml's or script's requirement that already allows the
    release, held back only by the cutoff."""
    if transitive(c.row, c.target, c.source):
        return True
    return (
        c.cutoff is not None
        and c.source.kind in ("pyproject", "script")
        and ((own := constraint(c)) is None or own.allows)
    )


def _blocking(c: Cell, via: str = "requirement") -> Constraint | None:
    """The user's own requirement (or, with via "constraint", -c constraint) that leaves the cell's release out."""
    own = constraint(c)
    return own if own is not None and not own.allows and own.requirements and own.via == via else None


# A requirement's name and extras as written (`asyncpg[sa]`, `PyYAML`), before its version specifier.
_HEAD = re.compile(r"\s*[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\s*(?:\[[^\]]*\])?\s*")


def relaxed(requirement: str, version: str) -> str | None:
    """A requirement that leaves `version` out, as its file writes it, with only its version specifier changed to let it
    in (`asyncpg[sa] == 0.29.0; python_version >= '3.10'` -> `asyncpg[sa]>=0.30.0; python_version >= '3.10'`): at
    least that release, then the clauses that still allow it and bound it from above (<3, !=2.1.1), in the order
    written; an exclusion below the release is moot. The name's spelling, the extras and the marker stay as written.
    The lock's release no longer satisfies it, so a plain `uv lock` has to move it. None when it can't be read."""
    try:
        req, v = Requirement(requirement), Version(version)
    except (InvalidRequirement, InvalidVersion):
        return None
    head = _HEAD.match(requirement)
    if req.url or head is None:
        return None
    body, semicolon, marker = requirement[head.end() :].partition(";")
    spec = body.strip()
    if spec.startswith("(") and spec.endswith(")"):  # PEP 508's NAME (SPEC) form
        spec = spec[1:-1]
    kept = []
    for clause in (c.strip() for c in spec.split(",") if c.strip()):
        try:
            s = next(iter(SpecifierSet(clause)))
        except (InvalidSpecifier, StopIteration):
            return None
        if s.operator not in ("<", "<=", "!=") or not s.contains(v, prereleases=True):
            continue
        try:
            if s.operator == "!=" and Version(s.version) < v:
                continue
        except InvalidVersion:  # a wildcard (!=0.29.*): kept
            pass
        kept.append(str(s))
    out = requirement[: head.end()].rstrip() + ",".join([f">={version}", *kept])
    if semicolon:
        out += body[len(body.rstrip()) :] + semicolon + marker  # the marker and the spacing before it, as written
    try:
        new = Requirement(out)
    except InvalidRequirement:
        return None
    if (new.name, new.extras, str(new.marker)) != (req.name, req.extras, str(req.marker)):
        return None
    return out if new.specifier.contains(v, prereleases=True) else None


@dataclass(frozen=True)
class Edit:
    """A requirement to change before uv can lock an upgrade: in `file` (a pyproject.toml, as the advice names it, or a
    script with a `# /// script` block), `old` exactly as written there, to `new`."""

    file: str
    old: str
    new: str
    script: bool = False


def _specs(requirements: Collection[str]) -> list[str]:
    """Each requirement's specifier, normalized, to compare what the lock recorded with what a file writes."""
    out = []
    for r in requirements:
        try:
            out.append(str(Requirement(r).specifier))
        except InvalidRequirement:
            out.append(f"? {r}")
    return sorted(set(out))


def _left_out(written: list[str], key: str, target: Target, version: Version) -> list[str]:
    """The requirements among `written` (as a file writes them) for the package `key` whose specifier leaves `version`
    out and whose marker holds on the target, or can't be decided there (platform_release >= '0'): one that may hold
    may hold the release back, and leaving it out would send uv lock --upgrade-package against it."""
    out = []
    for text in written:
        try:
            req = Requirement(text)
        except InvalidRequirement:
            continue
        if canonicalize_name(req.name) != key:
            continue
        marker = str(req.marker) if req.marker else None
        holds = (
            True
            if marker is None
            else marker_value(marker, target, extras=frozenset(_EXTRA_RE.findall(marker)) or None)
        )
        if holds is not False and req.specifier and not req.specifier.contains(version, prereleases=True):
            out.append(text)
    return out


def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _written(data: dict, root: bool) -> list[str]:
    """The requirements a pyproject.toml writes that uv locks: [project] dependencies and optional-dependencies,
    [dependency-groups], [tool.uv] dev-dependencies and, for the workspace root, constraint-dependencies."""
    project, tool = _table(data.get("project")), _table(data.get("tool"))
    uv = _table(tool.get("uv"))
    out = _strings(project.get("dependencies"))
    for table in (project.get("optional-dependencies"), data.get("dependency-groups")):
        for group in table.values() if isinstance(table, dict) else []:
            out += _strings(group)
    out += _strings(uv.get("dev-dependencies"))
    if root:
        out += _strings(uv.get("constraint-dependencies"))
    return out


def lock_requirements(cell: Cell) -> list[str]:
    """For an upgrade cell of a uv.lock, the requirements (NAME + specifier) uv recorded from the project or script
    that leave the release out: what `uv lock --upgrade-package` can't move past."""
    source, pkg = cell.source, cell.row.package
    if source.kind != "uv" or cell.version is None:
        return []
    if source.uv_script is None:
        entries = [e for _, e in _uv_entries(source, pkg.key) or []]
    else:
        manifest = source.uv_manifest if isinstance(source.uv_manifest, dict) else {}
        entries = [e for e in manifest.get("requirements", []) if isinstance(e, dict) and _key(e) == pkg.key]
    texts = []
    for e in entries:
        spec, marker = e.get("specifier", ""), e.get("marker")
        if isinstance(spec, str) and spec and (marker is None or isinstance(marker, str)):
            texts.append(f"{pkg.name}{spec}" + (f"; {marker}" if marker else ""))
    try:
        found = _left_out(texts, pkg.key, cell.target, Version(cell.version))
    except InvalidVersion:
        return []
    return list(dict.fromkeys(t.split(";", 1)[0] for t in found))


def _holders(cell: Cell) -> list[str]:
    """The uv.lock's own projects (workspace members, editable path packages) whose recorded requirement leaves the
    cell's release out: their metadata is what `uv lock --refresh-package NAME` reads again."""
    pkg, out = cell.row.package, []
    try:
        version = Version(cell.version or "")
    except InvalidVersion:
        return []
    for owner, e in _uv_entries(cell.source, pkg.key) or []:
        spec, marker = e.get("specifier", ""), e.get("marker")
        if owner and isinstance(spec, str) and spec and (marker is None or isinstance(marker, str)):
            if _left_out([f"{pkg.name}{spec}" + (f"; {marker}" if marker else "")], pkg.key, cell.target, version):
                out.append(owner)
    return list(dict.fromkeys(out))


def edits(cell: Cell) -> tuple[Edit, ...] | None:
    """For an upgrade cell of a uv.lock: the edits that let the release in, each requirement quoted from the file that
    writes it (a workspace member's own pyproject.toml, a script's `# /// script` block). () when nothing the project
    writes holds it back; None when something does but wheelgap can't tell exactly what or where (the file can't be
    read, or the files don't say what the lock recorded): then no edit is directed. A requirement whose marker
    can't be decided on the target counts as holding it back."""
    source, pkg = cell.source, cell.row.package
    recorded = lock_requirements(cell)
    if not recorded or cell.version is None:
        return ()
    try:
        version = Version(cell.version)
    except InvalidVersion:
        return None
    found: list[tuple[str, str]] = []
    if source.uv_script is not None:
        try:
            block = _script_metadata(Path(source.uv_script))
        except (OSError, SourceError):
            return None
        written = _left_out(_strings(block.get("dependencies")), pkg.key, cell.target, version)
        found = [(source.uv_script, w) for w in written]
    else:
        if source.path is None:
            return None
        base, folder = source.path.parent, str(source.uv_pyproject.parent) if source.uv_pyproject is not None else "."
        members = ["."] + [
            where
            for p in source.uv_packages or []
            if isinstance(src := p.get("source"), dict)
            for where in [src.get("editable", src.get("virtual"))]
            if isinstance(where, str)
        ]
        for member in dict.fromkeys(posixpath.normpath(m) for m in members):
            rel = posixpath.normpath(posixpath.join(member, "pyproject.toml"))
            try:
                data = tomllib.loads((base / rel).read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, tomllib.TOMLDecodeError):
                return None
            written = _left_out(_written(data, root=rel == "pyproject.toml"), pkg.key, cell.target, version)
            shown = rel if folder == "." else str(Path(folder) / rel)
            found += [(shown, w) for w in written]
    # What the files write must be what the lock recorded: else the lock is stale, or a setting wheelgap doesn't read
    # (a uv.toml's constraint-dependencies) holds it back, and an edit named here could leave the lock as it is.
    if not found or _specs([w for _, w in found]) != _specs(recorded):
        return None
    out = []
    for file, old in found:
        if (new := relaxed(old, cell.version)) is None:
            return None
        out.append(Edit(file, old, new, script=source.uv_script is not None))
    return tuple(dict.fromkeys(out))


def _relax_lines(cells: list[Cell], code: Callable[[str], str]) -> list[str]:
    """For cells with no line of their own to change, the user's own requirement or -c constraint to relax."""
    out: dict[str, None] = {}
    for c in cells:
        if (own := constraint(c)) is not None and not own.allows and own.requirements:
            reqs = ", ".join(map(code, own.requirements))
            where = f"the -c constraints of {code(own.file)}" if own.via == "constraint" else code(own.file)
            out[f"Relax {reqs} in {where} so it allows {code(f'{c.row.package.name}=={c.version}')}."] = None
    return list(out)


def _cutoff_lines(cells: list[Cell], code: Callable[[str], str]) -> list[str]:
    """One line for the releases uploaded after uv's exclude-newer: each setting to change, and what to (#822)."""
    changes: dict[str, list[datetime]] = {}
    pins: list[str] = []
    for c in cells:
        if c.cutoff is None:
            continue
        pins += [f"{c.row.package.name}=={c.version}"]
        setting = cutoff_setting(c.source, c.row.package.key)
        if (span := cutoff_span(c.source, c.row.package)) is not None:
            # A duration's cutoff moves with every run: name the duration, never the time it gives now.
            change = f"shorten uv's {code(setting)} span ({span}), or set it to a time past {{past}}"
        else:
            change = f"move uv's {code(setting)} ({describe(c.cutoff[0])}) past {{past}}"
        changes.setdefault(change, []).append(c.cutoff[1])
    if not changes:
        return []
    pins = list(dict.fromkeys(pins))
    one = len(pins) == 1
    said = ", and ".join(change.format(past=describe(max(times))) for change, times in changes.items())
    return [
        f"First {said}: {', '.join(map(code, pins))} {'was' if one else 'were'} uploaded after "
        f"{'its' if one else 'their'} cutoff, so uv can't pick {'it' if one else 'them'} before that."
    ]


def _uv_blocked(source: Source, cells: list[Cell]) -> str | None:
    """Why no uv lock command fits a uv.lock source, though the text names one: None when one does."""
    if source.uv_script is None and source.path is not None and source.path.name != "uv.lock":
        return f"uv lock updates the uv.lock in this folder, not {source.path.name}."
    overridden = list(
        dict.fromkeys(c.row.package.name for c in cells if _uv_entries(source, c.row.package.key) is None)
    )
    if overridden:
        return (
            f"The lock's [manifest] overrides name {', '.join(overridden)}, and uv lock can't move past an override: "
            "change the override first."
        )
    return None


def _how(source: Source, cells: list[Cell], code: Callable[[str], str] = _plain) -> _Advice:
    pins = _pins(cells)
    label = code(source.shown)
    kind = source.kind
    names = list(dict.fromkeys(c.row.package.name for c in cells))
    bare_args = [arg for name in names for arg in ("--upgrade-package", name)]
    cwd = str(source.path.parent.absolute()) if source.path is not None else None
    blocked = _uv_blocked(source, cells) if kind == "uv" else None

    def exact(
        lines: list[str],
        command: list[str],
        cwd: str | None,
        changes: tuple[Edit, ...] = (),
        *,
        then: list[list[str]] | None = None,
    ) -> _Advice:
        if blocked is not None:
            return _Advice(lines, reason=blocked)
        if cwd is None:
            return _Advice(lines, reason="The working directory is not known.")
        # The same written requirement can need different edits on different targets.
        if len({(e.file, e.old) for e in changes}) != len(changes):
            return _Advice(lines, reason="The same requirement needs different edits on different targets.")
        return _Advice(lines, command, cwd, changes, then or [])

    if kind == "uv":
        # Bare names: uv applies NAME==VERSION to every Python the lock covers, so a release whose Requires-Python
        # leaves out an older one in requires-python makes the lock unsatisfiable; a bare name upgrades each fork.
        # #687: the packages whose requirement holds one back are upgraded with it, and uv picks their release.
        movers = list(dict.fromkeys(p for c in cells for p, _ in c.held))
        bare_args = [arg for n in dict.fromkeys([*names, *movers]) for arg in ("--upgrade-package", n)]
        bare = " ".join(bare_args)
        also = ""
        if movers:
            one = len(movers) == 1
            held_names = ", ".join(map(code, dict.fromkeys(c.row.package.name for c in cells if c.held)))
            also = (
                f" ({', '.join(map(code, movers))} too, as {'its' if one else 'their'} requirement holds back "
                f"{held_names}: uv picks {'its' if one else 'their'} release)"
            )
        check = (
            f": uv moves each to the newest release your constraints allow{also}, so check that it's at least "
            f"{', '.join(map(code, pins))}, then run wheelgap again."
        )
        # The project's or script's own pin or upper bound that leaves the release out: uv lock --upgrade-package
        # can't move past it, so the edit comes first, quoted from the file that writes it, then a uv lock, which must
        # re-resolve what the edit changed. Where wheelgap can't tell what to edit, it says what to relax, not how.
        found: dict[Edit, None] = {}
        relax: dict[str, None] = {}
        held: list[Cell] = []  # the cells whose requirement can't be edited for them
        upgrade: list[str] = []  # the names uv lock needs --upgrade-package for: the edits make uv re-resolve the rest
        for c in cells:
            wanted = edits(c)
            if wanted:
                found.update(dict.fromkeys(wanted))
                continue
            upgrade.append(c.row.package.name)
            if wanted is None:
                held.append(c)
                relax.update(dict.fromkeys(lock_requirements(c)))
        upgrade += movers
        if found or relax:
            steps = []
            per_file: dict[tuple[str, bool], list[Edit]] = {}
            for e in found:
                per_file.setdefault((e.file, e.script), []).append(e)
            for (file, script), es in per_file.items():
                place = f"the {code('# /// script')} block of {code(file)}" if script else code(file)
                steps.append(f"In {place}, change " + ", ".join(f"{code(e.old)} to {code(e.new)}" for e in es))
            if relax:
                whose = "the script" if source.uv_script is not None else "the project"
                steps.append(
                    f"Relax {', '.join(map(code, relax))} where {whose} requires it, so it allows "
                    f"{', '.join(map(code, _pins(held)))}"
                )
            steps = steps[:1] + [step[0].lower() + step[1:] for step in steps[1:]]  # one sentence
            args = [arg for n in dict.fromkeys(upgrade) for arg in ("--upgrade-package", n)]
            # A project whose dependencies uv builds (dynamic, from a requirements file) keeps its cached metadata:
            # after the relax, uv lock reads it again only for --refresh-package.
            args += [
                arg for n in dict.fromkeys(n for c in held for n in _holders(c)) for arg in ("--refresh-package", n)
            ]
            options = "".join(f" {arg}" for arg in args)
            if source.uv_script is not None:
                lines = [f"{'; '.join(steps)}; then run {code(f'uv lock --script {source.uv_script}{options}')}{check}"]
                if held:
                    return _Advice(lines, reason="A requirement must be relaxed, but its exact edit is unknown.")
                return exact(
                    lines,
                    ["uv", "lock", "--script", str(Path(source.uv_script).absolute()), *args],
                    str(Path.cwd()),
                    tuple(found),
                )
            folder = str(source.uv_pyproject.parent) if source.uv_pyproject is not None else "."
            where = "the project folder" if folder == "." else code(folder)
            lines = [
                f"{'; '.join(steps)}; then, in {where}, run {code(f'uv lock{options}')}, then {code('uv sync')}{check}"
            ]
            if held:
                return _Advice(lines, reason="A requirement must be relaxed, but its exact edit is unknown.")
            return exact(lines, ["uv", "lock", *args], cwd, tuple(found), then=[["uv", "sync"]])
        if source.uv_script is not None:
            lines = [
                f"For {code(Path(source.uv_script).name)}'s lock, run "
                f"{code(f'uv lock --script {source.uv_script} {bare}')}{check}"
            ]
            return exact(
                lines, ["uv", "lock", "--script", str(Path(source.uv_script).absolute()), *bare_args], str(Path.cwd())
            )
        folder = str(source.uv_pyproject.parent) if source.uv_pyproject is not None else "."
        where = "the project folder" if folder == "." else code(folder)
        lines = [f"In {where}, run {code(f'uv lock {bare}')}, then {code('uv sync')}{check}"]
        return exact(lines, ["uv", "lock", *bare_args], cwd, then=[["uv", "sync"]])
    if kind in ("poetry", "pdm"):
        tool = "poetry" if kind == "poetry" else "pdm"
        command_args = [tool, "update", *names]
        update = " ".join(command_args)
        return exact(
            [
                f"Run {code(update)} for {label}: it stays within {code('pyproject.toml')}'s constraints and picks the "
                f"newest release they allow, so check that it's at least {', '.join(map(code, pins))} "
                "(widen the constraint if not), then run wheelgap again."
            ],
            command_args,
            cwd,
        )
    if kind == "requirements" and _hashed(cells):
        exported = _export_header(source)
        if exported is not None:
            tool, command = exported
            joined_names = " ".join(names)
            check = (
                f"{tool} moves each to the newest release your constraints allow, so check that it's at least "
                f"{', '.join(map(code, pins))} (widen the constraint if not)"
            )
            if tool == "uv":
                bare = " ".join(f"--upgrade-package {n}" for n in dict.fromkeys(c.row.package.name for c in cells))
                lock_options = _uv_lock_options(command)
                run_lock = (
                    code(f"uv lock{lock_options} {bare}")
                    if lock_options is not None
                    else f"{code(f'uv lock {bare}')} with the export's {code('--script')}, {code('--project')} or "
                    f"{code('--directory')} option"
                )
                return _Advice(
                    [
                        f"{label} pins hashes and was made by {code(command)}, so upgrade its lock instead: run "
                        f"{run_lock}; {check}; then run the {code('uv export')} command at the top of {label} again."
                    ],
                    reason="The export's original working directory and options must be confirmed.",
                )
            if tool == "pdm":
                return _Advice(
                    [
                        f"{label} pins hashes and was made by {code('pdm export')}, so upgrade its lock instead: run "
                        f"{code(f'pdm update {joined_names}')}; {check}; then run {code('pdm export')} again with "
                        "the options you made it with."
                    ],
                    reason="The original PDM export options and working directory are not known.",
                )
        options = " ".join(f"--upgrade-package {p}" for p in pins)
        return _Advice(
            [
                f"{label} pins hashes, so instead of editing the pins to {', '.join(map(code, pins))}, regenerate it: "
                f"{code(f'pip-compile {options}')}, or {code(f'uv pip compile {options}')} with the options you "
                "made it with."
            ],
            reason="The original compiler, input and options are not known.",
        )
    if kind == "requirements":
        return _Advice(
            [_requirements_line(key, [file], code) for key, file in _requirements_parts(source, cells)],
            reason="The requirements need manual edits, not an installer command.",
        )
    if kind == "conda-env":
        return _Advice(
            [f"In {label}'s {code('pip:')} list, change the pins to {', '.join(map(code, pins))}."],
            reason="The environment file needs manual edits.",
        )
    if kind == "script":
        # Without a lock, uv resolves the block again whenever it changes: nothing to run besides the script itself.
        return _Advice(
            [
                f"In {label}'s {code('# /// script')} block, change the requirements to {', '.join(map(code, pins))}; "
                f"with no lock beside it, {code(f'uv run {source.shown}')} resolves the block again when it changes."
            ],
            reason="The script needs manual edits; running it would execute project code.",
        )
    if kind is None:  # package names on the command line
        return _Advice([f"Use {', '.join(map(code, pins))} instead."], reason="No installer or project was named.")
    if kind == "pyproject":
        return _Advice(
            [f"In {label}, change the requirements so they allow {', '.join(map(code, pins))}."],
            reason="The project requirements need manual edits.",
        )
    # pylock.toml, Pipfile.lock, pixi.lock, a pip report: made by a tool wheelgap doesn't drive.
    return _Advice(
        [f"Upgrade to {', '.join(map(code, pins))} with the tool that made {label}, then lock again."],
        reason="The command depends on the tool that made this input.",
    )


def _requirements_parts(source: Source, cells: list[Cell]) -> list[tuple[tuple[str, ...], str]]:
    """A requirements file's how lines, as (what the line says, the file it's for): its pins-hashes line, else a
    change line per file, a -r include's rather than the top file's. Not for a file a lock export made."""
    if _hashed(cells):
        return [(("hashes", *_pins(cells)), source.shown)]
    by_file: dict[str, list[Cell]] = {}
    for c in cells:
        by_file.setdefault(_origin_file(c.row.package.origin, source), []).append(c)
    return [(("change", _what(cs), *_pins(cs)), f) for f, cs in by_file.items()]


def _files(files: list[str], code: Callable[[str], str]) -> str:
    named = list(map(code, files))
    return named[0] if len(named) == 1 else f"{', '.join(named[:-1])} and {named[-1]}"


def _requirements_line(key: tuple[str, ...], files: list[str], code: Callable[[str], str]) -> str:
    """The line for _requirements_parts' `key`, naming every file it's for."""
    kind, *rest = key
    if kind == "change":
        what, *pins = rest
        return f"In {_files(files, code)}, change the {what} to {', '.join(map(code, pins))}."
    options = " ".join(f"--upgrade-package {p}" for p in rest)
    one = len(files) == 1
    return (
        f"{_files(files, code)} pin{'s' * one} hashes, so instead of editing the pins to "
        f"{', '.join(map(code, rest))}, regenerate {'it' if one else 'each'}: {code(f'pip-compile {options}')}, or "
        f"{code(f'uv pip compile {options}')} with the options you made it with."
    )


def _shared_parts(source: Source, cells: list[Cell]) -> list[tuple[tuple[str, ...], str]] | None:
    """_requirements_parts for a requirements file whose how() lines are just those, so the same line for two inputs
    can name both (#868); None for any other input, whose lines stay its own."""
    if (
        source.kind != "requirements"
        or (_hashed(cells) and _export_header(source) is not None)
        or _cutoff_lines(cells, _plain)
        or any(_no_edit(c) or _blocking(c, "constraint") for c in cells)
    ):
        return None
    return _requirements_parts(source, cells)


def _what(cells: list[Cell]) -> str:
    """ "pins", or "requirements" when a line is a range or a bare name (the index picked the version)."""
    # A -c constraint pins it, so the line itself may be a bare name.
    ranged = any(
        c.row.package.spec
        or c.row.package.written_spec
        or c.row.package.version_from_index
        or c.row.package.key in c.source.constraint_specs
        or c.source.deps_paths is not None
        and not _deps_pinned(c.source, c.row.package.key)
        for c in cells
    )
    return "requirements" if ranged else "pins"


def _deps_pinned(source: Source, key: str) -> bool:
    """--deps: whether the input's line for the package pins one release (`==` or `===`, no wildcard); a bare name
    or a range isn't a pin, though --deps resolved it to one."""
    lines = []
    for text in source.specs:
        try:
            req = Requirement(text)
        except InvalidRequirement:
            return False
        if canonicalize_name(req.name) == key:
            lines.append(req)
    return bool(lines) and all(
        len(req.specifier) == 1
        and next(iter(req.specifier)).operator in ("==", "===")
        and "*" not in str(req.specifier)
        for req in lines
    )


def constraint_text(c: Constraint, code: Callable[[str], str] = _plain) -> str:
    if not c.requirements:  # only bare names: nothing to relax
        return f"your {code(c.file)} puts no version bound on it"
    reqs = ", ".join(map(code, c.requirements))
    if c.via == "constraint":  # the requirements file's -c constraints
        where = f"the -c constraints of {code(c.file)}"
        return f"within {where}: {reqs}" if c.allows else f"needs {reqs} in {where} relaxed"
    if c.allows:
        return f"within your {code(c.file)} constraint {reqs}"
    return f"needs {code(c.file)}'s {reqs} relaxed"


def _why_not_looked_up(cells: list[Cell], not_looked_up: dict[int, str]) -> list[tuple[str, list[str]]]:
    """(why, the names) for packages whose releases weren't looked up, in order; reasons come from
    cli.release_lookups."""
    by_why: dict[str, list[str]] = {}
    for c in cells:
        if c.kind == NONE and c.reason == NOT_LOOKED_UP or c.kind == GAP_WHEEL and id(c.row.package) in not_looked_up:
            why = not_looked_up.get(id(c.row.package), "the index gave no answer")
            names = by_why.setdefault(why, [])
            if c.row.package.name not in names:
                names.append(c.row.package.name)
    return list(by_why.items())


REASON_TEXT = {
    NO_NEWER: "no newer release has a wheel",
    LOSES: "every newer release with a wheel drops one it has elsewhere",
    UV_MAY_FORK: "every newer release with a wheel drops one it has on another Python",
    NO_BINARY: "--no-binary, so pip uses no wheel for it",
    HELD_BACK: "another package's requirement on it rules out the newer release with a wheel",
}


def _reason(reason: str, cs: list[Cell], multi_py: bool) -> str:
    text = f"{REASON_TEXT[reason]} for {_labels(cs, multi_py)}"
    drops = list(dict.fromkeys(c.drops for c in cs if c.drops))
    if reason == HELD_BACK:  # the newer release with the wheel, what rules it out, and what brings that in
        newer = ", ".join(dict.fromkeys(c.version for c in cs if c.version))
        held = list(dict.fromkeys(h for c in cs for h in c.held))
        text += f" (its {newer} has the wheel, but " + ", ".join(f"{p} requires {req}" for p, req in held)
        return text + f": upgrade or relax {', '.join(dict.fromkeys(p for p, _ in held))} first)"
    if reason in (LOSES, UV_MAY_FORK) and drops:  # name what the nearest one drops
        lost = "; ".join(
            f"{version} has none for {', '.join(dict.fromkeys(t.label(multi_py) for t in ts))}" for version, ts in drops
        )
        text += f" ({lost})"
    for c in dict.fromkeys(c.blocked for c in cs if c.blocked):  # what would have let uv fork it
        if c is not None and drops:
            text += f" ({c.file}'s {', '.join(c.requirements)} leaves out {drops[0][0]})"
    return text


def fork_try(name: str, source: Source) -> tuple[str, str | None]:
    """A UV_MAY_FORK cell's command to try, and the folder to run it in ("." for the current one; None for a script's
    lock, whose command names the script)."""
    if source.uv_script is not None:  # the script's own lock: uv lock without --script relocks a project
        return f"uv lock --script {source.uv_script} --upgrade-package {name}", None
    folder = str(source.uv_pyproject.parent) if source.uv_pyproject is not None else "."
    return f"uv lock --upgrade-package {name}", folder


def _none_line(name: str, pinned: str, cs: list[Cell], multi_py: bool, ask: str | None, code: Callable) -> str:
    reasons = "; ".join(
        _reason(reason, [c for c in cs if c.reason == reason], multi_py)
        for reason in dict.fromkeys(c.reason for c in cs if c.reason)
    )
    line = f"{code(f'{name} {pinned}')}: {reasons}"
    if abi3 := [c for c in cs if c.abi3_only]:
        tags = " or ".join(dict.fromkeys(f"cp{c.target.major}{c.target.minor}t" for c in abi3))
        line += (
            f"; only abi3 wheels for {_labels(abi3, multi_py)}, which free-threaded Python can't use: "
            f"ask {code(name)} for a {tags} wheel"
        )
        return line + (f" at {ask}" if ask else "")
    if forked := [c for c in cs if c.reason == UV_MAY_FORK]:
        command, folder = fork_try(name, forked[0].source)
        where = "" if folder is None else " in the project folder" if folder == "." else f" in {code(folder)}"
        line += f"; uv may fork {code(name)} per Python: try {code(command)}{where} and run wheelgap again"
    # Asking upstream helps only where no release has the wheel, not for a wheel dropped elsewhere or --no-binary.
    return line + (f"; ask for a wheel: {ask}" if ask and any(c.reason == NO_NEWER for c in cs) else "")


# What build_packages leaves out, in the text, Markdown and MCP output alike: [build-system] requires name the build
# tools, never the libraries a build links against.
BUILD_TOOLS_ONLY = (
    "these are build tools only: libraries the package links against (e.g. libxml2 and libxslt for lxml) aren't named"
)


def build_text(packages: SystemPackages, labels: str, code: Callable[[str], str] = _plain) -> str:
    """'to build it from source on musl-armv7l, it needs at least a C/C++ compiler: `apk add --no-cache build-base`
    on Alpine (and python3-dev with the distro's own Python); these are build tools only: ...'."""
    text = (
        f"to build it from source on {labels}, it needs at least {' and '.join(packages.needs)}: "
        f"{code(packages.command)} on {packages.distro}"
    )
    extra = []
    if packages.distro_python:
        extra.append(f"and {' '.join(map(code, packages.distro_python))} with the distro's own Python")
    if RUST in packages.needs:
        extra.append("or rustup from https://rustup.rs where the distro's Rust is older than the package needs")
    return text + (f" ({'; '.join(extra)})" if extra else "") + f"; {BUILD_TOOLS_ONLY}"


def _build_lines(cs: list[Cell], multi_py: bool, code: Callable[[str], str]) -> list[str]:
    """One line per set of distro packages among these cells (one package's), for the targets it's for."""
    by: dict[SystemPackages, list[Cell]] = {}
    for c in cs:
        if c.build is not None:
            by.setdefault(c.build, []).append(c)
    return [build_text(packages, _labels(each, multi_py), code) for packages, each in by.items()]


def _split(upgrades: list[Cell]) -> list[str]:
    """The packages with a row whose gap targets got different releases: no one release has wheels for all of them."""
    versions: dict[int, set[str | None]] = {}
    for c in upgrades:
        versions.setdefault(id(c.row), set()).add(c.version)
    return list(dict.fromkeys(c.row.package.name for c in upgrades if len(versions[id(c.row)]) > 1))


def _split_line(name: str, each: list[Cell], multi_py: bool, code: Callable[[str], str]) -> str:
    per = "; ".join(
        f"{code(p)} for {_labels([c for c in each if f'{name}=={c.version}' == p], multi_py)}" for p in _pins(each)
    )
    return (
        f"No one release of {code(name)} has wheels for all of these targets ({per}): pick the one for the targets "
        "you need."
    )


def commands_json(cells: list[Cell], multi_py: bool) -> list[dict[str, object]]:
    """Exact commands (never executed here), or manual advice, from the same plans as the text."""
    upgrades = [c for c in cells if c.kind == UPGRADE]
    split = _split(upgrades)
    result: list[dict[str, object]] = []

    def entry(cs: list[Cell], advice: _Advice) -> dict[str, object]:
        expected: dict[tuple[str, str], list[str]] = {}
        for c in cs:
            if c.version is not None:
                labels = expected.setdefault((c.row.package.name, c.version), [])
                if (label := c.target.label(multi_py)) not in labels:
                    labels.append(label)
        out: dict[str, object] = {
            "source": cs[0].source.label,
            "packages": list(dict.fromkeys(c.row.package.name for c in cs)),
            "targets": list(dict.fromkeys(c.target.label(multi_py) for c in cs)),
            "expect": [
                {"package": package, "at_least": version, "targets": labels}
                for (package, version), labels in expected.items()
            ],
            "edits": [
                {"file": str(Path(e.file).absolute()), "from": e.old, "to": e.new, "script": e.script}
                for e in advice.edits
            ],
            "advice": " ".join(advice.lines),
        }
        if advice.command is not None:
            out.update(command=advice.command, cwd=advice.cwd, then=advice.then)
        else:
            out["reason"] = advice.reason or "No exact command is known."
        return out

    for cs in _by_source([c for c in upgrades if c.row.package.name not in split]).values():
        result.append(entry(cs, _advice(cs[0].source, cs)))
    for name in split:
        # No command, a uv.lock's either: uv locks one release of it for every target, so `expect` couldn't hold.
        for cs in _by_source([c for c in upgrades if c.row.package.name == name]).values():
            line = _split_line(name, cs, multi_py, _plain)
            result.append(entry(cs, _Advice([line], reason=line)))
    return result


def _lines(
    cells: list[Cell],
    multi_py: bool,
    not_looked_up: dict[int, str],
    issues_urls: dict[int, str | None],
    code: Callable[[str], str],
    item: str,
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """(the upgrade lines, the how lines, the no-fix lines, uv's maybe-fork lines, the not-looked-up lines)."""
    upgrades = [c for c in cells if c.kind == UPGRADE]
    up = []
    for (name, pinned, version), cs in _by_package(upgrades).items():
        # Per target: a requirement's marker (#823), a cutoff or a --deps path can differ between them.
        by_notes: dict[tuple[str, ...], list[Cell]] = {}
        for c in cs:
            by_notes.setdefault(_notes(c, code), []).append(c)
        for notes, group in by_notes.items():
            line = f"{item}{code(f'{name} {pinned} -> {version}')}"
            if prerelease(version):  # only for a pre-release pin, when no one final release fits every target (#825)
                line += f" ({PRERELEASE_TEXT})"
            line += f": {_labels(group, multi_py)}"
            up.append(line + (f" ({'; '.join(notes)})" if notes else ""))
    split = _split(upgrades)
    ways: list[str] = []
    # The same line for two requirements files (the same pins) is one line naming both (#868): where it goes in
    # `ways`, and the files.
    slots: list[tuple[int, tuple[str, ...]]] = []
    shared: dict[tuple[str, ...], list[str]] = {}
    # A split package's pins aren't in the how line (one file can't pin two releases of it), except for a uv.lock's
    # bare --upgrade-package NAME.
    for cs in _by_source([c for c in upgrades if c.row.package.name not in split or c.source.kind == "uv"]).values():
        parts = _shared_parts(cs[0].source, cs)
        if parts is None:
            ways += how(cs[0].source, cs, code)
            continue
        for key, file in parts:
            if key not in shared:
                ways.append("")
                shared[key] = []
                slots.append((len(ways) - 1, key))
            if file not in shared[key]:
                shared[key].append(file)
    for i, key in slots:
        ways[i] = _requirements_line(key, shared[key], code)
    for name in split:
        ways.append(_split_line(name, [c for c in upgrades if c.row.package.name == name], multi_py, code))
    if upgrades:
        ways.append(RESOLVE_NOTE)
    # Not looked up: the why lines below say so, as they're not known to have no fix; nor are uv's maybe-forks.
    none, forks = (
        [
            line
            for (name, pinned, _), cs in _by_package([c for c in cells if c.kind == NONE and c.reason in which]).items()
            for line in [
                item + _none_line(name, pinned, cs, multi_py, issues_urls.get(id(cs[0].row.package)), code),
                *(f"{' ' * len(item)}  {b}" for b in _build_lines(cs, multi_py, code)),
            ]
        ]
        for which in (NO_FIX, (UV_MAY_FORK,))
    )
    unlooked = [
        f"Newer releases of {', '.join(map(code, names))} weren't looked up: {why}."
        for why, names in _why_not_looked_up(cells, not_looked_up)
    ]
    return up, ways, none, forks, unlooked


def _notes(c: Cell, code: Callable[[str], str]) -> tuple[str, ...]:
    """What an upgrade line says about one cell: the user's own requirement, the cutoff, and for a --deps dependency
    what brings it in (it has no line of its own to change)."""
    own = constraint(c)
    if own is not None and not own.allows and c.source.kind == "uv" and c.source.uv_pyproject is not None:
        # A workspace member's requirement: name its own pyproject.toml, which the edit changes, not the root's.
        folder = str(c.source.uv_pyproject.parent)
        root = own.file if folder == "." else str(Path(folder) / own.file)
        files = {e.file for e in edits(c) or ()}
        if len(files) == 1 and files != {root}:
            own = replace(own, file=files.pop())
    notes = [constraint_text(own, code)] if own is not None else []
    if c.cutoff is not None:
        notes.append(cutoff_text(c, code))
    if transitive(c.row, c.target, c.source) and (through := c.row.direct_via.get(c.target)):
        notes.append(f"a dependency of {', '.join(map(code, through))}")
    if c.kind == UPGRADE and c.held:  # #687: what holds it back, which the command upgrades too
        parents = list(dict.fromkeys(p for p, _ in c.held))
        notes.append(
            "; ".join(f"{code(p)} requires {code(req)}" for p, req in c.held)
            + f", so upgrade {', '.join(map(code, parents))} with it"
        )
    return tuple(notes)


def _by_source(cells: list[Cell]) -> dict[int, list[Cell]]:
    out: dict[int, list[Cell]] = {}
    for c in cells:
        out.setdefault(id(c.source), []).append(c)
    return out


def any_upgrade(cells: list[Cell]) -> bool:
    return any(c.kind == UPGRADE for c in cells)


def alternatives(cells: list[Cell]) -> set[tuple[int, Target]]:
    """(id(row), target) of the gap wheels that are only the fallback: an upgrade fixes that cell too."""
    return {(id(c.row), c.target) for c in cells if c.kind == UPGRADE and c.fill is not None}


UPGRADES_HEAD = "Upgrade: a newer official release has the wheel:"
MAYBE_HEAD = "Maybe, with uv:"


def text_lines(
    cells: list[Cell], multi_py: bool, not_looked_up: dict[int, str], issues_urls: dict[int, str | None]
) -> list[str]:
    """--fix's summary, upgrades and gaps with no fix, before the gap wheel section (empty when there's no gap)."""
    if not cells:
        return []
    up, ways, none, forks, unlooked = _lines(cells, multi_py, not_looked_up, issues_urls, _plain, "  ")
    out = ["", summary_line(cells)]
    if up:
        out += ["", UPGRADES_HEAD, *up, *ways]
    if forks:
        out += ["", MAYBE_HEAD, *forks]
    if none:
        out += ["", "No fix yet:", *none]
    if unlooked:
        out += ["", *unlooked]
    return out


def markdown_lines(
    cells: list[Cell], multi_py: bool, not_looked_up: dict[int, str], issues_urls: dict[int, str | None]
) -> list[str]:
    """--fix's summary, upgrades and gaps with no fix in the Markdown report (empty when there's no gap)."""
    if not cells:
        return []
    up, ways, none, forks, unlooked = _lines(cells, multi_py, not_looked_up, issues_urls, _code, "- ")
    out = ["#### Fixes", "", summary_line(cells), ""]
    if up:
        out += [UPGRADES_HEAD, "", *up, ""]
        for way in ways:  # each its own paragraph: Markdown would join consecutive lines into one
            out += [way, ""]
    if forks:
        out += [MAYBE_HEAD, "", *forks, ""]
    if none:
        out += ["No fix yet:", "", *none, ""]
    if unlooked:
        out += [*unlooked, ""]
    return out


def _gap_wheel_json(fill: gapwheels.Fill) -> dict[str, object]:
    return {"wheel": fill.wheel.wheel, "url": fill.wheel.url, "sha256": fill.wheel.sha256, "unofficial": True}


def _constraint_json(c: Constraint) -> dict[str, object]:
    return {"file": c.file, "requirements": list(c.requirements), "allows": c.allows, "via": c.via}


def _edits_json(cell: Cell) -> list[dict[str, str]] | None:
    """--json's `edits`: what to change before `how`'s command can move a uv.lock; None when a requirement of the
    project holds the release back but wheelgap can't tell exactly what or where."""
    found = edits(cell)
    return None if found is None else [{"file": e.file, "from": e.old, "to": e.new} for e in found]


# Around each code span while how_parts reads how's text; neither can be in a path, name or specifier.
_OPEN, _CLOSE = "\x00", "\x01"


def _marked(text: str) -> str:
    return _OPEN + text.replace(_OPEN, "").replace(_CLOSE, "") + _CLOSE


def how_parts(source: Source, cells: list[Cell]) -> list[dict[str, object]]:
    """how()'s text for --json, in pieces: `code` true for each name, file or command, which the text shows bare and
    Markdown in its own code span, so a report can make each one copyable on its own."""
    parts: list[dict[str, object]] = []
    for i, piece in enumerate(re.split("[\x00\x01]", " ".join(how(source, cells, _marked)))):
        if piece:
            parts.append({"text": piece, "code": i % 2 == 1})
    return parts


def to_json(cell: Cell) -> dict[str, object]:
    """--json --fix: one gap cell's `fix`."""
    if cell.kind == UPGRADE:
        c = constraint(cell, shown=False)  # `file` names the input as `sources` does; `how` is text, as printed
        return {
            "kind": UPGRADE,
            "version": cell.version,
            "prerelease": prerelease(cell.version),
            "exclude_newer": None
            if cell.cutoff is None
            else {
                "setting": cutoff_setting(cell.source, cell.row.package.key),
                # A duration's cutoff moves every run: its span instead, as written.
                "cutoff": None if (span := cutoff_span(cell.source, cell.row.package)) else describe(cell.cutoff[0]),
                "span": span,
                "move_past": describe(cell.cutoff[1]),
            },
            "how": " ".join(how(cell.source, [cell])),
            "how_parts": how_parts(cell.source, [cell]),
            "constraint": None if c is None else _constraint_json(c),
            "edits": _edits_json(cell),
            "gap_wheel": None if cell.fill is None else _gap_wheel_json(cell.fill),
        }
    if cell.kind == GAP_WHEEL and cell.fill is not None:
        return {"kind": GAP_WHEEL, **_gap_wheel_json(cell.fill)}
    out: dict[str, object] = {
        "kind": NONE,
        "reason": cell.reason,
        "abi3_only": cell.abi3_only,
        "build_packages": None if cell.build is None else build_json(cell.build),
    }
    if cell.reason in (LOSES, UV_MAY_FORK):  # what the text's no-fix line says too (#827)
        # Labelled as the row's results are: with the Python when the run checks more than one.
        multi_py = len({t.python for t in cell.row.results}) > 1
        out["drops"] = (
            None
            if cell.drops is None
            else {
                "version": cell.drops[0],
                "targets": list(dict.fromkeys(t.label(multi_py) for t in cell.drops[1])),
            }
        )
        out["blocked"] = None if cell.blocked is None else _constraint_json(cell.blocked)
        if cell.reason == UV_MAY_FORK:
            out["try"], out["try_in"] = fork_try(cell.row.package.name, cell.source)
    return out


def build_json(packages: SystemPackages) -> dict[str, object]:
    """--json --fix --build-info's (and the MCP's) `build_packages`."""
    return {
        "distro": packages.distro,
        "command": packages.command,
        "packages": list(packages.packages),
        "needs": list(packages.needs),
        "distro_python": list(packages.distro_python),
    }
