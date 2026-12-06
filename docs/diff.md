# Comparing two lockfiles

`wheelgap diff` checks two lockfiles and lists the packages that got worse on a target (a wheel that became a source
build, say) and the new packages with gaps, so a dependency bump that drops a platform fails CI.

```bash
wheelgap diff old/uv.lock uv.lock -p 3.13 -t linux-aarch64,musl-aarch64
wheelgap diff origin/main:uv.lock uv.lock -p 3.13 -t linux-aarch64   # the base branch's lockfile, no checkout needed
```

It exits `1` if there are any, `0` if not, and `2` on bad input. `python -m wheelgap.diff OLD NEW` works the same way.

Packages are looked up on PyPI, or on the JSON API mirror in `WHEELGAP_INDEX_URL`. As in the main command, a
`WHEELGAP_INDEX_URL` ending in `/simple` is refused before any lookup (exit 2), since it isn't a JSON API (0.13.0 looked
every package up there, so all were `unknown`). `wheelgap diff` has no `--index-url` for a simple index yet; check
each lockfile with `wheelgap --index-url` instead. For the same reason, `index-url` in `[tool.wheelgap]` is refused
(exit 2) when it's set in the `pyproject.toml` beside either input (for a `REF:PATH`, the one at that ref), or in the
current directory's with `--deps`: the main command would check those packages on that index, and 0.13.0's diff
checked PyPI instead without a word. Check each lockfile with `wheelgap` there.

## When the change moves to another Python {#python-moves}

A pull request can break the install without touching the lockfile: a base image bump from `python:3.14-alpine` to
`python:3.15-alpine`, or a `.python-version` that moves from 3.14 to 3.15. Every package with no wheel for the new
Python then builds from source. So without `-p`, each side is checked on the Python it runs on:

- its image's, with `--dockerfile` (the old side's copy is `PATH` at the `OLD` input's git ref, so with
  `origin/main:uv.lock` it's `origin/main:Dockerfile`);
- else its own `python` in `[tool.wheelgap]`, else its own `.python-version`. Each `REF:PATH` side reads
  `pyproject.toml` and `.python-version` beside `PATH` at its ref, so a change to them counts. A file or directory
  input reads them from the working tree;
- else the other side's (a side with none of these runs where the other does), else, for a `REF:PATH` new side, the
  working tree's, else the running Python. That last one is said in a note, and `--json` adds `running_python` with
  its version, since it may not be where the project runs: the Action's `compare-to` gate then stops with an error
  rather than pass on the runner's Python.

When the two sides differ, each new target is compared with an old one. The platform: the same one, else the same
architecture across a change of libc (an image moved from Debian to Alpine compares `musl-x86_64` with `linux-x86_64`).
The Python: the same one, else the old side's newest of the same kind (3.15 with 3.14, 3.15t with 3.14t; a GIL Python
isn't compared with a free-threaded one, which often lacks wheels the GIL build has), else the newest of the other kind
(3.14t with 3.14). The order of `.python-version`'s lines doesn't matter. A package that had a wheel on the old
Python and has none on the new one counts as worse:

```
$ wheelgap diff origin/main:uv.lock uv.lock --dockerfile Dockerfile
python:3.14.8-alpine → python:3.15.0-alpine (from the Dockerfile):
pydantic-core (via fastapi) 2.46.5
  musl-x86_64: ✓ → ● source
selectolax 0.4.13
  musl-x86_64: ✓ → ● source
2 packages got worse.
```

That's axsddlr/vlrggapi#232, a Dependabot bump that failed its Docker build on exactly those two packages. `--json`
adds an `interpreter` key with each side's `pythons`, where they came `from` and its `image`; `targets` are the new
side's. If the new Python is one the new lockfile's `requires-python` leaves out, that target isn't compared and the
note says `uv sync` there fails (for a pdm.lock, `pdm install`); like a dropped Python, that's a warning, not a failure.
An old Dockerfile wheelgap can't read (`FROM ubuntu`), or one the change adds, is a note, and that side runs on the new
image; so is an old `[tool.wheelgap]` table with a bad `python` value (that side then reads its `.python-version`). A `.python-version` is read beside the lockfile only,
as the main command reads it. With `-p`, both sides run on the Pythons given, as before.

## Comparing two package versions

To compare a package's whole dependency tree between two releases without a lockfile, give two pinned specs and
`--deps`:

```bash
wheelgap diff mcp==2.2.0 mcp==2.3.0 --deps -p 3.14 -t win-arm64
```

