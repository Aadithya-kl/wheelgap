# AI coding agents

There are four ways to give a coding agent wheelgap: a few lines in your project's
[`AGENTS.md`](#for-your-projects-agentsmd), the `check-wheels` skill, a Cursor rule, or the
[MCP server](mcp.md). For an agent or script that runs the command line itself, the
[agent recipe](recipes.md#using-wheelgap-from-an-agent-or-script) covers the exit codes and reading `--json`.

## For your project's AGENTS.md

Most coding agents (Codex, GitHub Copilot's coding agent, Cursor, Jules, Amp, and Claude Code through a
`CLAUDE.md` that points to it) read an `AGENTS.md` in the project they work on. Paste this block into yours:
it reaches all of them, with nothing to install but [uv](https://docs.astral.sh/uv/).

```markdown
## Python dependencies: check wheels with wheelgap

When you add or upgrade a dependency, change the Python version, or change a Dockerfile's base image:

- Run `uvx wheelgap@latest --json` before the change and again after it (once the lockfile is updated), and
  compare. It takes the Python and platforms from `[tool.wheelgap]` in `pyproject.toml`; if there is no such
  table, ask which Python and platforms to check rather than running without them.
- When the Python version changes, update `python` in `[tool.wheelgap]` and run again without `-p`: a `-p`
  replaces every Python in the table rather than adding one.
- For a Docker image, run `uvx wheelgap@latest --dockerfile PATH/TO/Dockerfile --dockerfile-inputs --json`, so it
  checks what the image installs. If the image is built from another folder than the Dockerfile's (as in
  `docker build -f docker/Dockerfile .`), add `--dockerfile-context` with that folder. If it can't read the
  image, pass `-p` and `-t` too. With `summary.complete: false`, say the answer may miss what a `RUN` line
  installs.
- Don't trust the exit code alone (0 nothing fails the project's settings, 1 something does, 2 bad input): read
  `summary.with_gaps`, which counts every gap, and each package's `results`. `unknown` means it couldn't be
  checked: never report it as fine. Pass on any `wheelgap: note:` lines from stderr: they say what the answer
  doesn't cover.
- With gaps, run again with `--fix --json` and prefer the official upgrade it names (`kind: upgrade`). Ask
  before applying one that is a pre-release (`prerelease: true`) or needs uv's exclude-newer moved
  (`exclude_newer` is set).
  `gap_wheel` fixes are unofficial builds: ask before adding their index.
- When a `pip install` or `uv sync` fails building a package ("Failed building wheel for NAME", "Failed to build
  `NAME==VERSION`"), don't guess at compilers or system packages first. Save the output and run
  `uvx wheelgap@latest --from-log install.log -p PYTHON -t PLATFORM --json` with the Python and platform the
  install ran on (`linux-x86_64`, `linux-aarch64`, `musl-x86_64` or `musl-aarch64` for Alpine, `macos-arm64`,
  `macos-x86_64`, `win-amd64`, `win-arm64`): it names the packages that failed, why no wheel fit, and the release that has one. Prefer that
  release over installing build tools.
```

The block takes the targets from the project's [`[tool.wheelgap]`](configuration.md) table, so the agent
never has to guess `-p` and `-t`. Set it to what you ship, for example:

```toml
[tool.wheelgap]
python = ["3.13"]
targets = ["linux-x86_64", "linux-aarch64"]
```

No table yet? `uvx wheelgap@latest --suggest-targets` reads your CI and Dockerfiles and suggests one. Without
the table, change the block's command to pass `-p` and `-t` itself, as in
`uvx wheelgap@latest -p 3.13 -t linux-x86_64,linux-aarch64 --json`.

## No shell? Read the data API

Fetch `https://wheelgap.github.io/tracker/data/packages/NAME.json` for a public PyPI package. Lowercase `NAME` and replace each run of `-`, `_` or `.` with a single `-`. For example, open [the NumPy record](https://wheelgap.github.io/tracker/data/packages/numpy.json).

`version` is the release scanned and `generated` is the scan time. `results` maps each Python/platform label to its status, such as `"3.13 linux-aarch64": "wheel"`: `wheel`, `source` (builds from source on install), `missing` (can't install), `unknown` (the lookup failed) or `bundled` (Pyodide only: Pyodide ships its own build; `bundled[label].bundled_version` is its version and `vs_latest` compares it with `version` as `same`, `older` or `different`, all `null` if unknown). `results` covers the package's own files only: `install` (top 500 packages only) covers eight 3.14 and 3.14t labels, giving each one's `status` for the whole dependency tree (or `not_checked`), with the `blockers`, so a `wheel` in `results` can still mean a dependency builds from source. Results assume glibc 2.36, musl 1.2 and macOS 14.0. On another system, older or newer, a result can differ (a `source` on macOS 15 may be a wheel there), so run the CLI with `--glibc`, `--musl` or `--macos`. Read `error` if the lookup failed. `notes` lists workarounds, `changes` lists recent status changes, and `drops` lists releases that lost a wheel.

The tracker refreshes with the nightly scan and covers the latest release of each of the top 5,000 PyPI packages: a 404 means the package isn't among them or the name isn't normalized, and a missing label (Python 3.12, say) means that target isn't scanned. Neither means there's no wheel. Use the CLI or MCP for exact pins, dependency trees (`--deps`) and lockfile checks. See the [tracker Data API](https://wheelgap.github.io/tracker/api/) for the schema.

## The check-wheels skill

wheelgap ships a **`check-wheels` skill** that teaches coding agents to run it, read its JSON and suggest fixes. It
follows the open [Agent Skills](https://agentskills.io/) format.

**Claude Code** (install from the wheelgap repository as a plugin):

```text
/plugin marketplace add wheelgap/wheelgap
/plugin install wheelgap@wheelgap
```

On Claude Code 2.1.275 or later, `/plugin install wheelgap --marketplace wheelgap/wheelgap` does both in one step.

**Codex, Cursor, GitHub Copilot and others:** run `npx skills add wheelgap/wheelgap`, or copy
[`integrations/claude-code/skills/check-wheels/`](https://github.com/wheelgap/wheelgap/tree/main/integrations/claude-code/skills/check-wheels)
into your project's `.agents/skills/` folder.

## A Cursor rule

For a Cursor project rule instead, copy
[`integrations/cursor/wheelgap.mdc`](https://github.com/wheelgap/wheelgap/blob/main/integrations/cursor/wheelgap.mdc)
to `.cursor/rules/`.

## The MCP server

`wheelgap-mcp` lets any agent that speaks the [Model Context Protocol](https://modelcontextprotocol.io/) call
wheelgap as a tool, with no shell access needed:

```bash
claude mcp add wheelgap -- uvx --from wheelgap wheelgap-mcp
```

[MCP server](mcp.md) has its tools and the setup for Claude Code, Cursor, VS Code, Codex and Claude Desktop.

## Prevent source builds

When asked to stop dependencies from running build code at install time, run
`wheelgap lockdown uv.lock -p 3.13 -t linux-x86_64` with the project's deployment Python and platforms.
If it exits 1, don't apply the settings: tell the user which packages leave the plan incomplete and why,
with `--fix`'s way out. On exit 0, put the settings in the file named in the output. If that file is in a
parent folder, tell the user first: the settings then apply to every project under it.

When adding a dependency to a project that already sets `no-build = true`, check the updated lock with
`wheelgap uv.lock -p 3.13 -t linux-x86_64 --fail-on missing` for the same targets.
A git, path (other than a workspace member) or sdist-URL dependency isn't checked: uv refuses to build it
unless `no-binary-package` names it.
[Lockdown](cli.md#lockdown) explains exceptions for packages that still need source builds.

## Contributing with an agent

Contributing to wheelgap with an agent? See
[AGENTS.md](https://github.com/wheelgap/wheelgap/blob/main/AGENTS.md).
