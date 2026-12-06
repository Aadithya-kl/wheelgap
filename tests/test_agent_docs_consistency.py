"""Verify that agent docs (SKILL.md, Cursor rule, llms.txt, the agent recipe) only name things that exist."""

from __future__ import annotations

import contextlib
import io
import re
from pathlib import Path

import pytest
from test_docs import ANSI, anchors

from wheelgap import cli, mcp

ROOT = Path(__file__).resolve().parent.parent

AGENT_DOCS = [
    ROOT / "integrations" / "claude-code" / "skills" / "check-wheels" / "SKILL.md",
    ROOT / "integrations" / "cursor" / "wheelgap.mdc",
    ROOT / "llms.txt",
    ROOT / "docs" / "recipes.md",
]

# docs/recipes.md is mostly for people; only its agent section is checked here.
AGENT_SECTIONS = {ROOT / "docs" / "recipes.md": "## Using wheelgap from an agent or script"}

# Flags belonging to external tools (uvx, uv, pip) documented alongside wheelgap commands.
EXTERNAL_TOOL_FLAGS = frozenset(
    {
        "--dry-run",
        "--extra-index-url",
        "--from",
        "--frozen",
        "--ignore-installed",
        "--no-binary",  # pip's, in the settings `lockdown` prints
        "--locked",
        "--only-binary",  # pip's, in the settings `lockdown` prints
        "--refresh",
        "--report",
        "--script",
        "--upgrade-package",
    }
)

FLAG_RE = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
TOOL_RE = re.compile(r"\b(?:check|diff|explain|suggest|list)_[a-z_]+\b")
GITHUB_BLOB_RE = re.compile(
    r"https://github\.com/wheelgap/wheelgap/blob/main/([^\s)#`]+?)\.?(?:#([^\s)`]*))?(?=[\s)`]|$)"
)
RELATIVE_DOC_RE = re.compile(r"\]\(((?:\.\.?/)?docs/[^\s)#]+)(?:#([^\s)]*))?\)")
# An option line in --help: "  -p PYTHON, --python PYTHON   help text". Only the part before the help text counts,
# so a flag that's gone from the parser but still named in another option's help isn't taken as existing.
OPTION_LINE_RE = re.compile(r"^ {2}(-\S.*?)(?: {2,}|$)", re.MULTILINE)
URL_FRAGMENT_RE = re.compile(r"https?://[^\s)]+#[^\s)]*")
# A tool argument written as `name: true` or `name: false`.
TOOL_ARG_RE = re.compile(r"`([a-z_]+): (?:true|false)`")
# Arguments the agent docs name bare (`check_lockfile` takes `extras`, retry with `path` and without `inputs`). A bare
# backticked name can't be told from a result field (`ok`, `gap_wheel_index`) by pattern, so these are listed.
BARE_ARGUMENTS = {
    "path": ["check_lockfile", "check_dockerfile"],
    "inputs": ["check_dockerfile"],
    "context": ["check_dockerfile"],
    "python": ["check_lockfile", "explain_install_failure"],
    "targets": ["check_lockfile", "explain_install_failure"],
    "extras": ["check_lockfile"],
    "all_extras": ["check_lockfile"],
    "groups": ["check_lockfile"],
    "only_groups": ["check_lockfile"],
    "no_dev": ["check_lockfile"],
    "offline": ["check_lockfile"],
}


def agent_doc_text(path: Path) -> str:
    """Return the part of the file meant for agents: the whole file, or the section `AGENT_SECTIONS` names."""
    text = path.read_text(encoding="utf-8")
    heading = AGENT_SECTIONS.get(path)
    if heading is None:
        return text
    start = text.index(heading + "\n")
    end = text.find("\n## ", start + len(heading))
    return text[start : end if end != -1 else len(text)]


