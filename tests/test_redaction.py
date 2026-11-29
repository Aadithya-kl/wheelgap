"""No output format carries a credential from an input: a planted secret is grepped for in every one."""

import io
import json
import time

import pytest

from wheelgap import mcp
from wheelgap.cli import main
from wheelgap.dockerfile import _shown
from wheelgap.logsafe import redact, redact_url

SECRET = "S3CRETzq"  # planted in each input below; no output may hold any part of it that long
_HEAD = "FROM python:3.13\nWORKDIR /app\nCOPY requirements.txt .\n"

# The reviews' repros: each line quotes a secret somewhere a message might echo it.
_DOCKERFILES = [
    # Cut before redaction: the userinfo straddles where an instruction is cut short in the heredoc message.
    "# syntax=docker/dockerfile:1.3\n"
    + _HEAD
    + f"RUN echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa https://user:{SECRET}@h.example/x << EOF\nhi\nEOF\n",
    # Userinfo up to the last @ before the host: u:p@ss@h.
    _HEAD + f"RUN uv sync --locked https://u:p@ss{SECRET}@h.example/simple\n",
    _HEAD + f"RUN pip install --index-url https://u:p@ss{SECRET}@h.example/simple -r requirements.txt\n",
    # A query value and a token in a path.
    _HEAD + f"RUN uv sync --locked https://h.example/simple?key={SECRET}\n",
    _HEAD + f"RUN uv sync --locked https://h.example/{SECRET}/simple\n",
    # A password variable after sudo, and -p VALUE, before an install.
    _HEAD + f"RUN sudo -u app PGPASSWORD={SECRET} psql -c 'select 1' && pip install -r requirements.txt\n",
    _HEAD + f"RUN mysql -p {SECRET} db < /tmp/x.sql && pip install -r requirements.txt\n",
    _HEAD + f"RUN mysql -p{SECRET} db && pip install -r requirements.txt\n",
    # The same after the last install: warnings, not refusals.
    _HEAD + f"RUN pip install -r requirements.txt\nRUN mytool --token {SECRET} --url https://h.example/{SECRET}\n",
    _HEAD + f"RUN pip install -r requirements.txt\nRUN GITHUB_TOKEN={SECRET} ./deploy.sh ghp_{SECRET}abcdef\n",
    # A build backend setting and a URL constraint.
    _HEAD + f"RUN pip install --config-setting=token={SECRET} -r requirements.txt\n",
    _HEAD + f"RUN uv pip install --system -C token={SECRET} -r requirements.txt\n",
    # A variable in an ENV key, with a secret value.
    _HEAD + f"ARG N=PIP_INDEX_URL\nENV $N=https://u:{SECRET}@h.example/simple\nRUN pip install -r requirements.txt\n",
]
_REQUIREMENTS = [
    # A credential pasted as a requirement: refused, never read as a package name.
    f"ghp_{SECRET}abcdefghijklmnopqrstuvwxyz0123 ===\npurewheel==3.1\n",
    f"ghp_{SECRET}abcdefghijklmnopqrstuvwxyz0123\npurewheel==3.1\n",
    # A URL requirement: --json's skipped entry keeps the path, not the userinfo or the query values.
    f"https://u:{SECRET}@files.example/pkg-1.0.tar.gz?token={SECRET}\npurewheel==3.1\n",
    f"-c https://u:{SECRET}@h.example/constraints.txt\npurewheel==3.1\n",
    f"-c https://h.example/{SECRET}/constraints.txt\npurewheel==3.1\n",
    f"pkg @ https://u:{SECRET}@files.example/pkg.tar.gz ; bad marker ===\n",
]
_FORMATS = [[], ["--json"], ["--markdown"], ["--github-annotations"], ["--json", "--github-annotations"]]
_FILE_FORMATS = ["--sarif", "--junit", "--gitlab-code-quality"]


def _outputs(capsys, tmp_path, argv):
    """Everything wheelgap writes for `argv` in each output format: stdout, stderr and each report file."""
    texts = []
    for flags in _FORMATS:
        main([*argv, *flags])
        captured = capsys.readouterr()
        texts += [captured.out, captured.err]
    for flag in _FILE_FORMATS:
        report = tmp_path / f"report{flag}"
        main([*argv, flag, str(report)])
        captured = capsys.readouterr()
        texts += [captured.out, captured.err, report.read_text(encoding="utf-8") if report.exists() else ""]
    return "\n".join(texts)


