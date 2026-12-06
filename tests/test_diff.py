import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import FAKE_INDEX

from wheelgap.api import Result, make_targets
from wheelgap.check import Status
from wheelgap.diff import Package, compare, git_ref_input, main, merge, worse, worse_on

TARGET = ["-p", "3.13", "-t", "linux-x86_64"]
TWO_TARGETS = ["-p", "3.13", "-t", "linux-x86_64", "-t", "win-amd64"]


def write_pair(tmp_path, old, new):
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    old_path, new_path = tmp_path / "old" / "requirements.txt", tmp_path / "new" / "requirements.txt"
    old_path.write_text(old)
    new_path.write_text(new)
    return str(old_path), str(new_path)


def test_diff_reports_a_package_that_lost_its_wheel(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\npurewheel==3.1\n", "ranged==1.9\npurewheel==3.1\n")
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "ranged 1.5 → 1.9",
        "  linux-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]


def test_diff_reports_a_new_package_with_gaps(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\nNoWheels==0.9\n")
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "NoWheels 0.9 (new)",
        "  linux-x86_64: ● source",
        "1 new package has gaps.",
    ]


def test_diff_ignores_new_packages_with_wheels_and_improvements(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.9\n", "ranged==2.0\npurewheel==3.1\n")
    assert main([old, new, *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_matches_packages_by_canonical_name(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "nowheels==0.9\n", "NoWheels==0.9\n")
    assert main([old, new, *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_of_identical_files_exits_0(fake_pypi, tmp_path, capsys):
    text = "ranged==1.9\nnowheels==0.9\npurewheel==3.1\n"
    old, new = write_pair(tmp_path, text, text)
    assert main([old, new, *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_labels_targets_with_python_when_there_are_several(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged==1.9\n")
    assert main([old, new, "-p", "3.13", "-p", "3.14", "-t", "linux-x86_64"]) == 1
    assert capsys.readouterr().out.splitlines()[1:3] == [
        "  3.13 linux-x86_64: ✓ → ● source",
        "  3.14 linux-x86_64: ✓ → ● source",
    ]


def test_diff_takes_next(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged==1.9\n")
    assert main([old, new, "-p", "next", "-t", "linux-x86_64", "--json"]) == 1
    out, err = capsys.readouterr()
    assert [t["python"] for t in json.loads(out)["targets"]] == ["3.15"]
    assert "wheelgap: note: next is Python 3.15, the newest CPython this wheelgap version knows" in err


# Platform flags (#286): the new release's only Linux wheel is manylinux_2_34, the old one's is manylinux_2_28, so the
# move is fine at the default glibc (2.36) but worse when the deployment floor is lower, as on RHEL 8 (glibc 2.28).
NEW_GLIBC_PAIR = ("glibclag==1.0\n", "glibclag==1.1\n")
GLIBCLAG_WORSE = [
    "glibclag 1.0 → 1.1",
    "  linux-x86_64: ✓ → ● source",
    "1 package got worse.",
]


def test_diff_default_glibc_ignores_a_manylinux_floor_the_target_is_above(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, *NEW_GLIBC_PAIR)
    assert main([old, new, *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_glibc_flag_counts_a_lost_manylinux_wheel(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, *NEW_GLIBC_PAIR)
    assert main([old, new, *TARGET, "--glibc", "2.28"]) == 1
    assert capsys.readouterr().out.splitlines() == GLIBCLAG_WORSE


def test_diff_musl_flag_counts_a_lost_musllinux_wheel(fake_pypi, tmp_path, capsys):
    # The new release's only musl wheel is musllinux_1_2, the old one's is musllinux_1_1.
    old, new = write_pair(tmp_path, "musllag==1.0\n", "musllag==1.1\n")
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--musl", "1.1"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "musllag 1.0 → 1.1",
        "  musl-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]


def test_diff_macos_flag_counts_a_wheel_above_the_floor(fake_pypi, tmp_path, capsys):
    # The new release's only macOS wheel is macosx_14_0, the old one's is macosx_13_0.
    old, new = write_pair(tmp_path, "maclag==1.0\n", "maclag==1.1\n")
    assert main([old, new, "-p", "3.13", "-t", "macos-arm64"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]
    assert main([old, new, "-p", "3.13", "-t", "macos-arm64", "--macos", "13.0"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "maclag 1.0 → 1.1",
        "  macos-arm64: ✓ → ● source",
        "1 package got worse.",
    ]


def test_diff_ios_flag_counts_a_wheel_above_the_floor(fake_pypi, tmp_path, capsys, monkeypatch):
    # The new release's only iOS wheel is ios_15_0, above the default 13.0 floor.
    monkeypatch.setitem(
        FAKE_INDEX,
        "ioslag",
        {
            "1.0": ["ioslag-1.0-cp313-cp313-ios_13_0_arm64_iphoneos.whl", "ioslag-1.0.tar.gz"],
            "1.1": ["ioslag-1.1-cp313-cp313-ios_15_0_arm64_iphoneos.whl", "ioslag-1.1.tar.gz"],
        },
    )
    old, new = write_pair(tmp_path, "ioslag==1.0\n", "ioslag==1.1\n")
    assert main([old, new, "-p", "3.13", "-t", "ios-arm64"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "ioslag 1.0 → 1.1",
        "  ios-arm64: ✓ → ✗ missing",
        "1 package got worse.",
    ]
    assert main([old, new, "-p", "3.13", "-t", "ios-arm64", "--ios", "15.0"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]
    assert main([old, new, "-p", "3.13", "-t", "ios-arm64", "--ios", "not-a-version"]) == 2
    assert "wheelgap: error:" in capsys.readouterr().err


def test_diff_android_api_flag_counts_a_wheel_above_the_floor(fake_pypi, tmp_path, capsys, monkeypatch):
    # The new release's only Android wheel is android_26, above the default API 24 floor.
    monkeypatch.setitem(
        FAKE_INDEX,
        "androidlag",
        {
            "1.0": ["androidlag-1.0-cp313-cp313-android_24_arm64_v8a.whl", "androidlag-1.0.tar.gz"],
            "1.1": ["androidlag-1.1-cp313-cp313-android_26_arm64_v8a.whl", "androidlag-1.1.tar.gz"],
        },
    )
    old, new = write_pair(tmp_path, "androidlag==1.0\n", "androidlag==1.1\n")
    assert main([old, new, "-p", "3.13", "-t", "android-arm64"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "androidlag 1.0 → 1.1",
        "  android-arm64: ✓ → ✗ missing",
        "1 package got worse.",
    ]
    assert main([old, new, "-p", "3.13", "-t", "android-arm64", "--android-api", "26"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]
    assert main([old, new, "-p", "3.13", "-t", "android-arm64", "--android-api", "abc"]) == 2
    assert "wheelgap: error:" in capsys.readouterr().err


def test_diff_distro_supplies_the_libc_version(fake_pypi, tmp_path, capsys):
    # rhel-8 is glibc 2.28, so it must see what --glibc 2.28 sees; the alias rocky-8 resolves the same way.
    old, new = write_pair(tmp_path, *NEW_GLIBC_PAIR)
    assert main([old, new, *TARGET, "--distro", "rhel-8"]) == 1
    assert capsys.readouterr().out.splitlines() == GLIBCLAG_WORSE
    assert main([old, new, *TARGET, "--distro", "rocky-8", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    (item,) = data["worse"]
    assert item["name"] == "glibclag" and item["targets"]["linux-x86_64"]["new_status"] == "source"


def test_diff_distro_does_not_select_targets(fake_pypi, tmp_path, capsys):
    # --distro supplies a libc version only: with -t win-amd64 the Linux glibc floor is never checked (glibclag is
    # source on both sides there). Had --distro selected linux-x86_64, the move would be reported.
    old, new = write_pair(tmp_path, *NEW_GLIBC_PAIR)
    assert main([old, new, "-p", "3.13", "-t", "win-amd64", "--distro", "rhel-8"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_explicit_libc_wins_over_distro(fake_pypi, tmp_path, capsys):
    glibc_dir = tmp_path / "glibc"
    musl_dir = tmp_path / "musl"
    glibc_dir.mkdir()
    musl_dir.mkdir()
    old, new = write_pair(glibc_dir, *NEW_GLIBC_PAIR)
    assert main([old, new, *TARGET, "--distro", "ubuntu-24.04", "--glibc", "2.28"]) == 1
    assert capsys.readouterr().out.splitlines() == GLIBCLAG_WORSE
    old_m, new_m = write_pair(musl_dir, "musllag==1.0\n", "musllag==1.1\n")
    assert main([old_m, new_m, "-p", "3.13", "-t", "musl-x86_64", "--distro", "alpine", "--musl", "1.1"]) == 1
    assert "musllag 1.0 → 1.1" in capsys.readouterr().out


def test_diff_unknown_distro_exits_2(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\n")
    assert main([old, new, *TARGET, "--distro", "not-a-distro"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("wheelgap: error: unknown distro 'not-a-distro'")


def test_diff_counts_a_package_it_can_no_longer_check_as_worse(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged==9.9\n")  # 9.9 isn't on the index
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines()[:2] == ["ranged 1.5 → 9.9", "  linux-x86_64: ✓ → ? unknown"]


def test_diff_notes_packages_unknown_on_both_sides(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "does-not-exist==1.0\n", "does-not-exist==1.0\n")
    assert main([old, new, *TARGET]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse."]
    assert "couldn't check does-not-exist in either lockfile" in err


def test_diff_counts_unknown_at_a_new_version_as_worse(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "does-not-exist==1.0\n", "does-not-exist==2.0\n")
    assert main([old, new, *TARGET]) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "does-not-exist 1.0 → 2.0",
        "  linux-x86_64: ? unknown → ? unknown",
        "1 package got worse.",
    ]
    assert "couldn't check" not in err


@pytest.mark.parametrize("index", ["https://pypi.org/simple", "https://mirror.example.com/simple/"])
@pytest.mark.parametrize(
    "pair, flags",
    [
        (("ranged==1.5\n", "ranged==1.9\n"), []),
        (("ranged==1.5\n", "ranged==1.9\n"), ["--json"]),
        (None, ["--deps"]),
    ],
)
def test_diff_refuses_a_simple_wheelgap_index_url_before_any_lookup(
    fake_pypi, tmp_path, capsys, monkeypatch, index, pair, flags
):
    from wheelgap.cli import main as cli_main

    monkeypatch.setenv("WHEELGAP_INDEX_URL", index)
    assert cli_main(["purewheel==3.1", *TARGET]) == 2
    main_error = capsys.readouterr().err.strip().splitlines()[-1]
    error, _ = main_error.removeprefix("wheelgap: error: ").split(" To use a simple index", 1)
    old, new = write_pair(tmp_path, *pair) if pair else ("ranged==1.5", "ranged==1.9")
    assert main([old, new, *TARGET, *flags]) == 2
    out, err = capsys.readouterr()
    assert fake_pypi == []
    # The main command's error and JSON API advice; its --index-url advice is for a flag diff doesn't have.
    message = (
        f"{error} wheelgap diff can't use a simple index (it has no --index-url): "
        "check each lockfile with wheelgap --index-url instead."
    )
    assert error.startswith("WHEELGAP_INDEX_URL points at a simple index") and "JSON API" in error
    assert err == f"wheelgap: error: {message}\n"
    if "--json" in flags:
        assert json.loads(out)["error"] == {"message": message, "type": "SourceError"}
    else:
        assert out == ""


def test_diff_counts_a_package_now_installed_from_git_as_worse(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged @ git+https://github.com/example/ranged@v1.9\n")
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "ranged 1.5 → (url)",
        "  linux-x86_64: ✓ → skipped (url)",
        "1 package got worse.",
    ]


def test_diff_counts_a_package_now_from_a_private_index_as_worse(fake_pypi, tmp_path, capsys):
    old, _ = write_pair(tmp_path, "ranged==1.5\n", "")
    new = tmp_path / "new" / "Pipfile.lock"
    lock = {
        "_meta": {"sources": [{"name": "internal", "url": "https://pkgs.example.com/simple"}]},
        "default": {"ranged": {"version": "==1.9", "index": "internal"}},
    }
    new.write_text(json.dumps(lock), encoding="utf-8")
    assert main([old, str(new), *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "ranged 1.5 → 1.9",
        "  linux-x86_64: ✓ → skipped (private index)",
        "1 package got worse.",
    ]


@pytest.mark.parametrize(
    "new",
    [
        "purewheel==3.1\n",  # removed
        'ranged @ git+https://github.com/example/ranged@v1.9 ; sys_platform == "win32"\n',  # not on this target
    ],
)
def test_diff_ignores_a_package_new_no_longer_installs(fake_pypi, tmp_path, capsys, new):
    old, new = write_pair(tmp_path, "ranged==1.5\npurewheel==3.1\n", new)
    assert main([old, new, *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_compares_a_package_both_checked_and_skipped_per_target(fake_pypi, tmp_path, capsys):
    new = (
        'ranged==1.5 ; sys_platform == "win32"\n'
        'ranged @ git+https://github.com/example/ranged@v1 ; sys_platform == "linux"\n'
    )
    old, new = write_pair(tmp_path, "ranged==1.5\n", new)
    assert main([old, new, *TWO_TARGETS]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "ranged 1.5",
        "  linux-x86_64: ✓ → skipped (url)",
        "1 package got worse.",
    ]


def test_diff_reports_a_new_skipped_package_as_a_new_gap(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\nfoo @ git+https://github.com/example/foo@v1\n")
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "foo (url) (new)",
        "  linux-x86_64: skipped (url)",
        "1 new package has gaps.",
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("foo @ git+https://github.com/example/foo@v1\n", "foo @ git+https://github.com/example/foo@v2\n"),
        ("-e ./foo\n", "-e ./foo\n"),
    ],
)
def test_diff_leaves_a_package_skipped_on_both_sides_alone(fake_pypi, tmp_path, capsys, old, new):
    old, new = write_pair(tmp_path, old, new)
    assert main([old, new, *TARGET]) == 0


def test_diff_matches_a_requirements_path_by_its_path(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "./ranged\n")
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "./ranged (path) (new)",
        "  linux-x86_64: skipped (path)",
        "1 new package has gaps.",
    ]


UV_HEAD = 'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n\n'
UV_PUREWHEEL = (
    '[[package]]\nname = "purewheel"\nversion = "3.1"\nsource = { registry = "https://pypi.org/simple" }\n'
    'wheels = [\n    { url = "https://files.pythonhosted.org/packages/aa/purewheel-3.1-py3-none-any.whl", '
    'hash = "sha256:00", size = 1 },\n]\n\n'
)
GIT_SOURCE = '{ git = "https://github.com/e/purewheel?rev=abc#abc" }'
UV_GIT = f'[[package]]\nname = "purewheel"\nversion = "3.2"\nsource = {GIT_SOURCE}\n\n'


def uv_lock(deps):
    root = '[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { editable = "." }\ndependencies = [\n'
    return UV_HEAD + root + "".join(f"    {d},\n" for d in deps) + "]\n\n"


def test_diff_follows_the_uv_lock_graph_for_skipped_packages(fake_pypi, tmp_path, capsys):
    # The git build is only reached on Linux (the marker is on the edge, not the package), so Windows is unchanged.
    old = uv_lock(['{ name = "purewheel" }']) + UV_PUREWHEEL
    new = (
        uv_lock(
            [
                """{ name = "purewheel", version = "3.1", source = { registry = "https://pypi.org/simple" }, """
                """marker = "sys_platform == 'win32'" }""",
                f"""{{ name = "purewheel", version = "3.2", source = {GIT_SOURCE}, """
                """marker = "sys_platform != 'win32'" }""",
            ]
        )
        + UV_PUREWHEEL
        + UV_GIT
    )
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    (tmp_path / "old" / "uv.lock").write_text(old)
    (tmp_path / "new" / "uv.lock").write_text(new)
    assert main([str(tmp_path / "old"), str(tmp_path / "new"), *TWO_TARGETS]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "purewheel 3.1 → 3.1, 3.2",
        "  linux-x86_64: ✓ → skipped (git)",
        "1 package got worse.",
    ]


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ((Status.WHEEL, Status.SOURCE), Status.SOURCE),
        ((Status.MISSING, Status.SOURCE), Status.MISSING),
        ((Status.MISSING, Status.UNKNOWN), Status.UNKNOWN),
        ((Status.NOT_NEEDED, Status.WHEEL), Status.WHEEL),
        ((Status.NOT_NEEDED, Status.NOT_NEEDED), Status.NOT_NEEDED),
    ],
)
def test_merge_takes_the_worst_status_per_target(statuses, expected):
    (t,) = make_targets("3.13", "linux-x86_64")
    results = [Result("Ranged", str(i), {t: s}) for i, s in enumerate(statuses)]
    (pkg,) = merge(results, [t]).values()
    assert pkg.statuses[t] is expected
    assert pkg.version == "0, 1"


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (Status.WHEEL, Status.SOURCE, True),
        (Status.SOURCE, Status.MISSING, True),
        (Status.NOT_NEEDED, Status.SOURCE, True),
        (Status.BUNDLED, Status.WHEEL, False),
        (Status.WHEEL, Status.NOT_NEEDED, False),
        (Status.MISSING, Status.SOURCE, False),
        (Status.SOURCE, Status.SOURCE, False),
        # unknown isn't ranked against the others: only a known-good result after it is "not worse".
        (Status.WHEEL, Status.UNKNOWN, True),
        (Status.MISSING, Status.UNKNOWN, True),
        (Status.UNKNOWN, Status.SOURCE, True),
        (Status.UNKNOWN, Status.MISSING, True),
        (Status.UNKNOWN, Status.WHEEL, False),
        (Status.UNKNOWN, Status.NOT_NEEDED, False),
        (Status.UNKNOWN, Status.UNKNOWN, False),
    ],
)
def test_worse(old, new, expected):
    assert worse(old, new) is expected


INDEX_URL_CONFIG = '[tool.wheelgap]\nindex-url = "https://nonexistent.invalid/simple"\n'
INDEX_URL_REFUSAL = (
    "sets index-url in [tool.wheelgap], which wheelgap diff doesn't read yet, so it would check PyPI instead of that "
    "index; check each lockfile with wheelgap instead, which uses it"
)


@pytest.mark.parametrize("side", ["old", "new"])
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_diff_refuses_index_url_in_either_project_before_any_lookup(fake_pypi, tmp_path, capsys, side, flags):
    # The main command would check these packages on that index; diff checked PyPI and said "Nothing got worse."
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\n")
    pyproject = tmp_path / side / "pyproject.toml"
    pyproject.write_text(INDEX_URL_CONFIG, encoding="utf-8")
    assert main([old, new, *TARGET, *flags]) == 2
    out, err = capsys.readouterr()
    assert fake_pypi == []
    where = str(pyproject) if side == "new" else f"the pyproject.toml beside {old}"
    assert err == f"wheelgap: error: {where} {INDEX_URL_REFUSAL}\n"
    assert "nonexistent" not in err  # the URL may hold credentials
    if flags:
        assert json.loads(out)["error"] == {"message": f"{where} {INDEX_URL_REFUSAL}", "type": "SourceError"}
    else:
        assert out == ""


def test_diff_deps_refuses_index_url_in_the_project(fake_pypi, tmp_path, capsys, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(INDEX_URL_CONFIG, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["ranged==1.5", "ranged==1.9", "--deps", *TARGET]) == 2
    assert fake_pypi == [] and INDEX_URL_REFUSAL in capsys.readouterr().err


STATUSES = [Status.WHEEL, Status.BUNDLED, Status.NOT_NEEDED, Status.SOURCE, Status.MISSING, Status.UNKNOWN, "skipped"]
# Every (old, new) pair that counts as worse at any version (and unknown → unknown at a new one): the rest don't.
WORSE_PAIRS = {
    *((old, new) for old in (Status.WHEEL, Status.BUNDLED, Status.NOT_NEEDED) for new in STATUSES[3:]),
    *((Status.SOURCE, new) for new in STATUSES[4:]),
    (Status.MISSING, Status.UNKNOWN),
    (Status.MISSING, "skipped"),
    *((old, new) for old in (Status.UNKNOWN, "skipped") for new in (Status.SOURCE, Status.MISSING)),
    (Status.UNKNOWN, "skipped"),
    ("skipped", Status.UNKNOWN),
}


@pytest.mark.parametrize("new_version", ["1.0", "2.0"])
@pytest.mark.parametrize("new", STATUSES, ids=str)
@pytest.mark.parametrize("old", STATUSES, ids=str)
def test_worse_on_every_pair(old, new, new_version):
    (t,) = make_targets("3.13", "linux-x86_64")

    def package(status, version):
        if status == "skipped":
            return Package("x", [version], {t: Status.NOT_NEEDED}, skips={t: "git"})
        return Package("x", [version], {t: status})

    expected = (old, new) in WORSE_PAIRS or (old is new is Status.UNKNOWN and new_version != "1.0")
    assert worse_on(package(old, "1.0"), package(new, new_version), t) is expected


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["{tmp}/missing.txt", "{new}"], "missing.txt"),
        (["{tmp}/empty", "{new}"], "no lockfile found"),
        (["{tmp}/notes.md", "{new}"], "don't know how to read"),
        (["{tmp}/pyproject.toml", "{new}"], "pyproject.toml: a pyproject.toml lists direct dependencies only"),
        (["{new}", "{new}", "-t", "linux-aarch46"], "unknown target 'linux-aarch46'"),
        (["{new}", "{new}", "-p", "three"], "can't parse Python version"),
    ],
)
def test_diff_bad_input_exits_2(fake_pypi, tmp_path, capsys, args, message):
    (tmp_path / "notes.md").write_text("hi\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\ndependencies = ["purewheel==3.1"]\n')
    (tmp_path / "empty").mkdir()
    new = tmp_path / "requirements.txt"
    new.write_text("purewheel==3.1\n")
    argv = [a.format(tmp=tmp_path, new=new) for a in args]
    if "-p" not in argv:
        argv += ["-p", "3.13"]
    assert main(argv) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("wheelgap: error: ") and message in err


@pytest.mark.parametrize("side", ["old", "new"])
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_diff_missing_file_names_it_as_typed(fake_pypi, tmp_path, capsys, monkeypatch, side, flags):
    # As the main command says it, with the argument as typed: not FileNotFoundError and an absolute path (#728).
    (tmp_path / "requirements.txt").write_text("purewheel==3.1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    sides = ["nope.txt", "requirements.txt"] if side == "old" else ["requirements.txt", "nope.txt"]
    assert main([*sides, *TARGET, *flags]) == 2
    out, err = capsys.readouterr()
    assert err == "wheelgap: error: nope.txt: no such file\n"
    if flags:
        assert json.loads(out)["error"] == {"message": "nope.txt: no such file", "type": "SourceError"}
    else:
        assert out == ""
    assert fake_pypi == []  # and neither side is looked up


def test_diff_json(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\npurewheel==3.1\n", "ranged==1.9\nNoWheels==0.9\n")
    assert main([old, new, *TWO_TARGETS, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [t["label"] for t in data["targets"]] == ["linux-x86_64", "win-amd64"]
    assert data["worse"] == [
        {
            "name": "ranged",
            "old_versions": ["1.5"],
            "new_versions": ["1.9"],
            "targets": {
                "linux-x86_64": {"old_status": "wheel", "new_status": "source"},
                "win-amd64": {"old_status": "wheel", "new_status": "source"},
            },
            # Where it's written in the new input (relative to its folder), for the Action's annotation.
            "file": "requirements.txt",
            "line": 1,
        }
    ]
    assert data["new"] == [
        {
            "name": "NoWheels",
            "versions": ["0.9"],
            "targets": {"linux-x86_64": {"status": "source"}, "win-amd64": {"status": "source"}},
            "file": "requirements.txt",
            "line": 2,
        }
    ]
    assert data["summary"] == {"worse": 1, "new": 1} and data["unchecked"] == []


def test_diff_json_line_is_the_new_lockfiles_only_when_certain(fake_pypi, tmp_path, capsys, monkeypatch):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "# bumped\nranged==1.9\n")
    assert main([old, new, *TARGET, "--json"]) == 1
    assert {k: v for k, v in json.loads(capsys.readouterr().out)["worse"][0].items() if k in ("file", "line")} == {
        "file": "requirements.txt",
        "line": 2,
    }
    # A name on two lines with the same markers could be either, so no line.
    Path(new).write_text("ranged==1.9\nranged==1.9\n")
    assert main([old, new, *TARGET, "--json"]) == 1
    assert not {"file", "line"} & set(json.loads(capsys.readouterr().out)["worse"][0])
    # git's REF:PATH is read into a temporary file: no line in it is the checkout's.
    Path(new).write_text("ranged==1.9\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run([*git, "add", "new/requirements.txt"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-qm", "new"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    assert main([old, "HEAD:new/requirements.txt", *TARGET, "--json"]) == 1
    assert not {"file", "line"} & set(json.loads(capsys.readouterr().out)["worse"][0])


def test_diff_json_line_of_a_package_in_an_include_names_that_file(fake_pypi, tmp_path, capsys):
    # The line is the include's, so the file must be too: line 8 of the top file would point at the wrong line.
    old, new = write_pair(tmp_path, "ranged==1.5\n", "# a\n# b\n# c\n-r common/inc.txt\n")
    (tmp_path / "new" / "common").mkdir()
    (tmp_path / "new" / "common" / "inc.txt").write_text("# 1\n# 2\n# 3\n# 4\n# 5\n# 6\n# 7\nranged==1.9\n")
    assert main([old, new, *TARGET, "--json"]) == 1
    (entry,) = json.loads(capsys.readouterr().out)["worse"]
    assert (entry["file"], entry["line"]) == ("common/inc.txt", 8)


def test_diff_json_nothing_worse(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.9\n", "ranged==2.0\n")
    assert main([old, new, *TARGET, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["worse"] == [] and data["new"] == [] and data["summary"] == {"worse": 0, "new": 0}


def test_diff_json_skipped_cells_say_why(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel @ git+https://example.com/purewheel\n")
    assert main([old, new, *TARGET, "--json"]) == 1
    (item,) = json.loads(capsys.readouterr().out)["worse"]
    assert item["old_versions"] == ["3.1"] and item["new_versions"] == []  # not "(url)"
    assert item["targets"]["linux-x86_64"] == {"old_status": "wheel", "new_status": "skipped", "new_skip_reason": "url"}


def test_diff_json_bad_input(fake_pypi, tmp_path, capsys):
    assert main([str(tmp_path / "nope.lock"), str(tmp_path / "nope.lock"), *TARGET, "--json"]) == 2
    out, err = capsys.readouterr()
    error = json.loads(out)["error"]
    assert error["type"] and "nope.lock" in error["message"] and err.startswith("wheelgap: error:")


def test_wheelgap_diff_subcommand(fake_pypi, tmp_path, capsys, monkeypatch):
    from wheelgap.cli import main as cli_main

    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged==1.9\n")
    monkeypatch.chdir(tmp_path)
    assert cli_main(["diff", old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "1 package got worse."
    with pytest.raises(SystemExit):
        cli_main(["diff", "--help"])
    assert "wheelgap diff" in capsys.readouterr().out


def test_a_folder_named_diff_is_still_an_input(fake_pypi, tmp_path, capsys, monkeypatch):
    from wheelgap.cli import main as cli_main

    (tmp_path / "diff").mkdir()
    (tmp_path / "diff" / "requirements.txt").write_text("purewheel==3.1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert cli_main(["diff", *TARGET]) == 0  # the subcommand would exit 2: it needs OLD and NEW
    assert "reading ./diff as an input" in capsys.readouterr().err


def test_diff_json_unknown_version_is_an_empty_list(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\nno-such-package\n")
    assert main([old, new, *TARGET, "--json"]) == 1
    (item,) = json.loads(capsys.readouterr().out)["new"]
    assert item["versions"] == [] and item["targets"]["linux-x86_64"] == {"status": "unknown"}


# REF:PATH inputs (#199): `wheelgap diff origin/main:uv.lock uv.lock` reads the old side with `git show`.
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git isn't installed")
UV_OLD = uv_lock(['{ name = "purewheel" }']) + UV_PUREWHEEL
UV_NEW = (
    uv_lock(
        [
            """{ name = "purewheel", version = "3.1", source = { registry = "https://pypi.org/simple" }, """
            """marker = "sys_platform == 'win32'" }""",
            f"""{{ name = "purewheel", version = "3.2", source = {GIT_SOURCE}, """
            """marker = "sys_platform != 'win32'" }""",
        ]
    )
    + UV_PUREWHEEL
    + UV_GIT
)


def git(*args, cwd):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repo whose HEAD has UV_OLD as uv.lock, with UV_NEW in the working copy."""
    git("init", "-q", cwd=tmp_path)
    (tmp_path / "uv.lock").write_text(UV_OLD)
    git("add", "uv.lock", cwd=tmp_path)
    git("commit", "-q", "-m", "old", cwd=tmp_path)
    (tmp_path / "uv.lock").write_text(UV_NEW)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@needs_git
def test_diff_reads_a_git_ref(fake_pypi, repo, capsys):
    assert main(["HEAD:uv.lock", "uv.lock", *TWO_TARGETS]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "purewheel 3.1 → 3.1, 3.2",
        "  linux-x86_64: ✓ → skipped (git)",
        "1 package got worse.",
    ]
    # The same ref on both sides: nothing changed, and no temporary file is left in the repo.
    assert main(["HEAD:uv.lock", "HEAD:./uv.lock", *TWO_TARGETS]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]
    assert sorted(p.name for p in repo.iterdir()) == [".git", "uv.lock"]


@needs_git
def test_diff_reads_a_git_ref_json(fake_pypi, repo, capsys):
    assert main(["HEAD:uv.lock", "uv.lock", *TWO_TARGETS, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in data["worse"]] == ["purewheel"]
    assert data["summary"] == {"worse": 1, "new": 0}


@needs_git
@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("nosuchbranch:uv.lock", "invalid object name 'nosuchbranch'"),
        ("HEAD:poetry.lock", "path 'poetry.lock' does not exist in 'HEAD'"),
        # A ref that looks like an option stays a ref: git doesn't write the file.
        ("--output=out.txt:uv.lock", "can't read --output=out.txt:uv.lock from git"),
    ],
)
def test_diff_bad_git_ref_exits_2(fake_pypi, repo, capsys, ref, message):
    assert main([*TARGET, "--", ref, "uv.lock"]) == 2  # `--`: argparse would read --output=... as its own option
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("wheelgap: error: GitInputError: ") and message in err
    assert sorted(p.name for p in repo.iterdir()) == [".git", "uv.lock"]  # git wrote nothing


@needs_git
def test_diff_bad_git_ref_json_error(fake_pypi, repo, capsys):
    assert main(["nosuchbranch:uv.lock", "uv.lock", *TARGET, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["type"] == "GitInputError"


@needs_git
def test_diff_refuses_index_url_in_the_ref_copy(fake_pypi, repo, capsys):
    # The pyproject.toml at the ref comes along with its lockfile, so its index-url counts, as for a file.
    (repo / "pyproject.toml").write_text(INDEX_URL_CONFIG, encoding="utf-8")
    git("add", "pyproject.toml", cwd=repo)
    git("commit", "-q", "-m", "index", cwd=repo)
    (repo / "pyproject.toml").unlink()
    assert main(["HEAD:uv.lock", "uv.lock", *TARGET]) == 2
    assert fake_pypi == []
    assert capsys.readouterr().err == (f"wheelgap: error: the pyproject.toml beside HEAD:uv.lock {INDEX_URL_REFUSAL}\n")


@needs_git
def test_diff_names_a_ref_copy_whose_tool_isnt_a_table_as_typed(fake_pypi, repo, capsys):
    (repo / "pyproject.toml").write_text("tool = 1\n", encoding="utf-8")
    git("add", "pyproject.toml", cwd=repo)
    git("commit", "-q", "-m", "tool", cwd=repo)
    (repo / "pyproject.toml").unlink()
    assert main(["HEAD:uv.lock", "uv.lock", *TARGET]) == 2
    assert fake_pypi == []
    assert (
        capsys.readouterr().err == "wheelgap: error: the pyproject.toml beside HEAD:uv.lock: [tool] must be a table\n"
    )


def test_diff_git_ref_without_git_exits_2(fake_pypi, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "nothing-here"))
    assert main(["origin/main:uv.lock", str(tmp_path), *TARGET]) == 2
    assert "origin/main:uv.lock looks like a git ref, but git isn't on PATH" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("origin/main:uv.lock", ("origin/main", "uv.lock")),
        ("HEAD~1:sub/dir/poetry.lock", ("HEAD~1", "sub/dir/poetry.lock")),
        ("uv.lock", None),
        ("HEAD:", None),
        (":uv.lock", None),
        ("HEAD:sub/", None),
        ("C:\\proj\\uv.lock", None),
        ("C:/proj/uv.lock", None),
    ],
)
def test_git_ref_input(arg, expected):
    assert git_ref_input(arg) == expected


@pytest.mark.skipif(
    sys.platform == "win32", reason="':' isn't allowed in a Windows file name (a:uv.lock is on drive A:)"
)
def test_git_ref_input_prefers_an_existing_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a:uv.lock").mkdir()
    assert git_ref_input("a:uv.lock") is None


POETRY_1X_LOCK = """\
[[package]]
name = "click"
version = "8.1.7"
description = ""
optional = false
python-versions = ">=3.7"
files = [{file = "click-8.1.7-py3-none-any.whl", hash = "sha256:00"}]

[package.dependencies]
colorama = {version = "*", markers = "platform_system == \\"Windows\\""}

[[package]]
name = "colorama"
version = "0.4.6"
description = ""
optional = false
python-versions = "*"
files = [{file = "colorama-0.4.6.tar.gz", hash = "sha256:00"}]

[metadata]
lock-version = "2.0"
python-versions = "^3.11"
content-hash = "0"
"""


@needs_git
def test_diff_git_ref_brings_the_pyproject_along(fake_pypi, tmp_path, monkeypatch, capsys):
    # A Poetry lock older than 2.1 takes its direct dependencies (here colorama, which click only needs on
    # Windows) from the pyproject.toml beside it. Without it at the ref, colorama would look like a new gap.
    git("init", "-q", cwd=tmp_path)
    (tmp_path / "poetry.lock").write_text(POETRY_1X_LOCK, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.poetry.dependencies]\npython = "^3.11"\nclick = "*"\ncolorama = "*"\n', encoding="utf-8"
    )
    git("add", "poetry.lock", "pyproject.toml", cwd=tmp_path)
    git("commit", "-q", "-m", "lock", cwd=tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(["HEAD:poetry.lock", "poetry.lock", *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


@needs_git
def test_diff_git_ref_brings_uv_toml_along(fake_pypi, tmp_path, monkeypatch, capsys):
    # uv.toml's no-build makes an sdist-only package missing on both sides; left behind, the old side would say
    # source and the new one missing, which isn't a change.
    git("init", "-q", cwd=tmp_path)
    (tmp_path / "uv.lock").write_text(
        'version = 1\nrequires-python = ">=3.11"\n\n[[package]]\nname = "puresdist"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.pythonhosted.org/packages/puresdist-1.0.tar.gz", hash = "sha256:00" }\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.toml").write_text("no-build = true\n", encoding="utf-8")
    git("add", "uv.lock", "uv.toml", cwd=tmp_path)
    git("commit", "-q", "-m", "lock", cwd=tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(["HEAD:uv.lock", "uv.lock", *TARGET]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_reports_origins_only_for_worsened_targets():
    targets = make_targets("3.13", ["linux-x86_64", "win-amd64"])
    linux, windows = targets
    was = merge([Result("transitive", "1.0", {linux: Status.WHEEL, windows: Status.WHEEL})], targets)
    now = merge(
        [
            Result(
                "transitive",
                "1.1",
                {linux: Status.SOURCE, windows: Status.WHEEL},
                direct={linux: ("parent",), windows: ("another-parent",)},
            )
        ],
        targets,
    )
    report = compare(was, now, targets)
    assert report.lines[0] == "transitive (via parent) 1.0 → 1.1"
    assert report.worse[0]["direct"] == {"linux-x86_64": ["parent"]}
    # No hint for unchanged targets, even if they have provenance.
    assert "win-amd64" not in report.worse[0]["direct"]


def test_diff_hint_keeps_the_lockfile_spelling_and_counts_other_parents():
    (target,) = make_targets("3.13", "linux-x86_64")
    now = merge(
        [Result("NoWheels", "0.9", {target: Status.SOURCE}, direct={target: ("Parent_A", "parent-b")})],
        [target],
    )
    report = compare({}, now, [target])
    assert report.lines[0] == "NoWheels (via Parent_A +1) 0.9 (new)"
    assert report.new[0]["direct"] == {"linux-x86_64": ["Parent_A", "parent-b"]}


def test_diff_direct_package_does_not_invent_provenance():
    (target,) = make_targets("3.13", "linux-x86_64")
    report = compare(
        {},
        merge([Result("direct", "1.0", {target: Status.SOURCE})], [target]),
        [target],
    )
    assert report.lines[0] == "direct 1.0 (new)"
    assert "direct" not in report.new[0]


def test_diff_uv_lock_new_transitive_gap_names_its_direct_owner(fake_pypi, tmp_path, capsys):
    old = uv_lock(['{ name = "purewheel" }']) + UV_PUREWHEEL
    newly_depends = UV_PUREWHEEL.replace("wheels = [", 'dependencies = [{ name = "NoWheels" }]\nwheels = [', 1)
    no_wheels = (
        '[[package]]\nname = "NoWheels"\nversion = "0.9"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.pythonhosted.org/packages/nowheels-0.9.tar.gz", '
        'hash = "sha256:00", size = 1 }\n'
    )
    new = uv_lock(['{ name = "purewheel" }']) + newly_depends + no_wheels
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    (old_dir / "uv.lock").write_text(old, encoding="utf-8")
    (new_dir / "uv.lock").write_text(new, encoding="utf-8")
    assert main([str(old_dir), str(new_dir), *TARGET, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert len(report["new"]) == 1
    assert report["new"][0]["direct"] == {"linux-x86_64": ["purewheel"]}
    assert main([str(old_dir), str(new_dir), *TARGET]) == 1
    assert "NoWheels (via purewheel) 0.9 (new)" in capsys.readouterr().out


def test_diff_reads_tool_wheelgap_config_and_cli_flags_win(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, *NEW_GLIBC_PAIR)
    # Put [tool.wheelgap] beside the NEW input, including keys diff ignores (ignore, advisory, groups).
    (tmp_path / "new" / "pyproject.toml").write_text(
        "[tool.wheelgap]\n"
        'python = ["3.13"]\n'
        'targets = ["linux-x86_64"]\n'
        'distro = "rhel-8"\n'
        'ignore = ["somepkg"]\n'
        'advisory = ["win-arm64"]\n'
        'groups = ["dev"]\n',
        encoding="utf-8",
    )
    # Config targets + distro (rhel-8 = glibc 2.28) apply with no -p / -t / --distro flags.
    assert main([old, new]) == 1
    assert capsys.readouterr().out.splitlines() == GLIBCLAG_WORSE
    # Explicit --glibc wins over config distro.
    assert main([old, new, "--glibc", "2.36"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]
    # Explicit -t wins over config targets.
    assert main([old, new, "-t", "win-amd64"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_reads_python_version_file(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged==1.9\n")
    (tmp_path / "new" / ".python-version").write_text("3.13.2\n", encoding="utf-8")
    assert main([old, new, "-t", "linux-x86_64", "--json"]) == 1
    assert [t["python"] for t in json.loads(capsys.readouterr().out)["targets"]] == ["3.13"]
    # Explicit -p wins over .python-version.
    assert main([old, new, "-p", "3.14", "-t", "linux-x86_64", "--json"]) == 1
    assert [t["python"] for t in json.loads(capsys.readouterr().out)["targets"]] == ["3.14"]


def test_diff_reads_uv_required_environments_as_default_targets(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "ranged==1.5\n", "ranged==1.9\n")
    (tmp_path / "new" / "pyproject.toml").write_text(
        "[tool.uv]\nrequired-environments = [\"sys_platform == 'win32' and platform_machine == 'AMD64'\"]\n",
        encoding="utf-8",
    )
    assert main([old, new, "-p", "3.13", "--json"]) == 1
    out, err = capsys.readouterr()
    assert [t["platform"] for t in json.loads(out)["targets"]] == ["win-amd64"]
    assert "[tool.uv] required-environments" in err


@pytest.mark.parametrize(
    "config, flags, expected",
    [
        ('python = ["3.13"]\ntargets = ["linux-aarch64"]', [], [("3.13", "linux-aarch64")]),
        ('python = ["3.13"]\ntargets = ["linux-aarch64"]', ["-t", "win-amd64"], [("3.13", "win-amd64")]),
        ('python = ["3.13"]\ntargets = ["linux-aarch64"]', ["-p", "3.14"], [("3.14", "linux-aarch64")]),
    ],
)
def test_diff_uses_new_project_defaults(fake_pypi, tmp_path, capsys, config, flags, expected):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\n")
    (tmp_path / "new" / "pyproject.toml").write_text("[tool.wheelgap]\n" + config, encoding="utf-8")
    # OLD's project settings are never read: only NEW's.
    (tmp_path / "old" / "pyproject.toml").write_text('[tool.wheelgap]\npython = ["3.12"]', encoding="utf-8")
    assert main([old, new, *flags, "--json"]) == 0
    targets = json.loads(capsys.readouterr().out)["targets"]
    assert [(t["python"], t["platform"]) for t in targets] == expected


def test_diff_config_python_wins_over_python_version_file(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\n")
    (tmp_path / "new" / ".python-version").write_text("3.12\n", encoding="utf-8")
    (tmp_path / "new" / "pyproject.toml").write_text('[tool.wheelgap]\npython = ["3.13"]\n', encoding="utf-8")
    assert main([old, new, "-t", "win-amd64", "--json"]) == 0
    assert [t["python"] for t in json.loads(capsys.readouterr().out)["targets"]] == ["3.13"]


def test_diff_rejects_malformed_project_config(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, "purewheel==3.1\n", "purewheel==3.1\n")
    (tmp_path / "new" / "pyproject.toml").write_text("[tool.wheelgap]\ntargets = 12", encoding="utf-8")
    assert main([old, new, *TARGET, "--json"]) == 2
    out, err = capsys.readouterr()
    assert "targets must be a list of strings" in err
    assert json.loads(out)["error"]["type"] == "SourceError"


@pytest.mark.parametrize(
    "config, flags, pair, expected_code",
    [
        ('glibc = "2.28"', [], NEW_GLIBC_PAIR, 1),
        ('glibc = "2.28"', ["--glibc", "2.36"], NEW_GLIBC_PAIR, 0),
        ('glibc = "2.36"', ["--distro", "rhel-8"], NEW_GLIBC_PAIR, 1),
        ('distro = "rhel-8"', ["--glibc", "2.36"], NEW_GLIBC_PAIR, 0),
        ('musl = "1.1"', ["-t", "musl-x86_64"], ("musllag==1.0\n", "musllag==1.1\n"), 1),
        ('macos = "13.0"', ["-t", "macos-arm64"], ("maclag==1.0\n", "maclag==1.1\n"), 1),
        ('macos = "13.0"', ["-t", "macos-arm64", "--macos", "14.0"], ("maclag==1.0\n", "maclag==1.1\n"), 0),
    ],
)
def test_diff_project_platform_floors(fake_pypi, tmp_path, capsys, config, flags, pair, expected_code):
    old, new = write_pair(tmp_path, *pair)
    (tmp_path / "new" / "pyproject.toml").write_text("[tool.wheelgap]\n" + config, encoding="utf-8")
    assert main([old, new, *TARGET, *flags]) == expected_code


# Each new release's only mobile wheel needs iOS 13.0 / Android API level 24 (the defaults); the old one's needs less.
MOBILE_LAG = {
    "ioslag": {
        "1.0": ["ioslag-1.0-cp313-cp313-ios_12_0_arm64_iphoneos.whl"],
        "1.1": ["ioslag-1.1-cp313-cp313-ios_13_0_arm64_iphoneos.whl"],
    },
    "androidlag": {
        "1.0": ["androidlag-1.0-cp313-cp313-android_21_arm64_v8a.whl"],
        "1.1": ["androidlag-1.1-cp313-cp313-android_24_arm64_v8a.whl"],
    },
}


@pytest.mark.parametrize(
    "config, name, platform, expected_code",
    [
        ("", "ioslag", "ios-arm64", 0),
        ('ios = "12.0"', "ioslag", "ios-arm64", 1),
        ("", "androidlag", "android-arm64", 0),
        ("android-api = 21", "androidlag", "android-arm64", 1),
    ],
)
def test_diff_project_mobile_floors(fake_pypi, tmp_path, capsys, monkeypatch, config, name, platform, expected_code):
    for package, releases in MOBILE_LAG.items():
        monkeypatch.setitem(FAKE_INDEX, package, releases)
    old, new = write_pair(tmp_path, f"{name}==1.0\n", f"{name}==1.1\n")
    (tmp_path / "new" / "pyproject.toml").write_text("[tool.wheelgap]\n" + config, encoding="utf-8")
    assert main([old, new, "-p", "3.13", "-t", platform]) == expected_code


@pytest.mark.parametrize(
    "config, flags, name, platform",
    [
        ('ios = "12.0"', ["--ios", "13.0"], "ioslag", "ios-arm64"),
        ("android-api = 21", ["--android-api", "24"], "androidlag", "android-arm64"),
    ],
)
def test_diff_mobile_flags_win_over_config(fake_pypi, tmp_path, capsys, monkeypatch, config, flags, name, platform):
    # As in the main command, --ios / --android-api beat [tool.wheelgap]: the newer floor admits both releases.
    for package, releases in MOBILE_LAG.items():
        monkeypatch.setitem(FAKE_INDEX, package, releases)
    old, new = write_pair(tmp_path, f"{name}==1.0\n", f"{name}==1.1\n")
    (tmp_path / "new" / "pyproject.toml").write_text("[tool.wheelgap]\n" + config, encoding="utf-8")
    assert main([old, new, "-p", "3.13", "-t", platform, *flags]) == 0


@needs_git
def test_diff_git_ref_uses_committed_python_and_working_tree_targets(fake_pypi, repo, capsys):
    config = repo / "pyproject.toml"
    config.write_text('[tool.wheelgap]\npython = ["3.12"]\ntargets = ["linux-x86_64"]', encoding="utf-8")
    git("add", "pyproject.toml", cwd=repo)
    git("commit", "-q", "-m", "old config", cwd=repo)
    config.write_text('[tool.wheelgap]\npython = ["3.13"]\ntargets = ["win-arm64"]', encoding="utf-8")
    assert main(["HEAD:uv.lock", "HEAD:uv.lock", "--json"]) == 0
    assert [(t["python"], t["platform"]) for t in json.loads(capsys.readouterr().out)["targets"]] == [
        ("3.12", "win-arm64")
    ]


@needs_git
def test_diff_git_ref_config_when_lockfile_is_absent_from_working_tree(fake_pypi, repo, capsys):
    folder = repo / "project"
    folder.mkdir()
    (folder / "uv.lock").write_text(UV_OLD, encoding="utf-8")
    (folder / ".python-version").write_text("3.14\n", encoding="utf-8")
    git("add", "project/uv.lock", "project/.python-version", cwd=repo)
    git("commit", "-q", "-m", "nested lock", cwd=repo)
    (folder / "uv.lock").unlink()
    (folder / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython = ["3.13"]\ntargets = ["win-arm64"]\nignore = ["purewheel"]', encoding="utf-8"
    )
    assert main(["HEAD:project/uv.lock", "HEAD:project/uv.lock", "--json"]) == 0
    assert [(t["python"], t["platform"]) for t in json.loads(capsys.readouterr().out)["targets"]] == [
        ("3.14", "win-arm64")
    ]


@pytest.mark.parametrize("side", ["old", "new"])
def test_diff_pyproject_non_table_tool_exits_with_source_error(capsys, tmp_path, fake_pypi, side):
    old, new = write_pair(tmp_path, "idna==3.10\n", "idna==3.10\n")
    (tmp_path / side / "pyproject.toml").write_text("tool = 1\n", encoding="utf-8")

    assert main([old, new, "-p", "3.13", "-t", "linux-x86_64"]) == 2
    err = capsys.readouterr().err
    assert "[tool] must be a table" in err
    assert "AttributeError" not in err
    assert fake_pypi == []


def test_diff_refuses_a_non_table_tool_wheelgap_beside_the_old_side(capsys, tmp_path, fake_pypi):
    # The NEW side's file goes through load_config(); the OLD side's was read for index-url only and skipped quietly.
    old, new = write_pair(tmp_path, "idna==3.10\n", "idna==3.10\n")
    (tmp_path / "old" / "pyproject.toml").write_text("[tool]\nwheelgap = 1\n", encoding="utf-8")

    assert main([old, new, "-p", "3.13", "-t", "linux-x86_64"]) == 2
    assert capsys.readouterr().err == (
        f"wheelgap: error: the pyproject.toml beside {old}: [tool.wheelgap] must be a table\n"
    )
    assert fake_pypi == []


MIRROR = "https://mirrors.example/pypi/simple"


def moved_lock(registry, requires=">=3.14", wheel="fastlib-2.0.0-cp314-cp314-manylinux_2_17_x86_64.whl"):
    """A uv.lock shaped like jumpserver/jumpserver#17168's (#807): locked for Python 3.14 and newer, so it keeps only
    the wheels that range can use, with its one package from `registry`."""
    return (
        f'version = 1\nrevision = 3\nrequires-python = "{requires}"\n\n'
        '[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { editable = "." }\n'
        'dependencies = [\n    { name = "fastlib" },\n]\n\n'
        f'[[package]]\nname = "fastlib"\nversion = "2.0.0"\nsource = {{ registry = "{registry}" }}\n'
        'sdist = { url = "https://files.example/fastlib-2.0.0.tar.gz", hash = "sha256:00", size = 1 }\n'
        f'wheels = [\n    {{ url = "https://files.example/{wheel}", hash = "sha256:01", size = 1 }},\n]\n'
    )


def write_locks(tmp_path, old, new):
    for side, text in (("old", old), ("new", new)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "uv.lock").write_text(text, encoding="utf-8")
    return str(tmp_path / "old"), str(tmp_path / "new")


def test_diff_skips_a_python_the_lock_leaves_out_after_a_move_to_a_mirror(fake_pypi, tmp_path, capsys):
    # On 3.13 the PyPI side is looked up again and finds fastlib's cp313 wheel, while the mirror side can't be, so it
    # keeps the lock's cp314 wheel only and would look like a lost wheel. Neither lock is made for 3.13: not compared.
    old, new = write_locks(tmp_path, moved_lock("https://pypi.org/simple"), moved_lock(MIRROR))
    assert main([old, new, "-p", "3.13", "-p", "3.14", "-t", "linux-x86_64"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse on the compared targets."]
    assert "this change drops" not in err
    assert (
        "wheelgap: note: didn't compare 3.13 linux-x86_64: both lockfiles are locked for Python >=3.14, which leaves "
        "out Python 3.13. A lock isn't made for a Python outside its requires-python"
    ) in err
    assert main([old, new, "-p", "3.13", "-p", "3.14", "-t", "linux-x86_64", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["worse"] == [] and data["new"] == [] and data["summary"] == {"worse": 0, "new": 0}
    assert data["not_compared"] == [
        {
            "target": "3.13 linux-x86_64",
            "sides": ["old", "new"],
            "python": "3.13",
            "reason": "both lockfiles are locked for Python >=3.14, which leaves out Python 3.13",
        }
    ]
    assert [t["label"] for t in data["targets"]] == ["3.13 linux-x86_64", "3.14 linux-x86_64"]


def test_diff_still_compares_the_pythons_both_locks_are_made_for(fake_pypi, tmp_path, capsys):
    old = moved_lock("https://pypi.org/simple")
    new = moved_lock(MIRROR, wheel="fastlib-2.0.0-cp315-cp315-manylinux_2_17_x86_64.whl")
    old, new = write_locks(tmp_path, old, new)
    assert main([old, new, "-p", "3.13", "-p", "3.14", "-t", "linux-x86_64", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["worse"] == [
        {
            "name": "fastlib",
            "old_versions": ["2.0.0"],
            "new_versions": ["2.0.0"],
            "targets": {"3.14 linux-x86_64": {"old_status": "wheel", "new_status": "source"}},
            "file": "uv.lock",
            "line": 14,
        }
    ]
    assert [e["target"] for e in data["not_compared"]] == ["3.13 linux-x86_64"]


def test_diff_says_the_change_dropped_a_python_only_the_new_lock_leaves_out(fake_pypi, tmp_path, capsys):
    # The bump stopped the lock serving 3.13 (uv sync there now fails): still a note, not exit 1, but said as the
    # change's doing, apart from a Python both locks leave out (3.11), and the last line doesn't claim the whole run.
    old = moved_lock("https://pypi.org/simple", ">=3.12", "fastlib-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl")
    old, new = write_locks(tmp_path, old, moved_lock(MIRROR))
    argv = [old, new, "-p", "3.11", "-p", "3.13", "-p", "3.14", "-t", "linux-x86_64"]
    assert main(argv) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse on the compared targets."]
    notes = [line for line in err.splitlines() if "compare" in line]
    assert notes == [
        "wheelgap: note: this change drops Python 3.13 support: the new lockfile no longer supports Python 3.13 "
        "(old: >=3.12, new: >=3.14), so installing the new lock there now fails (uv sync refuses a lock on a Python "
        "outside its requires-python). Not compared: 3.13 linux-x86_64; the drop doesn't count as worse",
        "wheelgap: note: didn't compare 3.11 linux-x86_64: the old lockfile is locked for Python >=3.12 and the new "
        "lockfile is locked for Python >=3.14, which leaves out Python 3.11. A lock isn't made for a Python outside "
        "its requires-python (it may lack the wheels that Python needs, and packages from other indexes can't be "
        "looked up again), so nothing there counts as worse",
    ]
    assert main([*argv, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["not_compared"][1] == {
        "target": "3.13 linux-x86_64",
        "sides": ["new"],
        "python": "3.13",
        "reason": "the new lockfile no longer supports Python 3.13 (old: >=3.12, new: >=3.14)",
    }
    assert main([old, new, "-p", "3.13", "-t", "linux-x86_64"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing was compared."]


def test_diff_says_a_widened_range_hides_the_new_locks_gaps(fake_pypi, tmp_path, capsys):
    new = moved_lock("https://pypi.org/simple", ">=3.12", "fastlib-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl")
    old = moved_lock("https://pypi.org/simple", ">=3.14", "fastlib-2.0.0-cp313-cp313-manylinux_2_17_x86_64.whl")
    old, new = write_locks(tmp_path, old, new)
    assert main([old, new, "-p", "3.13", "-p", "3.14", "-t", "linux-x86_64", "--json"]) == 0
    out, err = capsys.readouterr()
    assert [(e["target"], e["sides"]) for e in json.loads(out)["not_compared"]] == [("3.13 linux-x86_64", ["old"])]
    assert "this change drops" not in err
    assert err.rstrip().endswith(
        "where only the old lockfile leaves a Python out, the new one's gaps there aren't shown"
    )


def test_diff_names_each_sides_range_when_they_differ(fake_pypi, tmp_path, capsys):
    old, new = write_locks(tmp_path, moved_lock("https://pypi.org/simple", ">=3.14"), moved_lock(MIRROR, ">=3.14.1"))
    assert main([old, new, "-p", "3.13", "-t", "linux-x86_64", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)["not_compared"]
    assert entry["reason"] == (
        "the old lockfile is locked for Python >=3.14 and the new lockfile is locked for Python >=3.14.1, "
        "which leaves out Python 3.13"
    )


def pdm_locks(fixtures, tmp_path, old_python="==3.13.*", new_python="==3.13.*"):
    """Two copies of what `pdm lock --platform linux --python "==3.13.*"` writes, with their targets' Pythons set."""
    text = (fixtures / "pdmtargets" / "pdm.lock").read_text(encoding="utf-8")
    paths = []
    for side, python in (("old", old_python), ("new", new_python)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "pdm.lock").write_text(text.replace('"==3.13.*"', f'"{python}"'), encoding="utf-8")
        paths.append(str(tmp_path / side / "pdm.lock"))
    return paths


def test_diff_narrows_the_default_targets_to_the_pdm_lock_targets(fake_pypi, fixtures, tmp_path, capsys):
    # Both locks are for Linux x86_64 only: the other default platforms used to be refused, as the main command
    # refuses a target outside them, though neither lock is made for them.
    old, new = pdm_locks(fixtures, tmp_path)
    assert main([old, new, "-p", "3.13"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse."]
    assert "pdm.lock is locked for `pdm lock` targets only, which leave out linux-aarch64, macos-arm64, " in err
    assert fake_pypi == []


def test_diff_leaves_out_a_python_the_new_pdm_lock_targets_drop(fake_pypi, fixtures, tmp_path, capsys):
    # The new lock's targets no longer take 3.12, so `pdm install` there fails: as for a uv.lock's requires-python,
    # a note and not_compared, not exit 2 from the check refusing 3.12.
    old, new = pdm_locks(fixtures, tmp_path, old_python=">=3.12")
    argv = [old, new, "-p", "3.12", "-p", "3.13", "-t", "linux-x86_64"]
    assert main(argv) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse on the compared targets."]
    assert (
        "wheelgap: note: this change drops Python 3.12 support: the new lockfile's `pdm lock` targets no longer take "
        "Python 3.12 (old: >=3.12, new: ==3.13.*), so installing the new lock there now fails (pdm install refuses a "
        "lock none of whose targets take the Python). Not compared: 3.12 linux-x86_64; the drop doesn't count as worse"
    ) in err
    assert main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["not_compared"] == [
        {
            "target": "3.12 linux-x86_64",
            "sides": ["new"],
            "python": "3.12",
            "reason": "the new lockfile's `pdm lock` targets no longer take Python 3.12 (old: >=3.12, new: ==3.13.*)",
        }
    ]
    # A Python both leave out is said as such; the main command still refuses either lock there.
    assert main([new, new, "-p", "3.12", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    err = capsys.readouterr().err
    assert "the old lockfile's `pdm lock` targets are for Python ==3.13.* and the new lockfile's" in err


def test_diff_dropped_python_names_the_other_kind_of_lock_range(fake_pypi, fixtures, tmp_path, capsys):
    # A move between a uv.lock and a pdm.lock: the reason names the old side's own range, not "any".
    pdm = (fixtures / "pdmtargets" / "pdm.lock").read_text(encoding="utf-8")
    for side, name, text in (
        ("uv-old", "uv.lock", moved_lock("https://pypi.org/simple", ">=3.12")),
        ("pdm", "pdm.lock", pdm),
    ):
        (tmp_path / side).mkdir()
        (tmp_path / side / name).write_text(text, encoding="utf-8")
    uv_old, pdm_new = str(tmp_path / "uv-old" / "uv.lock"), str(tmp_path / "pdm" / "pdm.lock")
    assert main([uv_old, pdm_new, "-p", "3.12", "-p", "3.13", "-t", "linux-x86_64", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)["not_compared"]
    assert entry["reason"] == (
        "the new lockfile's `pdm lock` targets no longer take Python 3.12 (old: >=3.12, new: ==3.13.*)"
    )
    # And the other way: a pdm.lock replaced by a uv.lock locked for >=3.14.
    (tmp_path / "uv-new").mkdir()
    (tmp_path / "uv-new" / "uv.lock").write_text(moved_lock("https://pypi.org/simple"), encoding="utf-8")
    assert main([pdm_new, str(tmp_path / "uv-new" / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)["not_compared"]
    assert entry["reason"] == "the new lockfile no longer supports Python 3.13 (old: ==3.13.*, new: >=3.14)"


# #808, shaped like p-e-w/heretic#411: torch 2.9.1 → 2.13.0 swaps the CUDA 12 packages for CUDA 13 ones. Neither torch
# has a musl wheel or an sdist, so the lock couldn't be installed on musl-x86_64 before the bump either, and the 16
# renamed packages behind it (none with a musl wheel) aren't the bump's regression there.
LINUX_X86 = "platform_machine == 'x86_64' and sys_platform == 'linux'"
CU12 = [
    f"nvidia-{name}-cu12"
    for name in (
        "cublas cuda-cupti cuda-nvrtc cuda-runtime cudnn cufft cufile curand cusolver cusparse cusparselt nccl "
        "nvjitlink nvshmem nvtx"
    ).split()
]
# torch 2.13.0 needs some directly, and most through cuda-toolkit's extras (a pure wheel, so no gap of its own).
CU13_DIRECT = [
    "cuda-bindings",
    "nvidia-cudnn-cu13",
    "nvidia-cusparselt-cu13",
    "nvidia-nccl-cu13",
    "nvidia-nvshmem-cu13",
]
CU13_TOOLKIT = [
    f"nvidia-{name}"
    for name in "cublas cuda-cupti cuda-nvrtc cuda-runtime cufft cufile curand cusolver cusparse nvjitlink nvtx".split()
]
TORCH_WHEELS = ("cp313-cp313-manylinux_2_28_x86_64", "cp313-cp313-win_amd64")
TORCH_MUSL_WHEELS = (*TORCH_WHEELS, "cp313-cp313-musllinux_1_2_x86_64")


def uv_package(name, version, tags=("py3-none-any",), deps=(), sdist=False, extras=None):
    """A registry package of a uv.lock, with a wheel per tag (and an sdist if asked)."""
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
    if deps:
        text += "dependencies = [\n" + "".join(f"    {d},\n" for d in deps) + "]\n"
    if sdist:
        url = f"https://files.pythonhosted.org/packages/{name}-{version}.tar.gz"
        text += f'sdist = {{ url = "{url}", hash = "sha256:00", size = 1 }}\n'
    wheel = name.replace("-", "_")
    text += "wheels = [\n"
    text += "".join(
        f'    {{ url = "https://files.pythonhosted.org/packages/{wheel}-{version}-{tag}.whl", hash = "sha256:00", '
        "size = 1 },\n"
        for tag in tags
    )
    text += "]\n"
    if extras:
        text += "\n[package.optional-dependencies]\n"
        for extra, names in extras.items():
            text += f"{extra} = [\n" + "".join(f'    {{ name = "{n}" }},\n' for n in names) + "]\n"
    return text + "\n"


def nvidia(name, version="1.0"):
    return uv_package(name, version, ("py3-none-manylinux_2_27_x86_64",))


def torch_lock(cuda, torch_tags=TORCH_WHEELS, direct=()):
    """demo → torch → the CUDA packages (`cuda` 12 or 13); `direct` are also the project's own dependencies."""
    if cuda == 12:
        version, names = "2.9.1", CU12
        deps = [f'{{ name = "{n}", marker = "{LINUX_X86}" }}' for n in CU12]
        rest = "".join(nvidia(n) for n in CU12)
    else:
        version, names = "2.13.0", [*CU13_DIRECT, *CU13_TOOLKIT]
        deps = [f'{{ name = "{n}", marker = "sys_platform == \'linux\'" }}' for n in CU13_DIRECT]
        extras = ", ".join(f'"{n.removeprefix("nvidia-")}"' for n in CU13_TOOLKIT)
        deps.append(f'{{ name = "cuda-toolkit", extra = [{extras}], marker = "sys_platform == \'linux\'" }}')
        toolkit = {n.removeprefix("nvidia-"): [n] for n in CU13_TOOLKIT}
        rest = uv_package("cuda-toolkit", "13.0.2", extras=toolkit) + "".join(nvidia(n, "13.0") for n in names)
    deps.append('{ name = "purewheel" }')
    torch = uv_package("torch", version, torch_tags, deps)
    project = uv_lock(['{ name = "torch" }', *(f'{{ name = "{n}" }}' for n in direct)])
    assert set(direct) <= set(names)
    return project + torch + UV_PUREWHEEL + rest


def torch_pair(tmp_path, old, new):
    for side, text in (("old", old), ("new", new)):
        (tmp_path / side).mkdir()
        (tmp_path / side / "uv.lock").write_text(text, encoding="utf-8")
    return str(tmp_path / "old"), str(tmp_path / "new")


MUSL_AND_LINUX = ["-p", "3.13", "-t", "linux-x86_64", "-t", "musl-x86_64"]
VERDICT = (
    "Every install on musl-x86_64 that needs these packages already needed torch, which has no wheel or sdist there in "
    "either lockfile, so it couldn't be installed there before this change either."
)


def test_diff_doesnt_count_renamed_packages_behind_an_already_missing_package(fake_pypi, tmp_path, capsys):
    old, new = torch_pair(tmp_path, torch_lock(12), torch_lock(13))
    assert main([old, new, *MUSL_AND_LINUX]) == 0
    out = capsys.readouterr().out.splitlines()
    assert fake_pypi == []  # every answer is the locks' own files
    assert out[0] == "Not counted, behind a package that already had no wheel or sdist on the target:"
    assert out[1:5] == [
        "cuda-bindings (via torch) 13.0 (new)",
        "  musl-x86_64: ✗ missing, behind torch, which already had no wheel or sdist on musl-x86_64",
        "nvidia-cudnn-cu13 (via torch) 13.0 (new)",
        "  musl-x86_64: ✗ missing, behind torch, which already had no wheel or sdist on musl-x86_64",
    ]
    assert len(out) == 1 + 2 * 16 + 2
    assert out[-2:] == [
        VERDICT,
        "Nothing got worse.",
    ]

    assert main([old, new, *MUSL_AND_LINUX, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["new"] == [] and report["worse"] == []
    assert report["summary"] == {"worse": 0, "new": 0}
    assert sorted(entry["name"] for entry in report["not_counted"]) == sorted([*CU13_DIRECT, *CU13_TOOLKIT])
    assert report["not_counted"][0] == {
        "name": "cuda-bindings",
        "change": "new",
        "versions": ["13.0"],
        "targets": {"musl-x86_64": {"status": "missing", "behind": ["torch"]}},
        "direct": {"musl-x86_64": ["torch"]},
    }
    assert report["blocked_targets"] == [
        {
            "target": "musl-x86_64",
            "blockers": ["torch"],
            "reason": VERDICT[0].lower() + VERDICT[1:-1],
        }
    ]


def test_diff_counts_a_package_behind_a_missing_package_that_is_also_a_direct_dependency(fake_pypi, tmp_path, capsys):
    # The project needs nvidia-nccl-cu13 itself too: that path avoids torch, so its gap is the bump's.
    old, new = torch_pair(tmp_path, torch_lock(12), torch_lock(13, direct=["nvidia-nccl-cu13"]))
    assert main([old, new, *MUSL_AND_LINUX, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["targets"]) for entry in report["new"]] == [
        ("nvidia-nccl-cu13", {"musl-x86_64": {"status": "missing"}})
    ]
    assert len(report["not_counted"]) == 15
    assert "nvidia-nccl-cu13" not in {entry["name"] for entry in report["not_counted"]}
    assert main([old, new, *MUSL_AND_LINUX]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["nvidia-nccl-cu13 13.0 (new)", "  musl-x86_64: ✗ missing"]
    assert out[-1] == "1 new package has gaps."


@pytest.mark.parametrize(
    ("old_tags", "new_tags", "worse"),
    [
        (TORCH_WHEELS, TORCH_MUSL_WHEELS, []),  # the bump gives torch a musl wheel: what it now needs is the bump's
        (TORCH_MUSL_WHEELS, TORCH_WHEELS, ["torch"]),  # torch loses it: it's worse, and isn't a blocker
    ],
)
def test_diff_counts_packages_behind_a_package_missing_on_one_side_only(
    fake_pypi, tmp_path, capsys, old_tags, new_tags, worse
):
    old, new = torch_pair(tmp_path, torch_lock(12, old_tags), torch_lock(13, new_tags))
    assert main([old, new, *MUSL_AND_LINUX, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in report["worse"]] == worse
    assert sorted(entry["name"] for entry in report["new"]) == sorted([*CU13_DIRECT, *CU13_TOOLKIT])
    assert report["not_counted"] == [] and report["blocked_targets"] == []


def test_diff_behind_a_missing_package_excuses_only_a_gap_the_package_didnt_have(fake_pypi, tmp_path, capsys):
    # Behind torch: nvtxlib loses its musl wheel (a new gap: not counted), while srclib goes from building from
    # source to missing (it had a gap already, and now has a worse one: still counted).
    def lock(nvtx_tags, src_sdist):
        deps = [f'{{ name = "{n}", marker = "{LINUX_X86}" }}' for n in ("nvtxlib", "srclib")]
        return (
            uv_lock(['{ name = "torch" }'])
            + uv_package("torch", "2.9.1", TORCH_WHEELS, deps)
            + uv_package("nvtxlib", "1.0", nvtx_tags)
            + uv_package("srclib", "1.0", ("py3-none-manylinux_2_27_x86_64",), sdist=src_sdist)
        )

    linux = ("py3-none-manylinux_2_27_x86_64",)
    old, new = torch_pair(
        tmp_path, lock((*linux, "py3-none-musllinux_1_2_x86_64"), src_sdist=True), lock(linux, src_sdist=False)
    )
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [(e["name"], e["targets"]) for e in report["worse"]] == [
        ("srclib", {"musl-x86_64": {"old_status": "source", "new_status": "missing"}})
    ]
    assert report["not_counted"] == [
        {
            "name": "nvtxlib",
            "change": "worse",
            "old_versions": ["1.0"],
            "new_versions": ["1.0"],
            "targets": {"musl-x86_64": {"old_status": "wheel", "new_status": "missing", "behind": ["torch"]}},
            "direct": {"musl-x86_64": ["torch"]},
        }
    ]
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "srclib (via torch) 1.0",
        "  musl-x86_64: ● source → ✗ missing",
        "Not counted, behind a package that already had no wheel or sdist on the target:",
        "nvtxlib (via torch) 1.0",
        "  musl-x86_64: ✓ → ✗ missing, behind torch, which already had no wheel or sdist on musl-x86_64",
        VERDICT,
        "1 package got worse.",
    ]


def test_diff_of_flat_requirements_counts_a_gap_next_to_a_missing_package(fake_pypi, tmp_path, capsys):
    # No dependency graph: wheelgap can't tell what needs what, so a new gap counts as it always has, even though
    # cp314only (no 3.13 wheel, no sdist) already made the file uninstallable on 3.13.
    old, new = write_pair(tmp_path, "cp314only==1.0\n", "cp314only==1.0\nNoWheels==0.9\n")
    assert main([old, new, *TARGET]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "NoWheels 0.9 (new)",
        "  linux-x86_64: ● source",
        "1 new package has gaps.",
    ]
    assert main([old, new, *TARGET, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in report["new"]] == ["NoWheels"]
    assert report["not_counted"] == [] and report["blocked_targets"] == []


def poetry1_lock(dep):
    """A Poetry 1.x lock: torch (no musl wheel, no sdist) needs `dep` (no musl wheel either)."""

    def package(name, files, deps=()):
        text = f'[[package]]\nname = "{name}"\nversion = "1.0"\ndescription = ""\noptional = false\n'
        text += 'python-versions = ">=3.9"\nfiles = [\n'
        text += "".join(f'    {{file = "{f}", hash = "sha256:00"}},\n' for f in files) + "]\n\n"
        if deps:
            text += "[package.dependencies]\n" + "".join(f'{d} = "*"\n' for d in deps) + "\n"
        return text

    return (
        package("torch", ["torch-1.0-cp313-cp313-manylinux_2_28_x86_64.whl"], [dep])
        + package(dep, [f"{dep}-1.0-py3-none-manylinux_2_27_x86_64.whl"])
        + '[metadata]\nlock-version = "1.1"\npython-versions = ">=3.9"\ncontent-hash = "00"\n'
    )


def test_diff_counts_a_renamed_package_behind_a_missing_package_in_a_poetry_1_lock(fake_pypi, tmp_path, capsys):
    # The project's own dependencies come from the pyproject.toml beside a Poetry 1.x lock, which can leave some out,
    # so its graph isn't trusted to show that only torch needs a package: the renamed one counts, as before.
    for side, dep in (("old", "nvlib-cu12"), ("new", "nvlib-cu13")):
        (tmp_path / side).mkdir()
        (tmp_path / side / "poetry.lock").write_text(poetry1_lock(dep), encoding="utf-8")
        (tmp_path / side / "pyproject.toml").write_text(
            '[tool.poetry.dependencies]\npython = "^3.9"\ntorch = "*"\n', encoding="utf-8"
        )
    assert main([str(tmp_path / "old"), str(tmp_path / "new"), "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in report["new"]] == ["nvlib-cu13"]
    assert report["not_counted"] == []


# Small locks for the rule's edges: torch has no musl wheel or sdist on either side; ylib (new) has no musl wheel.
TORCH = '{ name = "torch" }'
YLIB = '{ name = "ylib" }'
NO_MUSL_YLIB = ("py3-none-manylinux_2_27_x86_64",)


def project(deps=(), extras=None, groups=None, manifest=""):
    """A uv.lock's head and its project (demo), with optional-dependencies `extras` and dev-dependencies `groups`."""
    text = UV_HEAD + manifest + '[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { editable = "." }\n'
    text += "dependencies = [\n" + "".join(f"    {d},\n" for d in deps) + "]\n"
    for table, entries in (("optional-dependencies", extras), ("dev-dependencies", groups)):
        if entries:
            text += f"\n[package.{table}]\n"
            text += "".join(f"{k} = [\n" + "".join(f"    {d},\n" for d in v) + "]\n" for k, v in entries.items())
    return text + "\n"


def torch(version, deps=(), tags=TORCH_WHEELS):
    return uv_package("torch", version, tags, deps)


YLIB_PACKAGE = uv_package("ylib", "1.0", NO_MUSL_YLIB)
MEMBERS = '[manifest]\nmembers = ["demo", "member-b"]\n\n'


def member_b(deps):
    return (
        '[[package]]\nname = "member-b"\nversion = "0.1.0"\nsource = { editable = "libs/b" }\n'
        "dependencies = [\n" + "".join(f"    {d},\n" for d in deps) + "]\n\n"
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # torch was only in an optional extra: `uv sync` worked on musl before, and the change makes torch required.
        (
            project(extras={"gpu": [TORCH]}) + torch("2.9.1"),
            project([TORCH], extras={"gpu": [TORCH]}) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE,
        ),
        # Only in a dependency group that isn't a default one.
        (project(groups={"gpu": [TORCH]}) + torch("2.9.1"), project([TORCH]) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE),
        # Only in the default `dev` group: `uv sync --no-dev` worked, and now needs torch and ylib.
        (project(groups={"dev": [TORCH]}) + torch("2.9.1"), project([TORCH]) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE),
        # Only in a workspace member other than the project.
        (
            project(manifest=MEMBERS) + member_b([TORCH]) + torch("2.9.1"),
            project([TORCH], manifest=MEMBERS) + member_b([TORCH]) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE,
        ),
        # A workspace member other than the project needs torch too: `uv sync --package member-b` isn't worked out.
        (
            project([TORCH], manifest=MEMBERS) + member_b([TORCH]) + torch("2.9.1"),
            project([TORCH], manifest=MEMBERS) + member_b([TORCH]) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE,
        ),
        # The project needs torch both times, but a group needs ylib on its own: `--only-group lint` worked before.
        (
            project([TORCH], groups={"lint": ['{ name = "purewheel" }']}) + torch("2.9.1") + UV_PUREWHEEL,
            project([TORCH], groups={"lint": ['{ name = "purewheel" }', YLIB]})
            + torch("2.13.0", [YLIB])
            + UV_PUREWHEEL
            + YLIB_PACKAGE,
        ),
        # A group that used to need nothing missing now needs torch, and so ylib.
        (
            project([TORCH], groups={"lint": ['{ name = "purewheel" }']}) + torch("2.9.1") + UV_PUREWHEEL,
            project([TORCH], groups={"lint": ['{ name = "purewheel" }', TORCH]})
            + torch("2.13.0", [YLIB])
            + UV_PUREWHEEL
            + YLIB_PACKAGE,
        ),
    ],
    ids=["extra", "group", "dev-group", "member", "member-too", "group-path-around", "group-newly-needs-torch"],
)
def test_diff_counts_a_gap_behind_a_package_an_install_didnt_need_before(fake_pypi, tmp_path, capsys, old, new):
    old, new = torch_pair(tmp_path, old, new)
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [(entry["name"], entry["targets"]) for entry in report["new"]] == [
        ("ylib", {"musl-x86_64": {"status": "missing"}})
    ]
    assert report["not_counted"] == [] and report["blocked_targets"] == []


def excused(tmp_path, capsys, old, new, flags=("-p", "3.13", "-t", "musl-x86_64")):
    """The report for two locks whose only change should be excused."""
    old, new = torch_pair(tmp_path, old, new)
    assert main([old, new, *flags, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["new"] == [] and report["worse"] == []
    return report


def test_diff_excuses_a_gap_behind_a_missing_package_in_a_lock_without_a_project(fake_pypi, tmp_path, capsys):
    # A uv.lock with no project, only the manifest's requirements (as for a script): they're where installs start.
    def lock(deps, groups=""):
        return UV_HEAD + f'[manifest]\nrequirements = [{{ name = "torch" }}]\n{groups}\n' + torch("2.9.1", deps)

    report = excused(tmp_path, capsys, lock([]), lock([YLIB]) + YLIB_PACKAGE)
    assert [(e["name"], e["targets"]) for e in report["not_counted"]] == [
        ("ylib", {"musl-x86_64": {"status": "missing", "behind": ["torch"]}})
    ]
    # A manifest group that needs ylib itself is a path around torch.
    group = '\n[manifest.dependency-groups]\nlint = [{ name = "ylib" }]\n'
    (tmp_path / "with-group").mkdir()
    old, new = torch_pair(tmp_path / "with-group", lock([]), lock([YLIB], group) + YLIB_PACKAGE)
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    assert [e["name"] for e in json.loads(capsys.readouterr().out)["new"]] == ["ylib"]


def test_diff_excuses_a_gap_behind_an_extra_that_needed_the_missing_package_before(fake_pypi, tmp_path, capsys):
    # torch only in the gpu extra, on both sides: `uv sync --extra gpu` already failed on musl, plain `uv sync` works.
    old = project(extras={"gpu": [TORCH]}) + torch("2.9.1")
    new = project(extras={"gpu": [TORCH]}) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE
    report = excused(tmp_path, capsys, old, new)
    assert [e["name"] for e in report["not_counted"]] == ["ylib"]


@pytest.mark.parametrize("through_mid", [False, True])
def test_diff_ignores_an_edge_to_a_package_the_target_doesnt_install(fake_pypi, tmp_path, capsys, through_mid):
    # winhelper (Windows only) also needs ylib, but isn't installed on musl: torch is still the only way to ylib there,
    # whether the project needs winhelper itself or through mid.
    winhelper = '{ name = "winhelper", marker = "sys_platform == \'win32\'" }'
    if through_mid:
        deps, extra = [TORCH, '{ name = "mid" }'], uv_package("mid", "1.0", deps=[winhelper])
    else:
        deps, extra = [TORCH, winhelper], ""
    old = project(deps) + torch("2.9.1") + uv_package("winhelper", "1.0") + extra
    new = project(deps) + torch("2.13.0", [YLIB]) + uv_package("winhelper", "1.0", deps=[YLIB]) + extra
    report = excused(tmp_path, capsys, old, new + YLIB_PACKAGE)
    assert [e["name"] for e in report["not_counted"]] == ["ylib"]


def test_diff_names_the_nearest_missing_package_in_front_of_a_gap(fake_pypi, tmp_path, capsys):
    # bitsandbytes needs torch, and neither has a musl wheel: ylib is behind torch, not also bitsandbytes.
    bnb = '{ name = "bitsandbytes" }'
    old = project([TORCH, bnb]) + torch("2.9.1") + uv_package("bitsandbytes", "0.49", TORCH_WHEELS, [TORCH])
    new = project([TORCH, bnb]) + torch("2.13.0", [YLIB]) + uv_package("bitsandbytes", "0.49", TORCH_WHEELS, [TORCH])
    report = excused(tmp_path, capsys, old, new + YLIB_PACKAGE)
    assert report["not_counted"][0]["targets"]["musl-x86_64"]["behind"] == ["torch"]
    assert report["blocked_targets"][0]["blockers"] == ["torch"]


def test_diff_counts_a_gap_on_one_target_and_excuses_it_on_another(fake_pypi, tmp_path, capsys):
    # ylib has a Windows wheel only. On linux-x86_64 torch has a wheel, so ylib's gap there counts; on musl it doesn't.
    win_ylib = uv_package("ylib", "1.0", ("py3-none-win_amd64",))
    old, new = torch_pair(
        tmp_path, project([TORCH]) + torch("2.9.1"), project([TORCH]) + torch("2.13.0", [YLIB]) + win_ylib
    )
    assert main([old, new, *MUSL_AND_LINUX, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [(e["name"], e["targets"]) for e in report["new"]] == [("ylib", {"linux-x86_64": {"status": "missing"}})]
    assert [(e["name"], e["targets"]) for e in report["not_counted"]] == [
        ("ylib", {"musl-x86_64": {"status": "missing", "behind": ["torch"]}})
    ]
    assert main([old, new, *MUSL_AND_LINUX]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "ylib (via torch) 1.0 (new)",
        "  linux-x86_64: ✗ missing",
        "Not counted, behind a package that already had no wheel or sdist on the target:",
        "ylib (via torch) 1.0 (new)",
        "  musl-x86_64: ✗ missing, behind torch, which already had no wheel or sdist on musl-x86_64",
        VERDICT,
        "1 new package has gaps.",
    ]


def test_diff_counts_a_gap_behind_a_missing_package_with_a_skipped_twin(fake_pypi, tmp_path, capsys):
    # torch is two entries on musl: one with no musl wheel, always needed, and one built from git, on a marker
    # wheelgap can't decide there. The git one may well install, so torch isn't a blocker, and ylib's gap counts.
    git = '{ git = "https://github.com/e/torch?rev=abc#abc" }'
    forks = [
        """{ name = "torch", version = "2.9.1", source = { registry = "https://pypi.org/simple" } }""",
        f"""{{ name = "torch", version = "2.9.0", source = {git}, marker = "platform_release < '5'" }}""",
    ]
    git_torch = f'[[package]]\nname = "torch"\nversion = "2.9.0"\nsource = {git}\n\n'
    old = project(forks) + torch("2.9.1") + git_torch
    new = project(forks) + torch("2.9.1", [YLIB]) + git_torch + YLIB_PACKAGE
    old, new = torch_pair(tmp_path, old, new)
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [e["name"] for e in report["new"]] == ["ylib"]
    assert report["not_counted"] == []


def test_behind_missing_counts_a_package_the_graph_doesnt_explain(fake_pypi, tmp_path):
    # Defensive: if the check installs torch and ylib on musl but no path from the project reaches them, nothing says
    # which installs need ylib, so it isn't excused.
    from wheelgap.check import reachable
    from wheelgap.diff import add_skipped, behind_missing
    from wheelgap.sources import parse_uv_lock

    old, new = torch_pair(tmp_path, project() + torch("2.9.1"), project() + torch("2.13.0", [YLIB]) + YLIB_PACKAGE)
    targets = make_targets(["3.13"], ["musl-x86_64"])
    (t,) = targets
    sides = []
    for path in (old, new):
        source = parse_uv_lock(tmp_path / path / "uv.lock")
        results = [
            Result(p.name, p.version, {t: Status.MISSING}) for p in source.packages if p.name in ("torch", "ylib")
        ]
        packages = merge(results, targets)
        add_skipped(packages, source, targets)
        sides.append((packages, source))
    (before, old_source), (after, new_source) = sides
    everything = {i: None for i in range(len(new_source.packages))} | reachable(new_source, t)
    assert behind_missing(before, after, old_source, new_source, targets, {t: everything}) == {}


def test_behind_missing_does_no_walk_without_a_new_gap(fake_pypi, tmp_path, capsys, monkeypatch):
    # Nothing new to excuse: no reachability is worked out beyond the check's own, and add_skipped's is reused.
    from wheelgap import diff

    calls = []
    real = diff.reachable
    monkeypatch.setattr(
        diff, "reachable", lambda source, t, **kw: calls.append(source.uv_selection) or real(source, t, **kw)
    )
    old, new = torch_pair(tmp_path, torch_lock(12), torch_lock(12))
    assert main([old, new, *MUSL_AND_LINUX]) == 0
    capsys.readouterr()
    assert len(calls) == 4  # add_skipped: 2 sides × 2 targets
    calls.clear()
    (tmp_path / "renamed").mkdir()
    old, new = torch_pair(tmp_path / "renamed", torch_lock(12), torch_lock(13))
    assert main([old, new, *MUSL_AND_LINUX]) == 0
    # Only add_skipped's 4: the installs behind_missing checks are its own walk of the lock.
    assert calls == [None] * 4


def test_diff_counts_a_gap_behind_a_package_one_of_whose_entries_installs(fake_pypi, tmp_path, capsys):
    # The new lock needs torch 2.13.0 (no musl wheel), and 2.12.0 (with one) on a marker wheelgap can't decide on
    # musl. torch isn't missing everywhere it's installed there, so it's no blocker and ylib's gap counts.
    forks = [
        '{ name = "torch", version = "2.13.0", source = { registry = "https://pypi.org/simple" } }',
        """{ name = "torch", version = "2.12.0", source = { registry = "https://pypi.org/simple" }, """
        """marker = "platform_release < '5'" }""",
    ]
    old = project([TORCH]) + torch("2.9.1")
    new = project(forks) + torch("2.13.0", [YLIB]) + torch("2.12.0", [YLIB], TORCH_MUSL_WHEELS) + YLIB_PACKAGE
    old, new = torch_pair(tmp_path, old, new)
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [e["name"] for e in report["new"]] == ["ylib"] and report["not_counted"] == []


def test_diff_counts_a_gap_behind_a_missing_package_in_a_lock_with_conflicts(fake_pypi, tmp_path, capsys):
    # With `conflicts`, uv's markers can turn an edge off when an extra is on, so a bigger install isn't sure to need
    # what a smaller one does: which installs already failed isn't worked out, and the gap counts.
    conflicts = 'conflicts = [[{ package = "demo", extra = "cpu" }, { package = "demo", extra = "gpu" }]]\n\n'
    extras = {"cpu": ['{ name = "purewheel" }'], "gpu": ['{ name = "purewheel" }']}
    before = project([TORCH], extras=extras, manifest=conflicts) + torch("2.9.1") + UV_PUREWHEEL
    after = project([TORCH], extras=extras, manifest=conflicts) + torch("2.13.0", [YLIB]) + UV_PUREWHEEL + YLIB_PACKAGE
    old, new = torch_pair(tmp_path, before, after)
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    assert [e["name"] for e in json.loads(capsys.readouterr().out)["new"]] == ["ylib"]
    # The same locks without the conflicts: excused.
    (tmp_path / "plain").mkdir()
    report = excused(tmp_path / "plain", capsys, before.replace(conflicts, ""), after.replace(conflicts, ""))
    assert [e["name"] for e in report["not_counted"]] == ["ylib"]


def test_diff_counts_a_gap_behind_a_package_installed_before_only_on_a_marker_it_cant_decide(
    fake_pypi, tmp_path, capsys
):
    # The old project needed torch only where platform_release >= '5', which musl-x86_64 doesn't fix: it may never
    # have installed torch there, so `uv sync` may have worked, and ylib, now behind an unconditional torch, counts.
    undecided = '{ name = "torch", marker = "platform_release >= \'5\'" }'
    old, new = torch_pair(
        tmp_path, project([undecided]) + torch("2.9.1"), project([TORCH]) + torch("2.13.0", [YLIB]) + YLIB_PACKAGE
    )
    assert main([old, new, "-p", "3.13", "-t", "musl-x86_64", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [e["name"] for e in report["new"]] == ["ylib"] and report["not_counted"] == []


# #870: a pull request that only moves the project to another Python or image is compared across the move.


def interpreter_repo(tmp_path, monkeypatch, old_files: dict[str, str], new_files: dict[str, str]) -> Path:
    """A git repo whose HEAD has old_files, with new_files written over them in the working copy."""
    git("init", "-q", cwd=tmp_path)
    for name, text in old_files.items():
        (tmp_path / name).write_text(text)
    git("add", *old_files, cwd=tmp_path)
    git("commit", "-q", "-m", "old", cwd=tmp_path)
    for name, text in new_files.items():
        (tmp_path / name).write_text(text)
    monkeypatch.chdir(tmp_path)
    return tmp_path


REQS = "fastlib==2.0.0\npurewheel==3.1\n"  # fastlib has a cp313 manylinux wheel only, and an sdist


@needs_git
def test_diff_python_version_bump_is_compared_across_the_move(fake_pypi, tmp_path, monkeypatch, capsys):
    # sipyourdrink-ltd/bernstein#6855's shape: .python-version moves on, the lock doesn't change.
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.13\n"},
        {".python-version": "3.14\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "Python 3.13 → 3.14 (from .python-version):",
        "fastlib 2.0.0",
        "  linux-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]


@needs_git
def test_diff_python_version_bump_json(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.13.5\n"},
        {".python-version": "3.14\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["interpreter"] == {
        "old": {"pythons": ["3.13"], "from": ".python-version"},
        "new": {"pythons": ["3.14"], "from": ".python-version"},
    }
    assert [t["python"] for t in data["targets"]] == ["3.14"]
    assert data["worse"][0]["name"] == "fastlib"
    assert data["worse"][0]["targets"] == {"linux-x86_64": {"old_status": "wheel", "new_status": "source"}}


@needs_git
@pytest.mark.parametrize("checkout_python", [None, "3.12\n"])
def test_diff_reads_python_from_both_git_refs(fake_pypi, tmp_path, monkeypatch, capsys, checkout_python):
    repo = interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.13\n"},
        {},
    )
    git("branch", "old-python", cwd=repo)
    git("switch", "-c", "new-python", cwd=repo)
    version = repo / ".python-version"
    version.write_text("3.14\n", encoding="utf-8")
    git("add", ".python-version", cwd=repo)
    git("commit", "-qm", "new Python", cwd=repo)
    git("switch", "old-python", cwd=repo)
    args = ["old-python:requirements.txt", "new-python:requirements.txt", "--json"]
    if checkout_python is None:
        version.unlink()
        args += ["-t", "linux-x86_64"]
    else:
        version.write_text(checkout_python, encoding="utf-8")
        (repo / "pyproject.toml").write_text(
            "[tool.uv]\nrequired-environments = ["
            "\"python_version == '3.14' and sys_platform == 'linux' and platform_machine == 'x86_64'\"]\n",
            encoding="utf-8",
        )
    assert main(args) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["interpreter"] == {
        "old": {"pythons": ["3.13"], "from": ".python-version"},
        "new": {"pythons": ["3.14"], "from": ".python-version"},
    }
    assert data["worse"][0]["name"] == "fastlib"
    assert data["worse"][0]["targets"] == {"linux-x86_64": {"old_status": "wheel", "new_status": "source"}}
    if checkout_python is not None:
        assert {t["platform"] for t in data["targets"]} == {"linux-x86_64", "musl-x86_64"}


@needs_git
@pytest.mark.parametrize(
    ("table", "error"),
    [
        ('[tool.wheelgap]\npython = [""]\n', "[tool.wheelgap] python is empty"),
        ('[tool.wheelgap]\npython = ["3.x"]\n', ""),  # nor does a Python -p would refuse
    ],
)
def test_diff_git_ref_new_python_error_names_the_ref(fake_pypi, tmp_path, monkeypatch, capsys, table, error):
    repo = interpreter_repo(tmp_path, monkeypatch, {"requirements.txt": REQS, ".python-version": "3.13\n"}, {})
    git("switch", "-q", "-c", "bad-python", cwd=repo)
    (repo / "pyproject.toml").write_text(table, encoding="utf-8")
    git("add", "pyproject.toml", cwd=repo)
    git("commit", "-qm", "empty python", cwd=repo)
    git("switch", "-q", "-", cwd=repo)
    (repo / "pyproject.toml").unlink(missing_ok=True)
    assert main(["HEAD:requirements.txt", "bad-python:requirements.txt", "-t", "linux-x86_64", "--json"]) == 2
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    assert message.startswith(f"bad-python:pyproject.toml: {error}")
    assert "wheelgap-diff-" not in message


@needs_git
@pytest.mark.parametrize("checkout_python", [None, "3.12\n"])
def test_diff_unpinned_git_ref_matches_markers_on_the_old_side_python(
    fake_pypi, tmp_path, monkeypatch, capsys, checkout_python
):
    # The new ref drops .python-version, so it runs on the old ref's 3.15: the working tree's
    # required-environments marker must be matched on 3.15 too, not on the Python running wheelgap. An
    # uncommitted .python-version in the checkout doesn't count, since the old ref names a Python.
    repo = interpreter_repo(tmp_path, monkeypatch, {"requirements.txt": REQS, ".python-version": "3.15\n"}, {})
    git("branch", "pinned", cwd=repo)
    git("rm", "-q", ".python-version", cwd=repo)
    git("commit", "-qm", "unpin", cwd=repo)
    if checkout_python is not None:
        (repo / ".python-version").write_text(checkout_python, encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[tool.uv]\nrequired-environments = ["
        "\"python_version == '3.15' and sys_platform == 'win32' and platform_machine == 'ARM64'\"]\n",
        encoding="utf-8",
    )
    assert main(["pinned:requirements.txt", "HEAD:requirements.txt", "--json"]) == 0
    assert [(t["python"], t["platform"]) for t in json.loads(capsys.readouterr().out)["targets"]] == [
        ("3.15", "win-arm64")
    ]


@needs_git
def test_diff_git_refs_without_a_python_use_the_working_tree_python(fake_pypi, repo, capsys):
    # Neither ref commits a Python (a gitignored .python-version, say): the working tree's sets both sides.
    (repo / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython = ["3.13"]\ntargets = ["win-arm64"]', encoding="utf-8"
    )
    assert main(["HEAD:uv.lock", "HEAD:uv.lock", "--json"]) == 0
    assert [(t["python"], t["platform"]) for t in json.loads(capsys.readouterr().out)["targets"]] == [
        ("3.13", "win-arm64")
    ]


@needs_git
def test_diff_explicit_python_keeps_one_python_for_both_sides(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.13\n"},
        {".python-version": "3.14\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-p", "3.14", "-t", "linux-x86_64"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


@needs_git
def test_diff_with_no_python_anywhere_says_it_used_the_running_one(fake_pypi, tmp_path, monkeypatch, capsys):
    # No -p, --dockerfile, [tool.wheelgap] python or .python-version on either side: both run on wheelgap's own
    # Python, which the Action must not pass off as the project's (#870's workflow, without -p).
    import wheelgap.api
    import wheelgap.diff

    monkeypatch.setattr(wheelgap.diff, "running_python", lambda: "3.13")
    monkeypatch.setattr(wheelgap.api, "running_python", lambda: "3.13")
    interpreter_repo(tmp_path, monkeypatch, {"requirements.txt": REQS}, {"requirements.txt": REQS})
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64", "--json"]) == 0
    out, err = capsys.readouterr()
    data = json.loads(out)
    assert data["running_python"] == "3.13"
    assert "neither side names a Python" in err and "3.13" in err


@needs_git
@pytest.mark.parametrize(
    ("old_files", "new_files", "args"),
    [
        ({"requirements.txt": REQS, ".python-version": "3.13\n"}, {}, []),  # the old side names one
        ({"requirements.txt": REQS}, {".python-version": "3.13\n"}, []),  # the new side names one
        ({"requirements.txt": REQS}, {}, ["-p", "3.13"]),  # -p
        ({"requirements.txt": REQS, "Dockerfile": "FROM python:3.13-slim\n"}, {}, ["--dockerfile", "Dockerfile"]),
        # Only the old side's [tool.wheelgap] names one (the change removed it): the new side runs where the old did.
        (
            {"requirements.txt": REQS, "pyproject.toml": '[tool.wheelgap]\npython = ["3.13"]\n'},
            {"pyproject.toml": "[tool.wheelgap]\n"},
            [],
        ),
    ],
)
def test_diff_with_a_python_named_somewhere_has_no_running_python(
    fake_pypi, tmp_path, monkeypatch, capsys, old_files, new_files, args
):
    interpreter_repo(tmp_path, monkeypatch, old_files, new_files)
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64", "--json", *args]) == 0
    out, err = capsys.readouterr()
    assert "running_python" not in json.loads(out)
    assert "neither side names a Python" not in err


@needs_git
def test_diff_unchanged_python_stays_quiet(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.14\n"},
        {"requirements.txt": REQS + "unpinned==4.2\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert "interpreter" not in data
    assert [t["python"] for t in data["targets"]] == ["3.14"]


@needs_git
def test_diff_added_python_is_compared_with_the_newest_old_one(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.13\n"},
        {".python-version": "3.13\n3.14\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "Python 3.13 → 3.13, 3.14 (from .python-version):",
        "fastlib 2.0.0",
        "  3.14 linux-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]


@needs_git
def test_diff_dockerfile_base_image_bump(fake_pypi, tmp_path, monkeypatch, capsys):
    # axsddlr/vlrggapi#232's shape: FROM python:3.13-alpine → 3.14-alpine with the same requirements. musllag 1.0 has
    # a cp313 musllinux wheel only.
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": "musllag==1.0\n", "Dockerfile": "FROM python:3.13-alpine\n"},
        {"Dockerfile": "FROM python:3.14-alpine\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "python:3.13-alpine → python:3.14-alpine (from the Dockerfile):",
        "musllag 1.0",
        "  musl-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]
    # The same image on both sides: nothing to say.
    git("commit", "-qam", "new", cwd=tmp_path)
    assert main(["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile"]) == 0
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


@needs_git
def test_diff_dockerfile_move_from_debian_to_alpine(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, "Dockerfile": "FROM python:3.13-slim\n"},
        {"Dockerfile": "FROM python:3.13-alpine\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "python:3.13-slim → python:3.13-alpine (from the Dockerfile):",
        "fastlib 2.0.0",
        "  musl-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]


@needs_git
def test_diff_dockerfile_old_image_unreadable_is_a_note(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, "Dockerfile": "FROM ubuntu:24.04\n"},
        {"Dockerfile": "FROM python:3.14-slim\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse."]
    assert "wheelgap: note: the old side is checked on the new side's image: HEAD:Dockerfile" in err


@needs_git
def test_diff_dockerfile_added_by_the_change(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(tmp_path, monkeypatch, {"requirements.txt": REQS}, {"Dockerfile": "FROM python:3.14-slim\n"})
    assert main(["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == ["Nothing got worse."]
    assert "Dockerfile isn't in HEAD, so the old side is checked on the new side's image" in err


def test_diff_dockerfile_with_two_plain_paths(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, REQS, REQS)
    (tmp_path / "old.Dockerfile").write_text("FROM python:3.13-slim\n")
    (tmp_path / "Dockerfile").write_text("FROM python:3.14-slim\n")
    args = [old, new, "--dockerfile", str(tmp_path / "Dockerfile")]
    assert main([*args, "--old-dockerfile", str(tmp_path / "old.Dockerfile")]) == 1
    assert capsys.readouterr().out.splitlines()[0] == "python:3.13-slim → python:3.14-slim (from the Dockerfile):"
    assert main(args) == 0  # no old Dockerfile: both sides read the same one
    assert capsys.readouterr().out.splitlines() == ["Nothing got worse."]


def test_diff_old_dockerfile_needs_dockerfile(fake_pypi, tmp_path, capsys):
    old, new = write_pair(tmp_path, REQS, REQS)
    with pytest.raises(SystemExit):
        main([old, new, "--old-dockerfile", "Dockerfile"])
    assert "--old-dockerfile needs --dockerfile" in capsys.readouterr().err


@needs_git
def test_diff_move_to_a_python_the_lock_leaves_out(fake_pypi, tmp_path, monkeypatch, capsys):
    lock = (
        'version = 1\nrevision = 3\nrequires-python = ">=3.12, <3.14"\n\n'
        + '[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { editable = "." }\ndependencies = [\n'
        + '    { name = "purewheel" },\n]\n\n'
        + UV_PUREWHEEL
    )
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"uv.lock": lock, "Dockerfile": "FROM python:3.13-slim\n"},
        {"Dockerfile": "FROM python:3.14-slim\n"},
    )
    assert main(["HEAD:uv.lock", "uv.lock", "--dockerfile", "Dockerfile", "--json"]) == 0
    out, err = capsys.readouterr()
    data = json.loads(out)
    assert data["not_compared"] == [
        {
            "target": "linux-x86_64",
            "sides": ["new"],
            "python": "3.14",
            "moved": True,
            "reason": "the new side runs Python 3.14 (the old one 3.13), which the new lockfile's requires-python "
            "(>=3.12, <3.14) leaves out",
        }
    ]
    assert (
        "wheelgap: note: the new side runs Python 3.14 (the old one 3.13), which the new lockfile's requires-python "
        "(>=3.12, <3.14) leaves out, so installing the new lock there fails (uv sync refuses a lock on a Python "
        "outside its requires-python). Not compared: linux-x86_64"
    ) in err


# The PR #903 review's cases.


@needs_git
def test_diff_a_gil_python_is_compared_with_the_old_gil_one(fake_pypi, tmp_path, monkeypatch, capsys):
    # A 3.14 wheel and no 3.14t one: 3.15 compared with 3.14t would read source → source and hide the gap.
    monkeypatch.setitem(
        FAKE_INDEX, "gilonly", {"1.0": ["gilonly-1.0-cp314-cp314-manylinux_2_17_x86_64.whl", "gilonly-1.0.tar.gz"]}
    )
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": "gilonly==1.0\n", ".python-version": "3.14\n3.14t\n"},
        {".python-version": "3.15\n3.15t\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64"]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "Python 3.14, 3.14t → 3.15, 3.15t (from .python-version):",
        "gilonly 1.0",
        "  3.15 linux-x86_64: ✓ → ● source",
        "1 package got worse.",
    ]


@needs_git
def test_diff_debian_to_alpine_pairs_each_architecture(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, "Dockerfile": "FROM python:3.13-slim\n"},
        {"Dockerfile": "FROM python:3.13-alpine\n"},
    )
    args = ["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile"]
    assert main([*args, "-t", "linux/amd64", "-t", "linux/arm64", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["not_compared"] == []
    assert data["worse"][0]["name"] == "fastlib"
    assert data["worse"][0]["targets"] == {"musl-x86_64": {"old_status": "wheel", "new_status": "source"}}


@needs_git
def test_diff_unpaired_target_has_its_own_note(fake_pypi, tmp_path, monkeypatch, capsys):
    # The old side's image has one platform, the new side's -t two: win-amd64 has nothing to compare with.
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, "Dockerfile": "FROM python:3.13-slim\n"},
        {"Dockerfile": "FROM python:3.14-slim\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "--dockerfile", "Dockerfile", "--json"]) == 1
    capsys.readouterr()
    from wheelgap.diff import Report, not_compared_notes

    report = Report(
        not_compared=[{"target": "win-amd64", "sides": ["old"], "python": "3.14", "reason": "r", "unpaired": True}]
    )
    assert not_compared_notes(report) == [
        "didn't compare win-amd64: the old side has no target on that platform to compare with, so nothing there "
        "counts as worse"
    ]


@needs_git
def test_diff_reordered_python_version_is_not_a_move(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, ".python-version": "3.13\n3.14\n"},
        {".python-version": "3.14\n3.13\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64", "--json"]) == 0
    assert "interpreter" not in json.loads(capsys.readouterr().out)


@needs_git
def test_diff_old_sides_broken_wheelgap_table_is_a_note(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, "pyproject.toml": '[tool.wheelgap]\npython = ""\n'},
        {"pyproject.toml": "[tool.wheelgap]\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64"]) == 0
    out, err = capsys.readouterr()
    assert "wheelgap: note: the old side's [tool.wheelgap] isn't read (" in err


@needs_git
def test_diff_old_sides_unparsable_python_value_is_a_note(fake_pypi, tmp_path, monkeypatch, capsys):
    interpreter_repo(
        tmp_path,
        monkeypatch,
        {"requirements.txt": REQS, "pyproject.toml": '[tool.wheelgap]\npython = ["banana"]\n'},
        {"pyproject.toml": "[tool.wheelgap]\n"},
    )
    assert main(["HEAD:requirements.txt", "requirements.txt", "-t", "linux-x86_64"]) == 0
    assert "wheelgap: note: the old side's [tool.wheelgap] isn't read (can't parse Python version 'banana'" in (
        capsys.readouterr().err
    )


def _pdm_sides(fixtures, tmp_path, sides):
    text = (fixtures / "pdmtargets" / "pdm.lock").read_text(encoding="utf-8")
    for side, python, widen in sides:
        (tmp_path / side).mkdir()
        lock = text
        if widen:
            lock = lock.replace('"==3.13.*"', '">=3.13"').replace(
                'marker = "python_version == \\"3.13\\""', 'marker = "python_version >= \\"3.13\\""'
            )
        (tmp_path / side / "pdm.lock").write_text(lock, encoding="utf-8")
        (tmp_path / side / ".python-version").write_text(python + "\n")
    return [str(tmp_path / "old" / "pdm.lock"), str(tmp_path / "new" / "pdm.lock")]


def test_diff_pdm_lock_widened_with_a_move_is_compared(fake_pypi, fixtures, tmp_path, capsys):
    paths = _pdm_sides(fixtures, tmp_path, [("old", "3.13", False), ("new", "3.14", True)])
    assert main([*paths, "-t", "linux-x86_64", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["not_compared"] == []
    assert data["worse"]


def test_diff_pdm_lock_unchanged_with_a_move_is_said_as_a_move(fake_pypi, fixtures, tmp_path, capsys):
    paths = _pdm_sides(fixtures, tmp_path, [("old", "3.13", False), ("new", "3.14", False)])
    assert main([*paths, "-t", "linux-x86_64", "--json"]) == 0
    out, err = capsys.readouterr()
    (entry,) = json.loads(out)["not_compared"]
    assert entry["sides"] == ["new"] and entry["moved"] is True
    assert "pdm install refuses a lock none of whose targets take the Python" in err
