"""Keep text from inputs from running as GitHub Actions workflow commands in a CI log.

The Actions runner reads every line a step prints, on stdout and stderr. A line whose first non-whitespace text is
`::` is a workflow command (`::error::...`, `::add-mask::...`, `::stop-commands::...`), and so is any line with
`##[` anywhere in it (the legacy form). Lines end at LF, CR or CRLF. wheelgap prints package names, versions,
paths and error messages from lockfiles, requirements files, Dockerfiles and index responses, and a pull request can
put anything in those. So the CLI writes through CommandGuard, which changes any line that would be read as a
command:

- `##[` becomes `\\u0023#[`;
- a line starting with `::` (after whitespace, a BOM and colour codes) gets its first `:` written as `\\u003a`.

Both are JSON escapes, so in `--json` output, where such text can only be inside a string, the decoded values are
unchanged; in text and Markdown the escape shows. Normal output never contains either, so it's never changed.

"Whitespace" is what .NET's TrimStart removes (NBSP, U+0085, U+3000, ...); regex \\s matches all of those. The
runner reads the log as UTF-8, so the guard writes UTF-8 to a pipe whatever PYTHONIOENCODING says: in latin-1,
`Â` + NBSP would be the bytes C2 A0, which the runner reads as NBSP alone, then `::`. A traceback, printed after
the guard is gone, would print exception text unguarded, so guarded_output prints it itself; if even that fails, it
writes a fixed message instead.

Problem matchers (`::add-matcher::`, set up by other steps) turn ordinary lines into annotations by design; they're
out of scope here.

See ActionCommand.TryParseV2 / TryParse and ActionCommandManager in https://github.com/actions/runner.
"""

from __future__ import annotations

import io
import re
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TextIO

_BREAK = re.compile(r"(\r\n|\r|\n)")
# `::` at the start of a line, after whitespace (what .NET's TrimStart skips; \s covers it), a BOM (.NET drops one
# at the start of a pipe) or colour codes (the runner doesn't skip those, so this is only to be safe).
_LEADING_COMMAND = re.compile(r"\A((?:\s|\ufeff|\x1b\[[0-9;]*[A-Za-z])*)::")


def neutralize(line: str) -> str:
    """One line (no line breaks) changed so the runner won't read it as a workflow command. It never raises."""
    return _LEADING_COMMAND.sub(r"\1\\u003a:", line.replace("##[", "\\u0023#["), count=1)


# What the guard writes instead of an error it can't print safely, such as one raised while writing.
_FALLBACK = "wheelgap: error: an internal error occurred while writing output\n"