def collect_cli_flags(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Return every --flag that `wheelgap --help` and `wheelgap diff --help` list as an option."""
    monkeypatch.setenv("COLUMNS", "1000")  # one line per option, so the option strings stay together
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("PYTHON_COLORS", "0")
    flags: set[str] = set()
    for argv in (["--help"], ["diff", "--help"]):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 0
        found = {
            flag for line in OPTION_LINE_RE.findall(ANSI.sub("", buf.getvalue())) for flag in FLAG_RE.findall(line)
        }
        assert "--help" in found, f"no options read from `wheelgap {' '.join(argv)}`"
        flags |= found
    return flags


def collect_mcp_tools() -> set[str]:
    """Return every tool name registered in the wheelgap MCP server."""
    return {tool["name"] for tool in mcp.TOOLS}


def collect_mcp_arguments() -> set[str]:
    """Return every argument any wheelgap MCP tool accepts."""
    return {name for tool in mcp.TOOLS for name in tool["inputSchema"]["properties"]}


def find_stale_flags(text: str, cli_flags: set[str]) -> list[str]:
    cleaned = URL_FRAGMENT_RE.sub("", text)
    mentioned = set(FLAG_RE.findall(cleaned))
    return sorted(mentioned - cli_flags - EXTERNAL_TOOL_FLAGS)


def find_stale_tools(text: str, mcp_tools: set[str]) -> list[str]:
    mentioned = set(TOOL_RE.findall(text))
    return sorted(mentioned - mcp_tools)


def find_stale_arguments(text: str, mcp_arguments: set[str]) -> list[str]:
    # Only lines that name an MCP tool: elsewhere `name: true` is a --json output field, such as `unofficial: true`.
    mentioned = {arg for line in text.splitlines() if TOOL_RE.search(line) for arg in TOOL_ARG_RE.findall(line)}
    return sorted(mentioned - mcp_arguments)


def find_missing_doc_paths(text: str, root: Path = ROOT) -> list[str]:
    """Return each linked repo file that doesn't exist, and each `file.md#anchor` whose heading is gone."""
    missing = set()
    for rel, anchor in set(GITHUB_BLOB_RE.findall(text)) | set(RELATIVE_DOC_RE.findall(text)):
        path = root / rel
        if not path.is_file():
            missing.add(rel)
        elif anchor and path.suffix == ".md" and anchor not in anchors(path):
            missing.add(f"{rel}#{anchor}")
    return sorted(missing)


@pytest.mark.parametrize("doc_path", AGENT_DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_agent_doc_only_names_existing_flags(doc_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli_flags = collect_cli_flags(monkeypatch)
    stale = find_stale_flags(agent_doc_text(doc_path), cli_flags)
    rel = doc_path.relative_to(ROOT)
    assert stale == [], f"{rel} mentions unknown CLI flags: {stale}"


@pytest.mark.parametrize("doc_path", AGENT_DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_agent_doc_only_names_existing_mcp_tools(doc_path: Path) -> None:
    mcp_tools = collect_mcp_tools()
    stale = find_stale_tools(agent_doc_text(doc_path), mcp_tools)
    rel = doc_path.relative_to(ROOT)
    assert stale == [], f"{rel} mentions unknown MCP tools: {stale}"


@pytest.mark.parametrize("doc_path", AGENT_DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_agent_doc_only_names_existing_mcp_arguments(doc_path: Path) -> None:
    stale = find_stale_arguments(agent_doc_text(doc_path), collect_mcp_arguments())
    rel = doc_path.relative_to(ROOT)
    assert stale == [], f"{rel} mentions unknown MCP tool arguments: {stale}"


def test_bare_arguments_the_docs_name_exist() -> None:
    properties = {tool["name"]: set(tool["inputSchema"]["properties"]) for tool in mcp.TOOLS}
    gone = [
        f"{tool}.{arg}"
        for arg, tools in BARE_ARGUMENTS.items()
        for tool in tools
        if arg not in properties.get(tool, ())
    ]
    assert gone == [], f"agent docs name MCP tool arguments that no longer exist: {gone}"
    named = " ".join(agent_doc_text(path) for path in AGENT_DOCS)
    unused = [arg for arg in BARE_ARGUMENTS if f"`{arg}`" not in named]
    assert unused == [], f"BARE_ARGUMENTS lists arguments no agent doc names any more: {unused}"


def test_agent_section_is_found() -> None:
    for path, heading in AGENT_SECTIONS.items():
        section = agent_doc_text(path)
        assert section.startswith(heading)
        assert "\n## " not in section


@pytest.mark.parametrize("doc_path", AGENT_DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_agent_doc_only_links_existing_paths(doc_path: Path) -> None:
    missing = find_missing_doc_paths(agent_doc_text(doc_path))
    rel = doc_path.relative_to(ROOT)
    assert missing == [], f"{rel} links to missing repo paths: {missing}"


def test_option_lines_ignore_flags_named_in_help_text() -> None:
    help_text = "options:\n  -h, --help            show this help\n  --fix                 like --old-flag did\n"
    flags = {flag for line in OPTION_LINE_RE.findall(help_text) for flag in FLAG_RE.findall(line)}
    assert flags == {"--help", "--fix"}


def test_consistency_helpers_detect_stale_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    cli_flags = collect_cli_flags(monkeypatch)
    mcp_tools = collect_mcp_tools()

    assert find_stale_flags("Run `wheelgap --not-a-real-flag`", cli_flags) == ["--not-a-real-flag"]
    assert find_stale_tools("Call `check_nonexistent_thing`", mcp_tools) == ["check_nonexistent_thing"]
    mcp_arguments = collect_mcp_arguments()
    assert find_stale_arguments("`check_package` takes `explain: true` and `no_such_arg: true`", mcp_arguments) == [
        "no_such_arg"
    ]
    assert find_stale_arguments("With `--fix --json`, `unofficial: true` marks a gap wheel", mcp_arguments) == []
    assert find_missing_doc_paths("See https://github.com/wheelgap/wheelgap/blob/main/docs/no-such-page.md.") == [
        "docs/no-such-page.md"
    ]
    assert find_missing_doc_paths(
        "See [MCP](https://github.com/wheelgap/wheelgap/blob/main/docs/mcp.md#no-such-heading)"
    ) == ["docs/mcp.md#no-such-heading"]
    assert find_missing_doc_paths("See [the CLI](docs/no-such-page.md#usage)") == ["docs/no-such-page.md"]
    assert find_missing_doc_paths("See https://github.com/wheelgap/wheelgap/blob/main/docs/mcp.md") == []