Each side is resolved from PyPI per target, as [`--deps`](cli.md#deps) does, and the two trees are compared as two
lockfiles are. Each spec is an exact `name==version`, with extras if you like (`mcp[cli]==2.3.0`); a path, URL,
range or marker is refused (exit 2), and so is a pip or uv index variable such as `PIP_INDEX_URL`, since this mode
reads PyPI only. If the resolver can't settle on releases, it exits 2 with its message; a package whose dependencies
it couldn't read is `unknown`, as in a lockfile.

## Options

| option | meaning |
| --- | --- |
| `OLD` | the lockfile before the change: a file, a directory, or git's `REF:PATH`; with `--deps`, a pinned `name==1.2` |
| `NEW` | the lockfile after the change, in the same forms |
| `-p`, `--python VER` | target Python for both sides, repeatable (default: each side's own `python` in `[tool.wheelgap]`, else its `.python-version`, else the running Python; see [below](#python-moves)); `next` and `next-t` work too |
| `-t`, `--target PLATFORM` | target platform, repeatable |
| `--glibc X.Y` | glibc version for `linux-*` targets (default: 2.36), e.g. `--glibc 2.28` for RHEL 8 |
| `--musl X.Y` | musl version for `musl-*` targets (default: 1.2) |
| `--distro NAME` | default glibc/musl version from a distro, e.g. `--distro ubuntu-22.04`; doesn't select `-t`, and an explicit `--glibc` or `--musl` wins over it |
| `--macos X.Y` | minimum macOS for `macos-*` targets (default: 14.0) |
| `--ios X.Y` | minimum iOS for `ios-*` targets (default: 13.0) |
| `--android-api N` | minimum Android API level for `android-*` targets (default: 24) |
| `--dockerfile PATH` | take each side's Python, platform and glibc or musl from this Dockerfile's final image, read as the main command's [`--dockerfile`](cli.md#dockerfile) reads it (with each global `ARG`'s default; there's no `--build-arg` here, and an image the new side can't read is an error even with `-p` and `-t`): the new side's from `PATH`, the old side's from `PATH` at the `OLD` input's git ref ([below](#python-moves)); `-p` and `-t` still win |
| `--old-dockerfile PATH` | with `--dockerfile`, the old side's Dockerfile when `OLD` isn't a `REF:PATH` |
| `--json` | print one JSON object instead of the text report |
| `--deps` | `OLD` and `NEW` are pinned releases: resolve and compare their whole trees ([above](#comparing-two-package-versions)) |
| `--fix` | also say how to fix each listed gap, as the main command's [`--fix`](cli.md#fix) does ([below](#fix)); not with `--deps` |

The same `-p` and `-t` apply to both lockfiles. `wheelgap diff` reads `[tool.wheelgap]` (`targets`, `glibc`,
`musl`, `distro`, `macos`, `ios`, `android-api`) and `[tool.uv] required-environments` from the `NEW` input's
project directory in the working tree. For `REF:PATH`, it uses the working-tree folder of `PATH`. With `--deps`,
it uses the current directory. Command-line flags take precedence. Without `-p`, each side's Python comes from
its own project ([see Python moves](#python-moves)). Keys `diff` doesn't use yet (`ignore`, `advisory`, `groups`, ...)
are accepted and ignored. `--advisory` doesn't work with `wheelgap diff` yet.

## What counts as worse

Both lockfiles are checked and packages are matched by name. Per target:

- `wheel`, `bundled` and `n/a` are all fine and rank the same; `source` is worse than them, and `missing` is worse
  than `source`. So `✓ → ● source` and `● source → ✗ missing` are worse.
- `unknown` (the package couldn't be checked) isn't on that scale, because it says nothing about what pip would do.
  Anything → `unknown` is worse, and `unknown` → `source` or `missing` is worse too; only `unknown` → `wheel`,
  `bundled` or `n/a` is not. `unknown` on both sides counts as worse if the version changed, since the new version
  was never checked; at the same version it's unchanged, and a note on stderr names those packages.
- A package installed from somewhere wheelgap doesn't check (git, a path, a URL, an editable install or a private
  index) is "skipped" on that target and treated like `unknown`. Skipped on both sides is unchanged. A new skipped
  package counts as a new gap, except a uv `virtual` project, which installs nothing.
- A package listed more than once (a `uv.lock` fork) takes its worst status on each target.
- A target whose Python either lockfile's `requires-python` leaves out (`-p 3.13` for a lock
  made for `>=3.14`) isn't compared, and a note on stderr says so. A lock isn't made for a Python outside its range:
  uv keeps only the wheels that range can use, and the main command
  [looks its PyPI packages up again](how-it-works.md#index-lookups) for that Python but can't do that for packages
  from another index, so a lock that moved its packages to a mirror would look as if they all lost their wheels
  there. Nothing on such a target counts as worse, and the last line says "Nothing got worse on the compared
  targets." (or "Nothing was compared." when every target is left out) rather than "Nothing got worse."
- When only the NEW lockfile leaves a Python out, the change dropped it: `uv sync` there now fails. The note says so
  ("this change drops Python 3.13 support: the new lockfile no longer supports Python 3.13 (old: >=3.12, new:
  >=3.14)"), and the Action's [pull request gate](ci.md#pr-gate) adds a warning to the log. It still doesn't make the
  exit code 1, which only `worse` and `new` do.
- When only the OLD lockfile leaves a Python out (the range widened), the new lockfile's gaps on that Python aren't
  shown. Check it with `wheelgap NEW -p 3.13` to see them.
- A `pdm.lock` whose [`[[metadata.targets]]`](inputs.md#pdmlock) take no patch release of a target's Python is
  treated the same way (`pdm install` refuses it there), with the targets' `requires_python` in the reason, though the
  main command refuses such a target. Their platforms narrow the default targets as a `uv.lock`'s
  `[tool.uv] environments` do: a platform both locks leave out goes, one only one side leaves out is refused.

With a dependency graph (`uv.lock`, Poetry 1.x, or `--deps`), a new or worse transitive package that builds from source, is
missing or couldn't be looked up names the direct dependency that brings it in, as the main command's table does: `cryptography (via mcp)`,
or `(via mcp +1)` when more than one does. The Action's PR comment shows the same.

A requirements-file path with no name (`./pkg`, or `-e ./pkg` without `#egg=`) is matched by its path, so it shows up
as a new package rather than as the one it replaced.

### Behind a package that was already missing {#behind-missing}

On a `uv.lock`, a gap doesn't count when every install that needs it already failed on that target
before the change. A package is a *blocker* on a target when it's `missing` there (no wheel and no sdist, so nothing
installs it) in both lockfiles, wherever it's installed. A new package with a gap, or a package that newly has a gap,
doesn't count on that target when both hold:

- every dependency path to it from the project, in the new lockfile, runs through a blocker;
- every install that can reach it already needed one of those blockers in the old lockfile. An install is told by
  where it starts: the project's dependencies (`uv sync --no-default-groups`), an extra (`--extra gpu`) or a
  dependency group (`--only-group lint`). For each one with a path to the package, the old lockfile's install of it
  must have needed the blocker.

A torch bump that swaps the `nvidia-*-cu12` packages for CUDA 13 ones, where neither torch has a musl wheel, doesn't
fail on `musl-x86_64`:

```text
Not counted, behind a package that already had no wheel or sdist on the target:
nvidia-cublas (via torch) 13.1.1.3 (new)
  musl-x86_64: ✗ missing, behind torch, which already had no wheel or sdist on musl-x86_64
Every install on musl-x86_64 that needs these packages already needed torch, which has no wheel or sdist there in either lockfile, so it couldn't be installed there before this change either.
Nothing got worse.
```

The rule only ever stops a gap from counting when it can show that:

- The blocker must be missing on both sides. If the change gives torch a wheel there, what it now needs counts as
  usual, and if the change makes torch missing, torch itself is worse.
- A blocker an install didn't need before doesn't excuse anything in it. If torch was only in an extra, a dependency
  group (even the default `dev` one) or another workspace member, and the change makes the project need it, what it
  brings in counts: `uv sync` (or `uv sync --no-dev`) worked there before.
- One path around the blockers is enough to count it: a package the project, an extra or a dependency group also
  needs directly counts, and so does one that any other route reaches. Every edge of the lock is followed for this,
  whatever its marker, except into packages the target doesn't install.
- Only a gap the package didn't have before is excused: `source` → `missing` behind a blocker is still worse.
- Where it can't be worked out, every gap counts as before: requirements files, `--deps` and Poetry 1.x locks (whose
  project dependencies come from the `pyproject.toml` beside them, which could leave one out), a gap a workspace
  member other than the project reaches (`uv sync --package` installs it alone), a virtual workspace, and a lock
  with `conflicts`.

These gaps are still shown, after the ones that count, with the target's verdict; `--json` lists them in
`not_counted` and the targets in `blocked_targets`. They never make the exit code 1.

**A limitation:** a gap excused this way is never counted later either. When a later change gives torch a musl wheel,
the packages behind it that were already in the lock aren't new, so their gaps don't count then. To see every gap the
lock has on a target, check it with `wheelgap uv.lock`.

## Fixes {#fix}

`--fix` adds each listed gap's way out: what [`wheelgap NEW --fix`](cli.md#fix) says for that
package and target, an upgrade to the nearest newer official release with the wheel first, else an unofficial gap
wheel, else none and why. Only the packages the report lists are looked up, on PyPI, so an unchanged gap costs
nothing, and names are judged as `wheelgap NEW --fix` judges them, by the NEW input
([which names leave the run](how-it-works.md#pypi-origin)); a NEW given as `REF:PATH` sends a name only when its lock
records the PyPI index (a `uv.lock`, say), so a requirements file read that way is never looked up. The text
report ends with `--fix`'s section for those gaps, and `--json` adds a `fix` to each `source` or `missing` cell in
`worse` and `new`, and a `fix_summary`, both as the main command's `--json --fix` has them. Like the main command's,
it never changes the exit code. The GitHub Action's [pull request gate](ci.md#pr-gate) puts these fixes in its comment.

```bash
wheelgap diff origin/main:uv.lock uv.lock -p 3.15 -t linux-x86_64,win-arm64 --fix
```

## Git refs

Either input can be a git `REF:PATH` (`origin/main:uv.lock`, `HEAD~1:poetry.lock`) when no file or folder of that name
exists: wheelgap reads it with git into a temporary folder under the same file name (with the `pyproject.toml` beside
it at that ref, if any), so its format is detected and read as usual. `PATH` is relative to the repository root: use
`REF:./uv.lock` from a subfolder. In a shallow CI checkout, fetch the base ref first. A ref or path git can't find exits
2 with git's message, and so does a missing `git`.

## JSON

`--json` prints one object with:

- `version`: the wheelgap version;
- `targets`: each target's `label`, `python` and `platform`, as in the main command's `--json`; the per-target keys
  below are these labels;
- `worse`: each package's `name`, its `old_versions` and `new_versions` lists, and `targets`, with `old_status` and
  `new_status` for each target where it got worse, leaving out the targets where that isn't counted
  ([`not_counted`](#behind-missing));
- `new`: each new package's `name`, its `versions` list, and `targets`, with the `status` for each target where it
  has a gap, leaving out the targets where that isn't counted. A package is in `new` (or `worse`) for the targets
  where its gap counts and in `not_counted` for the others, and only in `not_counted` when it counts on none;
- `direct` (on `worse` and `new` entries, only when known): per target label, the direct dependencies that bring the
  package in; absent for a direct dependency or an input without a dependency graph;
- `file` and `line` (on `worse` and `new` entries): where the package is written in NEW, as
  [`--github-annotations`](cli.md#github-annotations) finds it, when every entry of the name is on that one line:
  `file` relative to NEW's folder with forward slashes (NEW's own name, or a requirements file it includes with
  `-r`), and the 1-based `line` in it. Both are absent otherwise, and when NEW is git's `REF:PATH`. The Action's
  `compare-to` puts its annotation there;
- `unchecked`: the names of packages that were `unknown` on both sides of a target at the same version, so neither
  side could be checked there;
- `not_compared`: the targets left out because either lockfile's `requires-python` (or a
  `pdm.lock`'s targets) leaves out their Python ([above](#what-counts-as-worse)), each with its `target` label, its `python`, the `sides` that leave
  it out (`old`, `new` or both; `["new"]` alone means the change dropped that Python) and a `reason`;
- `not_counted`: the gaps that don't count because every install that needs them already needed a
  package that was missing on that target ([above](#behind-missing)). Each entry is shaped like one in `new` or
  `worse`, with `change` saying which (`"new"` or `"worse"`), and a `behind` list on each target naming the nearest
  blockers on the way to it;
- `blocked_targets`: each target with something in `not_counted`, with its `target` label, its
  `blockers` and a `reason`;
- `summary`: the `worse` and `new` counts, the entries of those two lists; `not_counted` isn't in them;
- `fix` (on each target of `worse` and `new`, with `--fix`): that gap's way out, as `fix` in the
  main command's [`--json`](output.md#json) has it (`kind` `upgrade`, `gap_wheel` or `none`); absent for an `unknown`
  or skipped cell, which `--fix` has no answer for;
- `fix_summary` (with `--fix`): the counts of the listed gaps, as the main command's.

A skipped cell has the status `skipped` and a reason: `skip_reason` in `new`, and `old_skip_reason` or
`new_skip_reason` in `worse` (`git`, `url`, `private index`, ...). Versions are lists: empty when the input gives no
version, and several for a `uv.lock` fork.

## The `diff` name

`diff` is a subcommand only as the first argument when there's no file or folder named `diff` in the current directory
(then it's read as an input, with a note; `python -m wheelgap.diff` always compares), and a pinned `diff==2023.12.6`
checks the PyPI package of that name.

The [MCP server](mcp.md)'s `diff_lockfiles` tool gives the same answer, for agents that bump dependencies.
