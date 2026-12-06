# Contributing

Thanks for helping! wheelgap is deliberately small: one job, one dependency (`packaging`). First contributions are very welcome, and nobody expects you to know the codebase.

wheelgap is maintained by [@patrickballard](https://github.com/patrickballard), who reviews and merges pull requests.

Using a coding agent (Codex, Claude Code, Copilot, Cursor…)? Point it at [AGENTS.md](AGENTS.md), which has the setup, a map of the code and the house rules in one place.

## Setup (3 commands)

You need [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/wheelgap/wheelgap && cd wheelgap
uv run --group dev pytest        # tests
uv run --group dev ruff check .  # lint
uv run wheelgap numpy -t all     # try it
```

No local setup? [Open the repo in GitHub Codespaces](https://codespaces.new/wheelgap/wheelgap): the dev container comes with uv and the dev tools installed.

## Picking something to work on

- Issues labelled [`good first issue`](https://github.com/wheelgap/wheelgap/labels/good%20first%20issue) are scoped to be doable in an evening, and each one says which files to touch and what to test. [`help wanted`](https://github.com/wheelgap/wheelgap/labels/help%20wanted) issues are bigger: a good next step once you've done one or two. The [`roadmap`](https://github.com/wheelgap/wheelgap/labels/roadmap) ones shape where wheelgap goes next.
- **Ask, and we'll assign the issue to you for 18 hours.** Comment "I'd like to take this" and we'll assign you. The 18 hours run from the moment you're assigned (our reply gives the end time). Open a pull request that links the issue (`Closes #N` or `Part of #N`) within those 18 hours (a draft is fine) to keep it. If there's no PR by then, the assignment lapses and we fix the issue ourselves, so please ask when you can start soon. If plans change, just tell us and we'll release it, no hard feelings. If your PR arrives after the 18 hours but before ours is open, we'll still review yours. An issue nobody has asked for goes to the first pull request opened for it.
- **Check before you start.** Look at the issue's assignee and linked PRs. While an issue is held for someone else, please pick another one. A PR from anyone else during a hold waits until the hold ends: if the assigned person's PR arrives in time, theirs is merged and the other is closed with a pointer to another issue; if not, we review the waiting PR instead of fixing the issue ourselves. A later PR for an issue that already has one is closed the same way.
- **Want to add something that isn't an issue yet?** Post it in [Discussions → Ideas](https://github.com/wheelgap/wheelgap/discussions/categories/ideas) first, so we can agree it fits before you spend time on it. Small fixes (typos, docs, obvious bugs) can go straight to a PR.
- **No issue that fits? Find a real bug.** Run wheelgap on a real project's lockfile and check any result you doubt with `pip download --only-binary=:all: --platform …`. If the two disagree, that's a bug worth reporting, and you're welcome to fix it too. [AGENTS.md](AGENTS.md#no-issue-fits-find-a-real-bug) has the exact steps, for people and coding agents alike. Please keep to one open self-filed issue at a time, and only file what pip contradicts.

## Making a pull request

1. Fork the repo and create a branch.
2. Make your change. Before pushing, run:
   ```bash
   uv run --group dev ruff format .
   uv run --group dev ruff check .
   uv run --group dev mypy
   uv run --group dev pytest
   ```
3. Open a PR. Put `Closes #123` in the description if it finishes the issue, so the issue closes when it's merged, or `Part of #123` if it's one step of a bigger issue.

The PR template has a short checklist:

- **Tests** for any behaviour change. Tests never hit the network: use the `fake_pypi` fixture in `tests/conftest.py`, or a lockfile fixture under `tests/fixtures/`.
- **A line in `CHANGELOG.md`** under `## Unreleased`, written for users.
- **README updates** if users would notice the change (a new flag, target or input format).
- Keep the code in the same style as the surrounding code. `ruff` handles formatting.

## What to expect

- A review within hours, usually. Most PRs need a small change or two, which is normal: the maintainer often pushes the fix to your branch and says what changed, so leave "Allow edits by maintainers" on. If you'd rather make the changes yourself, say so in the PR.
- PRs are squash-merged, so don't worry about tidying your commit history. You stay the author of the commit.
- You're credited in the CHANGELOG and the release notes, and you appear in the thanks at the end of the README.
- When your PR is merged, we suggest another issue that fits, if you'd like one.

## AI-assisted contributions

Using AI tools (coding agents, bug-fix bots and the like) is fine, and [AGENTS.md](AGENTS.md) helps them follow the house rules. We ask three things:

- **Say so in the PR description**, with the tool's name. It doesn't count against you; it just helps the reviewer know what to check.
- **You're responsible for the diff.** Read it, run the checks yourself, and be ready to explain what it does, the same as for code you write by hand.
- **One issue per PR.** Small fixes can skip the issue (see above); anything bigger needs an open issue or an idea agreed in Discussions. Pull requests that fail the checks, that the author can't explain, or that change things nobody asked for may be closed.

## Reporting a wrong result

Found a package that wheelgap misjudges? Open a [bug report](https://github.com/wheelgap/wheelgap/issues/new?template=bug_report.yml) with the output of the same command plus `--explain`. It lists the wheel filenames and why each was rejected, which is everything needed to write a test, so you don't have to share your lockfile. If you checked the package with `pip download --only-binary=:all: --platform …`, paste that too: it settles who's right.

## Checking wheelgap against pip and uv

`scripts/check_against_pip.py` compares wheelgap with pip on about 50 real PyPI packages: for each package's latest release and each of its targets (manylinux and musllinux on x86_64 and aarch64, Windows on x86_64 and ARM, macOS on Apple silicon, free-threaded 3.14t and glibc 2.17), it asks pip what it would install (`pip install --dry-run --no-deps --only-binary=:all:`, which picks a file as `pip download` does but fetches only its metadata) with the tags [AGENTS.md](AGENTS.md#no-issue-fits-find-a-real-bug) lists, and checks that pip picks a wheel exactly when wheelgap says `wheel`. It needs the network and pip, and takes a few minutes:

```bash
uv run --with pip python scripts/check_against_pip.py                 # everything
uv run --with pip python scripts/check_against_pip.py numpy orjson    # just these packages
uv run --with pip python scripts/check_against_pip.py -t win-arm64    # just this target (a platform or a label)
uv run python scripts/check_against_pip.py --installer uv numpy       # compare with uv
```

The uv check uses `uv pip compile` to resolve the wheel without installing it. The report lists unsupported targets such as free-threaded 3.14t with a reason. Run it on a default (GIL) build of CPython, because uv takes the implementation and free-threaded ABI of its tags from the interpreter.

Both checks ask wheelgap about a pin (`NAME==VERSION`), which wheelgap answers as pip installs it; a `uv.lock` it answers as uv does. pip and uv differ on one thing here: uv ignores an upper bound in `Requires-Python`, so it takes a wheel pip leaves out. The uv report lists such a check as not compared, with the reason, and it isn't a wheelgap error. Before filing any other disagreement with uv, check the same pin in the pip run.

Both modes print the mismatch rate (disagreements out of the checks compared) and every disagreement with a command to reproduce it; `--json FILE` also writes the totals, the rate, per-target counts and each difference to a file. The script exits 1 if any comparison disagrees and 2 if a check failed (for example, PyPI was unreachable) or there were no comparable targets. The [Accuracy](.github/workflows/accuracy.yml) workflow runs both modes every Monday, puts each rate in the run's summary and keeps the two results files as an artifact.

`scripts/check_projects.py` does the same for whole projects: a `uv.lock` or `poetry.lock` with its `pyproject.toml`, or a fully pinned requirements file, read the way the project uses it (markers, forks, `[tool.uv] sources`, extras and `conflicts`, groups, `environments`, includes). For each input and target it compares which packages install, at which version, and whether each comes from a wheel, from source or not at all, with `uv sync --frozen --dry-run` for a `uv.lock`, with pip and `uv pip compile` (both `--only-binary :all:`) for a requirements file, and for a `poetry.lock` with Poetry's own `poetry export` of the lock (pinned Poetry, run offline on the copied lock and `pyproject.toml` only), then `uv pip compile` for the exported file. Nothing from the project is run: its lock, `pyproject.toml` and requirements files are copied into a temporary folder and only read, a requirements file with any option but `--pre`, `--prefer-binary` or PyPI's own index (`--only-binary :none:`, `--find-links`, an index or `--trusted-host` of its own, `-c`, ...) is refused, and the check stops if uv or pip starts a build. It writes `results.json` (every cell, with the referee command where it doesn't agree) and `report.txt` (agreement per target and input kind, disagreements grouped), and caches the referees' answers in the output folder, so a rerun on a new commit is quick. Not compared, each with its reason: a `poetry.lock` that Poetry refuses to export (a stale lock), a Poetry 1.x lock's default install (wheelgap refuses a group selection there), packages wheelgap keeps for every extra of a `poetry.lock` by design (it says so in a note), a Python outside the project's `requires-python` or a `poetry.lock`'s `python-versions` (uv and Poetry refuse it; wheelgap answers by design, and the script adds the newest Python the project allows), a `python-versions` that can't be read for sure (`||`, two clauses with only a space between them) or that takes only some patch releases of the target's Python (`>=3.13.2`), a project whose `required-version` needs a newer uv, requirement lines with markers against pip (pip evaluates them for the machine it runs on), pins whose sdist's `Requires-Python` leaves the target out against pip, and rows whose path in the lock turns on a marker uv's `--python-platform` only emulates (`platform_machine` on Windows x86_64, `platform_release`, `platform_version`, a patch-level `python_full_version`). The docstring has the details:

```bash
uv run --with pip python scripts/check_projects.py manifest CORPUS_DIR -o manifest.json   # inputs from a corpus folder
uv run --with pip python scripts/check_projects.py run manifest.json -o results           # compare them all
```

### Whole-project agreement benchmark (1 December 2026)

The [original corpus pins](https://github.com/wheelgap/wheelgap/issues/798#issuecomment-7316555430) specify 98 inputs from 96 public repositories (82 uv locks, 8 Poetry locks and 8 pinned requirements files). The [rerun for #798](https://github.com/AdityaSreevatsaK/wheelgap/actions/runs/46713958131) used wheelgap at `e4e6aab85c00`, uv 0.13.10, pip 26.3 (CPython 3.14), Poetry 2.5.2 and poetry-plugin-export 1.10.2, with the script's default targets and own-Python selection. All 98 inputs were recovered at the specified commits. TradingAgents-CN was checked separately and excluded because uv refused its stale lock (missing workspace member `tradingagents-cn-pro`).

| Comparison | Package cells compared | Agreed | Disagreed | Not compared |
| --- | ---: | ---: | ---: | ---: |
| uv.lock vs uv sync (all) | 145,219 | 145,219 | 0 | 193 |
| uv.lock vs uv sync (default) | 96,123 | 96,123 | 0 | 62 |
| poetry.lock vs poetry export (all) | 5,378 | 5,378 | 0 | 0 |
| poetry.lock vs poetry export (default) | 3,530 | 3,530 | 0 | 192 |
| requirements vs pip | 2,802 | 2,802 | 0 | 126 |
| requirements vs uv pip compile | 2,846 | 2,846 | 0 | 6 |
| Total | 255,898 | 255,898 | 0 | 579 |

The counts sum both selection modes and referees, not distinct packages. The report has 434 additional target-level cells (56 agreements and 378 not compared), outside the package agreement rate; the separate TradingAgents-CN check adds 24 uncomparable target-level cells. Of the 81 uv locks included in the full run, two (claude-seo and Textual's) produced no cells, so the report counts 79 `uv.lock` inputs. The full run exited with code 2, which the script uses when a check fails: Poetry refused the stale locks in mem0 and diagrams (48 target-level cells, already documented in [#829](https://github.com/wheelgap/wheelgap/pull/829)). Every comparison that did run agreed.

For the six inputs named in [#798](https://github.com/wheelgap/wheelgap/issues/798), the newer uv compared 17,942 package cells in Airflow, 6,166 in MLflow and 1,960 in DSPy, all agreeing (26,068 in total). Free Claude Code pins Python 3.14.10 exactly: neither default Python target is allowed, and the minor-version own-Python selection does not add that exact patch release. Hermes Agent's `requires-python` (`>=3.11,<3.15`) admits 3.13, so the own-Python selection adds no 3.14 target; its uv `environments` start at 3.14, so uv and wheelgap both refuse the 3.13 targets, and 3.15 is outside `requires-python`. Neither produces a package-level comparison under the benchmark's target selection. TradingAgents-CN remains excluded as described above.

## Questions

Ask in [Discussions → Q&A](https://github.com/wheelgap/wheelgap/discussions/categories/q-a). No question is too basic.

Everyone taking part is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).
