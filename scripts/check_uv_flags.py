"""Check `--dockerfile-inputs`' table of uv flags (`_UV_FLAGS` in src/wheelgap/dockerfile.py) against a real uv.

    uv run python scripts/check_uv_flags.py [--uv PATH]

For every row, at every command level the row lists ("pip" is `uv pip FLAG install`, "install" is `uv pip install
FLAG`, "sync" is `uv sync FLAG`), it runs uv and checks that:

1. each spelling is taken once, as `--flag VALUE` and, where the row says so, as `--flag=VALUE`;
2. each spelling given twice, and each pair of the row's spellings (`--compile --compile-bytecode`), is refused
   with uv's "cannot be used multiple times", unless the row is `repeat`, when uv must take it;
3. a counted flag's repeated short form (`-qq`) is taken, and quiet with verbose at one level is refused;
4. a flag the row takes both before and after `install` is taken once at each (`uv pip -q install -q`);
5. a row and its `opposite`, in every order of up to three uses, are taken or refused as `_uv_flags_problem` says
   (the last of the two counts, and resets the other's count);
6. with each UV_ setting --dockerfile-inputs takes (`_UV_HARMLESS_ENV`, at each kind of value) set, every row is
   taken once at each of its levels, and a row with its opposite is taken or refused as `_uv_env_problem` says.

Every run is `--dry-run --offline` in a temporary project, with a fresh cache, no uv config and an empty
requirements file, so nothing is downloaded or installed. Only uv's argument parsing is judged: a run counts as
refused when uv exits 2 with clap's "For more information, try '--help'." line, whatever happens after parsing.

CI runs it against a pinned uv (ci.yml), and the weekly uv flags workflow against the latest release; it prints
the version it checked. Exit code 0 when uv agrees with every row, 1 when it doesn't (each disagreement is printed).
"""

from __future__ import annotations

import argparse
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from wheelgap.dockerfile import (  # noqa: E402
    _UV_FLAG_NAMES,
    _UV_FLAGS,
    _UV_HARMLESS_ENV,
    _UV_VALUES,
    _read_uv_flags,
    _uv_env_problem,
    _uv_flags_problem,
    _UvFlag,
)

_SAMPLES = {"-r": "requirements.txt", "-c": "requirements.txt"}  # a FILE: the empty requirements file


def _sample(flag: _UvFlag) -> str | None:
    """A value uv takes for the flag: the table's first choice, or a package name, or the empty requirements file."""
    if flag.value is None:
        return None
    if flag.names[0] in _SAMPLES:
        return _SAMPLES[flag.names[0]]
    if "[" in flag.value:
        return "packaging"
    return flag.value.split("|")[0]


# A value of each kind uv takes for the UV_ settings that are read: a switch both ways, else one it takes.
_ENV_SAMPLES = {"UV_LINK_MODE": ["copy"], "UV_PYTHON_DOWNLOADS": ["never"]}


def _env_samples(name: str, root: Path) -> list[str]:
    if name in _ENV_SAMPLES:
        return _ENV_SAMPLES[name]
    if name in _UV_VALUES:
        return ["1", "0"] if "true" in _UV_VALUES[name][0] else ["5"]
    return [str(root / "elsewhere")]  # a folder, or UV_VERSION, which uv doesn't read


def _spellings(flag: _UvFlag, name: str) -> list[list[str]]:
    """Each way to write `name` with the flag's sample value: `NAME VALUE`, and `NAME=VALUE` where the row takes it."""
    value = _sample(flag)
    if value is None:
        return [[name]]
    forms = [[name, value]]
    if flag.equals:
        forms.append([f"{name}={value}"])
    return forms