def _mcp_texts(**arguments):
    stdin = io.BytesIO(
        b"".join(
            json.dumps(message).encode() + b"\n"
            for message in (
                {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": arguments},
            )
        )
    )
    stdout = io.BytesIO()
    mcp.serve(stdin, stdout)
    return stdout.getvalue().decode("utf-8")


@pytest.mark.parametrize("dockerfile", _DOCKERFILES)
def test_no_output_format_carries_a_dockerfile_secret(fake_pypi, capsys, tmp_path, monkeypatch, dockerfile):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text("purewheel==3.1\n", encoding="utf-8")
    (tmp_path / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    texts = _outputs(capsys, tmp_path, ["--dockerfile", "Dockerfile", "--dockerfile-inputs"])
    texts += _mcp_texts(name="check_dockerfile", arguments={"dockerfile": str(tmp_path / "Dockerfile"), "inputs": True})
    assert "Dockerfile" in texts  # something was said about it
    assert SECRET[:6] not in texts


@pytest.mark.parametrize("requirements", _REQUIREMENTS)
def test_no_output_format_carries_a_requirements_secret(fake_pypi, capsys, tmp_path, monkeypatch, requirements):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text(requirements, encoding="utf-8")
    texts = _outputs(capsys, tmp_path, ["requirements.txt", "-p", "3.13", "-t", "linux-x86_64"])
    texts += _mcp_texts(name="check_lockfile", arguments={"path": str(tmp_path / "requirements.txt")})
    assert "requirements.txt" in texts
    assert SECRET[:6] not in texts


def test_quoted_text_is_redacted_before_it_is_cut():
    # A cut through the userinfo would leave part of it, which redact() could no longer tell for a URL's.
    text = f"{'a' * 40} https://user:{SECRET}@h.example/simple"
    assert "S3CR" not in _shown(text, 60)
    assert _shown(text, 60).endswith("https://h.example/…")


@pytest.mark.parametrize(
    "text",
    [
        "a." * 500_000,
        "a://" * 250_000,
        "x" * 1_000_000,
        "a=b" * 333_333,
        "?a=&" * 250_000,
        "a.a " * 250_000,
        "https://" + "u@" * 500_000,
        "--token " * 125_000,
        'b="' * 333_333,
        "TOKEN='" + "a " * 500_000,
        "a:" * 500_000 + "@h",
        "x-api-key:" * 100_000,
    ],
)
def test_redact_takes_linear_time_on_a_long_adversarial_input(text):
    started = time.perf_counter()
    redacted = redact(text)
    assert time.perf_counter() - started < 5
    assert len(redacted) <= len(text) + 10


@pytest.mark.parametrize(
    "text",
    [
        # Requirement specifiers aren't assignments: a package with a secret-like name keeps its pin.
        "google_auth==2.0",
        "django-pass==1",
        "x_token_utils==1",
        "keyauth>=1.2",
        "credstash~=1.17",
        "pyjwt!=2.0",
        "secretstorage<4",
        "pip install google_auth==2.0 x_token_utils>=1",
    ],
)
def test_redact_keeps_package_pins(text):
    assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"TOKEN='{SECRET}'", "TOKEN='***'"),
        (f'PASSWORD="{SECRET} two"', 'PASSWORD="***"'),
        (f"hf_{SECRET}abcdefghijklmnopqrstuvwxyz12", "hf_***"),
        (f"Authorization: Basic {SECRET}QUJD", "Authorization: Basic ***"),
        (f'curl -H "Bearer {SECRET}abc"', 'curl -H "Bearer ***"'),
        (f"curl -u user:{SECRET} https://h.example/x", "curl -u *** https://h.example/…"),
        (f"curl -uuser:{SECRET}", "curl -u***"),
        (f"curl --header=X-Api-Key:{SECRET}", "curl --header=X-Api-Key:***"),
        (f'curl -H "X-Auth-Token: {SECRET}"', 'curl -H "X-Auth-Token: ***"'),
        (f"token: {SECRET}", "token: ***"),
        (f"u:{SECRET}@h.example", "***@h.example"),
        (f"pip install --proxy u:{SECRET}@proxy.example:8080", "pip install --proxy ***@proxy.example:8080"),
        # Not credentials: left as written.
        ("sudo -u app cmd", "sudo -u app cmd"),
        ("git@github.com:o/r.git user@example.com", "git@github.com:o/r.git user@example.com"),
        ("KEY: VAL", "KEY: VAL"),
        ("pypi-attestations==0.0.1 sk-video", "pypi-attestations==0.0.1 sk-video"),
    ],
)
def test_redact_masks_more_credential_shapes(text, expected):
    assert redact(text) == expected


def test_redact_url_keeps_the_path_for_structured_output():
    url = f"https://u:{SECRET}@files.example/pkg-1.0.tar.gz?token={SECRET}&a=b#egg=x"
    assert redact_url(url) == "https://files.example/pkg-1.0.tar.gz?token=***&a=***#egg=x"


def test_json_names_a_skipped_url_requirement_by_its_path(fake_pypi, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "requirements.txt").write_text(f"https://u:{SECRET}@files.example/pkg-1.0.tar.gz\n", encoding="utf-8")
    main(["requirements.txt", "-p", "3.13", "-t", "linux-x86_64", "--json"])
    skipped = json.loads(capsys.readouterr().out)["skipped"]
    assert [entry["name"] for entry in skipped] == ["https://files.example/pkg-1.0.tar.gz"]