# Credentials in text quoted from an input (a RUN line, a requirements line), for redact(). It works word by word,
# each word cut to _LONGEST first, with patterns that can't backtrack (possessive quantifiers, a fixed start), so a
# long adversarial input costs linear time.
_SEPARATOR = re.compile(r"(\s+|['\"`<>(),;|])")  # what ends a word in a message, kept in place
_LONGEST = 400  # a longer word is never useful in a message, and may be anything: it is left out whole
_SCHEME = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*+://")
_SECRET = re.compile(r"(?i)pass|token|secret|key|jwt|auth|cred|bearer")
# Tokens that announce themselves, each at least as long as the real ones are, so a package name that starts the
# same way (pypi-attestations, sk-video) isn't taken for one.
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"(gh[pousr]_)[A-Za-z0-9]{30,}+|(github_pat_)[A-Za-z0-9_]{40,}+|(glpat-)[A-Za-z0-9_-]{20,}+"
    r"|(xox[abposr]-)[A-Za-z0-9-]{10,}+|(pypi-)[A-Za-z0-9_-]{50,}+|(npm_)[A-Za-z0-9]{30,}+"
    r"|(sk-)[A-Za-z0-9_-]{20,}+|(hf_)[A-Za-z0-9]{30,}+|(AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9]))"
)
# user:password@host with no scheme (not git@github.com:org/repo, which has no colon before the @).
_BARE_USERINFO = re.compile(r"((?:[A-Za-z0-9_.-]*=)?+)[^\s@/:=]++:[^\s@/]++@(?=[A-Za-z0-9.-])")
# A quoted value after a secret-like NAME=: TOKEN='x y', PASSWORD="…" (the quotes split words, so it goes first).
_QUOTED_SECRET = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]++)=(['\"])([^'\"\n]*+)\2")
# A header or YAML-style `name: value` with a secret-like name: X-Api-Key:abc, --header=X-Auth-Token:abc, token: x.
_COLON_SECRET = re.compile(r"^((?:--?[A-Za-z0-9-]*=)?+[A-Za-z0-9_.-]++:)(?!//)(.++)$")
_QUERY = re.compile(r"([?&][A-Za-z0-9_.-]++=)[^&#]++")
_PLACEHOLDERS = ("VAL", "VALUE", "***")
_MASKED = "***"


def _secret_name(name: str) -> bool:
    """Whether a variable or flag name looks like it holds a credential: PGPASSWORD, GITHUB_TOKEN, --api-key."""
    return _SECRET.search(name) is not None and "keyring" not in name.lower()


def _value_flag(word: str) -> bool:
    """Whether the word after `word` is a value to hide: -p, --config-setting, --password, --token, --bearer..."""
    return word in ("-p", "--config-setting", "--config-settings") or (
        word.startswith("--") and "=" not in word and _secret_name(word)
    )


def looks_like_token(text: str) -> bool:
    """Whether `text` holds a credential that announces itself (ghp_..., pypi-..., hf_..., AKIA...)."""
    return _TOKEN.search(text) is not None


def redact_url(url: str) -> str:
    """A URL for structured output (a skipped requirement's name in --json): its path kept, which says what it is,
    but not its userinfo, and each query value as ***. Messages use the shorter `https://host/…` (redact)."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url
    end = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
    host, tail = rest[:end].rpartition("@")[2], rest[end:]
    path, query_sep, query = tail.partition("?")
    if query_sep:
        query, fragment_sep, fragment = query.partition("#")
        query = re.sub(r"=[^&]*+", "=" + _MASKED, query)
        path = f"{path}?{query}{fragment_sep}{fragment}"
    return f"{scheme}://{host}{path}"


def _token(match: re.Match[str]) -> str:
    return next(group for group in match.groups() if group) + _MASKED


def _quoted_secret(match: re.Match[str]) -> str:
    name, quote = match[1], match[2]
    return f"{name}={quote}{_MASKED}{quote}" if _secret_name(name) and match[3] not in _PLACEHOLDERS else match[0]


def _redact_url(word: str) -> str:
    """Each URL in `word` as its scheme, host and port: the userinfo (up to the last @ before the host) and the path,
    query and fragment are dropped (`https://host/…`), since a token in a path can't be told from a path."""
    out: list[str] = []
    position = 0
    for match in _SCHEME.finditer(word):
        if match.start() < position:
            continue
        out.append(word[position : match.end()])
        rest = word[match.end() :]
        tail = len(rest) - len(rest.rstrip(".,:;!)"))  # punctuation after the URL, kept
        rest, tail_text = rest[: len(rest) - tail], rest[len(rest) - tail :]
        end = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
        host = rest[:end].rpartition("@")[2]
        out.append(host + ("/…" if end < len(rest) else "") + tail_text)
        position = len(word)  # the rest of the word is the URL's: dropped
    out.append(word[position:])
    return "".join(out)


def _redact_word(word: str, before: str, before2: str) -> str:
    if len(word) > _LONGEST:
        name = word[:100].partition("=")[0]
        return f"{name}=…" if "=" in word[:100] and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else "…"
    if _value_flag(before) and not (before == "-C" and "=" not in word):
        return _MASKED
    if before == "-C" and "=" in word:
        return _MASKED  # pip's -C KEY=VALUE (`-C DIR` alone is a folder to git, make, tar and pnpm)
    if before.lower() == "authorization:" or (
        before.lower() in ("basic", "bearer", "token") and before2.lower() == "authorization:"
    ):
        if word.lower() not in ("basic", "bearer", "token"):
            return _MASKED
    if before2.upper() in ("ENV", "ARG") and _secret_name(before) and "=" not in before:
        return _MASKED  # the legacy `ENV PGPASSWORD value`
    if before.lower() in ("basic", "bearer") and len(word) >= 8:
        return _MASKED  # `Bearer <token>`, `Basic <base64>`
    if before in ("-u", "--user") and ":" in word:
        return _MASKED  # curl -u user:password
    if (
        before.endswith((":", "="))
        and not before.endswith(("==", ">=", "<=", "!=", "~="))
        and _secret_name(before)
        and "://" not in before
        and word not in (*_PLACEHOLDERS, "basic", "Basic", "bearer", "Bearer", "token", "Token")
    ):
        return _MASKED  # `token: x`, `X-Api-Key: x`
    if "://" in word:
        word = _redact_url(word)
    elif "@" in word and (match := _BARE_USERINFO.match(word)):
        word = match[1] + _MASKED + "@" + word[match.end() :]  # user:password@host, with no scheme
    word = _TOKEN.sub(_token, word)
    word = _QUERY.sub(r"\1***", word)
    if (
        (match := _COLON_SECRET.match(word))
        and _secret_name(match[1].rpartition("=")[2])
        and match[2] not in _PLACEHOLDERS
    ):
        return match[1] + _MASKED  # X-Api-Key:abc, --header=X-Auth-Token:abc
    if word.startswith("-u") and len(word) > 2 and ":" in word and not word.startswith("--"):
        return "-u" + _MASKED  # curl -uuser:password
    if word.startswith("-"):
        name, equals, value = word.partition("=")
        if equals and value != _MASKED and (name in ("--config-setting", "--config-settings") or _secret_name(name)):
            return f"{name}={_MASKED}"
        if word.startswith(("-p", "-C")) and len(word) > 2 and word[2] not in "/-" and (word[1] == "p" or "=" in word):
            return word[:2] + _MASKED  # -pS3CRET, -CKEY=VALUE
        return word
    name, equals, value = word.partition("=")
    # NAME=VALUE: an assignment, not a requirement (`google_auth==2.0`, `pkg>=1`, `pkg~=1`, `pkg!=1`).
    specifier = name.endswith(("<", ">", "!", "~", "=")) or value.startswith("=")
    if equals and value and not specifier and value not in _PLACEHOLDERS and _secret_name(name):
        return f"{name}={_MASKED}"
    return word


def redact(text: str, quoted: bool = True) -> str:
    """`text`, quoted from an input, with what may be a credential replaced: a URL keeps only its scheme, host and
    port (`https://host/…`); a query value, a known token (ghp_..., pypi-..., AKIA...), the value of
    --config-setting or -C KEY=VALUE, of -p and of a long flag such as --password, --token or --bearer, of a
    NAME=VALUE (not a requirement such as `google_auth==2.0`) whose name has PASS, TOKEN, SECRET, KEY, JWT, AUTH, CRED
    or BEARER in it, and an Authorization header's credentials, become ***; a word longer than 400 characters
    becomes …. Text quoted from an input goes through it whole (`quoted`), before any cut (dockerfile._shown), so no
    part of a secret is left. DockerfileError and SourceError pass their whole message through it with `quoted`
    false, as a net: each word on its own, since their own words name flags (`-p 3.12`, `--config-settings, ...`)
    that aren't followed by a value."""
    text = _QUOTED_SECRET.sub(_quoted_secret, text)
    parts = _SEPARATOR.split(text)
    before = before2 = ""
    for index, part in enumerate(parts):
        if not part or _SEPARATOR.fullmatch(part):
            continue
        parts[index] = _redact_word(part, before, before2)
        if quoted:
            before2, before = before, part
    return "".join(parts)


class CommandGuard(io.TextIOBase):
    """A text stream that writes each complete line to `raw` through neutralize().

    A line is held until its line break arrives, since a command can be split over several writes; finish()
    writes what's left at the end. To a stream that isn't a terminal, it writes UTF-8 to the binary buffer, as the
    runner reads it.
    """

    def __init__(self, raw: TextIO):
        self.raw = raw
        buffer = getattr(raw, "buffer", None)
        self._buffer = None if buffer is None or raw.isatty() else buffer
        if self._buffer is not None:
            raw.flush()  # anything already written to the text layer goes first
        self._pending: list[str] = []  # the held partial line, in pieces (joined once its line ends)

    def _emit(self, text: str) -> None:
        if self._buffer is None:
            self.raw.write(text)
        else:
            self._buffer.write(text.encode("utf-8", "backslashreplace"))
            if getattr(self.raw, "line_buffering", False):
                self._buffer.flush()

    def write(self, s: str) -> int:
        end = max(s.rfind("\n"), s.rfind("\r")) + 1
        if not end:
            self._pending.append(s)
            return len(s)
        # A CR that turns out to be half of a CRLF is fine: the empty "line" between them is left as it is.
        text = "".join(self._pending) + s[:end]
        self._pending = [s[end:]] if end < len(s) else []
        parts = _BREAK.split(text)
        self._emit("".join(part if i % 2 else neutralize(part) for i, part in enumerate(parts)))
        return len(s)

    def finish(self) -> None:
        if self._pending:
            pending, self._pending = "".join(self._pending), []
            self._emit(neutralize(pending))
        self.flush()

    def flush(self) -> None:  # a held partial line stays held: it may still turn into a command
        (self.raw if self._buffer is None else self._buffer).flush()

    def close(self) -> None:
        pass  # the raw stream isn't ours to close (IOBase's finalizer would also flush it, maybe after it's gone)

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return self.raw.isatty()

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return self.raw.encoding if self._buffer is None else "utf-8"

    @property
    def errors(self) -> str | None:  # type: ignore[override]
        return self.raw.errors if self._buffer is None else "backslashreplace"


def write_command(command: str, stream: TextIO) -> None:
    """Write a workflow command wheelgap means to send (such as an annotation it built and escaped itself) on its own
    line, past the guard. Everything else goes through it.

    The command must be one line, so it can only ever carry itself. A partial line the guard is holding is ended
    first (and neutralized as usual), so the command starts its own line.
    """
    if not command.startswith("::") or "\n" in command or "\r" in command:
        raise ValueError(f"not a single workflow command line: {command!r}")
    if isinstance(stream, CommandGuard):
        if stream._pending:
            stream.write("\n")
        stream._emit(command + "\n")
    else:
        stream.write(command + "\n")


@contextmanager
def guarded_output() -> Iterator[None]:
    """Route sys.stdout and sys.stderr through CommandGuard for the duration (once, if nested).

    An exception that escapes is printed here, through the guard, and becomes exit 2: left to the interpreter, its
    traceback (with whatever input text the message quotes) would be printed after the guard is gone. So is the
    message of sys.exit("...").
    """
    if isinstance(sys.stdout, CommandGuard) and isinstance(sys.stderr, CommandGuard):
        yield
        return
    out, err = sys.stdout, sys.stderr
    guards = CommandGuard(out), CommandGuard(err)
    sys.stdout, sys.stderr = guards
    failed = False
    try:
        yield
    except SystemExit as e:
        if e.code is None or isinstance(e.code, int):
            raise
        message = e.code
        failed = not _print_safely(lambda: print(message, file=sys.stderr))
        raise SystemExit(1) from None  # as the interpreter does for sys.exit("message")
    except Exception:  # not KeyboardInterrupt: its traceback is wheelgap's own code, no input text
        failed = not _print_safely(traceback.print_exc)
        raise SystemExit(2) from None
    finally:
        sys.stdout, sys.stderr = out, err
        for guard in guards:
            failed = not _print_safely(guard.finish) or failed
        if failed:
            err.write(_FALLBACK)  # a fixed message: the text that failed may be what mustn't be printed
            err.flush()


def _print_safely(action: Callable[[], object]) -> bool:
    """Run an action that prints through the guard; False if it raised (whatever it printed so far went through
    the guard, and the rest is dropped)."""
    try:
        action()
    except Exception:
        return False
    return True