class _Uv:
    def __init__(self, uv: str, root: Path) -> None:
        self.uv = uv
        self.root = root
        self.runs = 0
        project = root / "project"
        project.mkdir()
        (project / "pyproject.toml").write_text(
            '[project]\nname = "app"\nversion = "0"\nrequires-python = ">=3.8"\n', encoding="utf-8"
        )
        (project / "requirements.txt").write_text("", encoding="utf-8")
        self.env = {
            key: value for key, value in os.environ.items() if not key.startswith(("UV_", "VIRTUAL_ENV", "PIP_"))
        }
        self.env |= {"UV_CACHE_DIR": str(root / "cache"), "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never"}
        self.project = project
        self._run(["lock", "--offline"], check=True)
        self._run(["venv", "--offline", "--quiet", str(root / "venv")], check=True)
        self.env["VIRTUAL_ENV"] = str(root / "venv")

    def _run(self, args: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        self.runs += 1
        done = subprocess.run(
            [self.uv, *args], cwd=self.project, env=self.env, capture_output=True, text=True, timeout=60, check=False
        )
        if check and done.returncode:
            sys.exit(f"`uv {' '.join(args)}` failed:\n{done.stderr}")
        return done

    def parse(self, level: str, words: list[str], after: list[str] | None = None) -> str:
        """ "taken", "repeated" (uv's "cannot be used multiple times") or "refused" (another parse error)."""
        names = {word.partition("=")[0] for word in words}
        if level == "pip":
            args = ["pip", *words, "install", *(after or []), "--dry-run", "--offline"]
        elif level == "install":
            args = ["pip", "install", *words, "--dry-run", "--offline"]
        else:
            args = ["sync", *words, "--dry-run", "--offline"]
        if level != "sync" and "-r" not in names and not names & {"--requirement", "--requirements"}:
            args += ["-r", "requirements.txt"]
        if level == "sync" and not names & {"--locked", "--frozen"}:
            args.append("--locked")
        done = self._run(args)
        if done.returncode == 2 and "For more information, try '--help'." in done.stderr:
            return "repeated" if "cannot be used multiple times" in done.stderr else "refused"
        return "taken"


def check(uv: _Uv) -> list[str]:
    problems: list[str] = []

    def expect(level: str, words: list[str], want: str, after: list[str] | None = None, context: str = "") -> None:
        got = uv.parse(level, words, after)
        if got != want:
            shown = " ".join(words) if level != "pip" else f"{' '.join(words)} install {' '.join(after or [])}"
            problems.append(
                f"{context + ' ' if context else ''}{level}: `{shown}`: the table expects {want}, uv: {got}"
            )

    for flag in _UV_FLAGS:
        for level in sorted(flag.where):
            for name in flag.names:
                for words in _spellings(flag, name):
                    expect(level, words, "taken")
            twice = "taken" if flag.repeat else "repeated"
            for first, second in itertools.product(flag.names, repeat=2):
                for a, b in itertools.product(_spellings(flag, first), _spellings(flag, second)):
                    expect(level, [*a, *b], twice)
            for name in flag.names:
                if flag.repeat and len(name) == 2 and flag.value is None:
                    expect(level, [name[0] + name[1] * 2], "taken")  # -qq
        if {"pip", "install"} <= flag.where:
            for words in _spellings(flag, flag.names[0]):
                expect("pip", words, "taken", after=words)
    for level in ("pip", "install", "sync"):
        expect(level, ["-q", "-v"], "refused")
    # A row and its opposite, in every order of up to three uses.
    sequences = [
        (flag, level, list(words))
        for flag in _UV_FLAGS
        if flag.opposite
        for level in sorted(flag.where)
        for length in (1, 2, 3)
        for words in itertools.product((flag.names[0], flag.opposite), repeat=length)
    ]
    for _, level, words in sequences:
        expect(level, words, "taken" if _uv_flags_problem(_read_uv_flags(words, level)[0]) is None else "repeated")
    # Each UV_ setting that is read, against every row once and the opposites' orders.
    base = dict(uv.env)
    for name in sorted(_UV_HARMLESS_ENV):
        for value in _env_samples(name, uv.root):
            uv.env = base | {name: value}
            context = f"{name}={value}"
            for flag in _UV_FLAGS:
                for level in sorted(flag.where):
                    refused = level == "install" and _uv_env_problem([flag.names[0]], {name: "here"}) is not None
                    want = "refused" if refused else "taken"
                    expect(level, _spellings(flag, flag.names[0])[0], want, context=context)
            for _, level, words in sequences:
                if _uv_flags_problem(_read_uv_flags(words, level)[0]) is None:
                    flags = [_UV_FLAG_NAMES[word].names[0] for word in words]
                    refused = level == "install" and _uv_env_problem(flags, {name: "here"}) is not None
                    expect(level, words, "refused" if refused else "taken", context=context)
    uv.env = base
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uv", default=shutil.which("uv") or "uv", help="the uv to check (default: uv on the PATH)")
    args = parser.parse_args()
    version = subprocess.run([args.uv, "--version"], capture_output=True, text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory(prefix="wheelgap-uv-flags-") as root:
        uv = _Uv(args.uv, Path(root))
        problems = check(uv)
    for problem in problems:
        print(problem)
    rows = len(_UV_FLAGS)
    if problems:
        print(f"{version}: {len(problems)} disagreements with the table ({rows} flags, {uv.runs} runs)")
        return 1
    print(f"{version}: agrees with every row of the table ({rows} flags, {uv.runs} runs)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
