# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Parse ~/.ssh/config Host stanzas for the remote-connection picker.

This is intentionally a partial OpenSSH config reader: concrete ``Host``
aliases plus ``Include``, not full ``Match`` / weighted pattern merging.
"""

from __future__ import annotations

import glob
import logging
import os
import re
import shlex
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, TypeVar

from pydantic import ConfigDict
from ttnn_visualizer.models import SerializeableModel

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_SSH_CONFIG_PATH = Path.home() / ".ssh" / "config"
# OpenSSH allows 16 (MAX_READCONF_DEPTH). Matched here so a config it accepts never
# loses hosts from the picker, even though real configs nest one or two levels.
MAX_INCLUDE_DEPTH = 16
# OpenSSH ends a keyword at a space, tab, carriage return or `=` only; `\s` would
# also end it at U+0085, a form feed and other Unicode whitespace, which OpenSSH
# keeps in the keyword and so reads as an unknown one. OpenSSH also unquotes a
# quoted keyword (`"Host" lab`), which this pattern does not (#2798).
_KEYWORD_SEPARATOR_PATTERN = re.compile(r"([^ \t\r=]+)[ \t\r]*=?[ \t\r]*(.*)")
# An argument containing none of these splits the same way with or without a lexer.
_QUOTING_CHARACTERS = ('"', "'", "\\")
# What OpenSSH separates an argument's words with; `str.split()` also
# breaks on U+0085, a form feed, a carriage return and other Unicode whitespace.
_ARGUMENT_SEPARATORS = " \t"
_ARGUMENT_SEPARATOR_RUN = re.compile(r"[ \t]+")
# OpenSSH reads a file starting with this as a bad keyword on line 1 and refuses the whole
# config, whatever follows it and whichever file of the Include tree holds it.
_BYTE_ORDER_MARK = "\ufeff"
# What a non-UTF-8 byte decodes to under errors="replace".
_REPLACEMENT_CHARACTER = "\ufffd"


class _ByteOrderMarkFound(Exception):
    """Ends the parse: once ``ssh`` refuses the config, no host from it can connect."""

    def __init__(self, path: Path) -> None:
        super().__init__(str(path))
        self.path = path


class SshConfigHost(SerializeableModel):
    """One concrete Host alias from an SSH config file.

    ``IdentityFile`` is deliberately absent: the picker clears the dialog's identity
    field so OpenSSH keeps applying the stanza's own ``IdentityFile`` and ``ProxyJump``,
    which leaves a local key path with no reason to reach the browser. (A config file's
    own path does reach it, in ``SshConfigHostsResult.byteOrderMarkFile``, so the user
    knows which file to re-save.)

    ``port`` is unconstrained because :func:`_store_host_block` drops an out-of-range
    value and keeps the alias; a ``Field`` bound would lose the whole stanza instead.
    """

    model_config = ConfigDict(frozen=True)

    host: str
    hostName: Optional[str] = None
    user: Optional[str] = None
    port: Optional[int] = None


class SshConfigHostsResult(SerializeableModel):
    """Payload for the SSH config host picker.

    Serialise with ``model_dump(exclude_none=True)``: the picker's TypeScript model
    declares the optional fields absent rather than null.

    ``byteOrderMarkFile`` names the first file found, the entry file or an included one,
    that starts with a UTF-8 byte-order mark. OpenSSH refuses the whole config then, so
    ``hosts`` is empty rather than the partial list the rest of the files would give.
    """

    model_config = ConfigDict(frozen=True)

    configExists: bool
    hosts: List[SshConfigHost]
    byteOrderMarkFile: Optional[str] = None


def load_ssh_config_hosts(
    config_path: Optional[Path] = None,
) -> SshConfigHostsResult:
    """Load concrete Host aliases from ``config_path`` (default ``~/.ssh/config``).

    When the config file is missing, ``configExists`` is false and ``hosts`` is
    empty so the UI can hide the picker. An existing but unreadable file reports
    ``configExists`` true with no hosts. A repeated alias keeps the first value
    obtained for each keyword, as OpenSSH does. Each file is parsed at most once, so
    an ``Include`` cycle or self-matching glob terminates.

    A file starting with a UTF-8 byte-order mark is reported as
    :class:`SshConfigHostsResult` describes. Stripping the mark instead would list
    hosts that ``ssh`` still cannot reach.
    """
    path = config_path if config_path is not None else DEFAULT_SSH_CONFIG_PATH
    if not path.is_file():
        return SshConfigHostsResult(configExists=False, hosts=[])

    host_by_alias: Dict[str, SshConfigHost] = {}
    # Per alias, the keywords a stanza set to a value that had to be dropped.
    dropped: Dict[str, Set[str]] = {}
    # ssh_config(5) resolves a relative Include against the SSH directory of the file
    # the read started from, not against whichever file holds the directive, so the
    # base is fixed once here rather than recomputed per file.
    try:
        _parse_ssh_config_file(
            path, host_by_alias, dropped, depth=0, visited=set(), base_dir=path.parent
        )
    except _ByteOrderMarkFound as found:
        logger.warning(
            "SSH config %s starts with a UTF-8 byte-order mark, which OpenSSH rejects",
            found.path,
        )
        return SshConfigHostsResult(
            configExists=True, hosts=[], byteOrderMarkFile=str(found.path)
        )
    return SshConfigHostsResult(configExists=True, hosts=list(host_by_alias.values()))


def _parse_ssh_config_file(
    path: Path,
    host_by_alias: Dict[str, SshConfigHost],
    dropped: Dict[str, Set[str]],
    depth: int,
    visited: Set[Path],
    base_dir: Path,
) -> None:
    # OpenSSH permits re-inclusion, but a picker only needs each file once and the
    # depth cap alone leaves Include fan-out exponential in the number of matches.
    # Checked before the depth cap: a file already parsed is not a runaway chain, and
    # warning about it would bury the case the cap exists for.
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if resolved in visited:
        return

    if depth > MAX_INCLUDE_DEPTH:
        logger.warning("SSH config Include depth exceeded at %s", path)
        return

    visited.add(resolved)

    # Bytes, not `read_text`: its universal-newline mode turns a lone `\r` into a line
    # break, which OpenSSH does not, and `read_text(newline=...)` needs Python 3.13.
    # OpenSSH reads bytes, so non-UTF-8 bytes, typically in a comment, are valid to it.
    # Replacing keeps every ASCII keyword intact; a strict decode would 500 the whole
    # picker over one comment. An alias or value containing one is dropped below.
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("Unable to read SSH config %s: %s", path, exc)
        return

    # Checked on the decoded text: EF BB BF is valid UTF-8 and always decodes to U+FEFF.
    if text.startswith(_BYTE_ORDER_MARK):
        raise _ByteOrderMarkFound(path)

    current_aliases: List[str] = []
    current_values: Dict[str, Optional[str]] = {}
    in_match_block = False

    def flush_host_block() -> None:
        nonlocal current_aliases, current_values
        if current_aliases:
            _store_host_block(current_aliases, current_values, host_by_alias, dropped)
        current_aliases = []
        current_values = {}

    # `split("\n")`, not `splitlines()`: OpenSSH ends a line at `\n` only, while
    # `splitlines()` also breaks on U+0085, U+2028, a form feed and others, so the tail
    # of a comment would be read as a directive. A CRLF line's `\r` is removed by
    # `.strip()`.
    for raw_line in text.split("\n"):
        line = _strip_ssh_config_comment(raw_line).strip()
        if not line:
            continue

        keyword, argument = _split_ssh_config_line(line)
        if keyword is None:
            continue

        if any(char.isspace() for char in keyword):
            # `Host<U+2003>b` is an unknown keyword to OpenSSH, which then rejects the
            # whole file. Skipping only this line would leave the previous stanza open,
            # so `b`'s HostName would be read as the previous alias's; the open stanza
            # is closed and the keywords that follow are ignored, as in a Match block.
            flush_host_block()
            in_match_block = True
            continue

        keyword_lower = keyword.lower()

        if keyword_lower == "include":
            # OpenSSH applies Include where it appears and the surrounding Host
            # context continues afterwards, so the open stanza is left pending —
            # flushing here would silently drop the keywords that follow.
            #
            # We deliberately diverge from OpenSSH on the included file's own state:
            # it threads the active stanza in by pointer, so a fragment both inherits
            # the open Host and can leave a different one active on return. Giving the
            # include fresh state and resuming the parent stanza keeps a mid-stanza
            # Include from silently rewriting the alias being read, and the worst a
            # picker loses is a HostName or Port prefill for a config shaped that way.
            # test_load_ssh_config_hosts_include_inside_host_keeps_later_keywords pins
            # this; don't "fix" it toward parity without replacing that test.
            for included in _expand_include_paths(argument, base_dir):
                _parse_ssh_config_file(
                    included, host_by_alias, dropped, depth + 1, visited, base_dir
                )
            continue

        if keyword_lower == "match":
            flush_host_block()
            in_match_block = True
            continue

        if keyword_lower == "host":
            flush_host_block()
            in_match_block = False
            current_aliases = [
                alias
                for alias in _tokenise_host_patterns(argument)
                if not _is_non_literal_host_pattern(alias)
                and _REPLACEMENT_CHARACTER not in alias
            ]
            current_values = {}
            continue

        if in_match_block or not current_aliases:
            continue

        if keyword_lower == "hostname":
            _set_unless_replaced(current_values, "hostName", argument)
        elif keyword_lower == "user":
            _set_unless_replaced(current_values, "user", argument)
        elif keyword_lower == "port":
            current_values["port"] = _unquote_argument(argument)

    flush_host_block()


def _set_unless_replaced(
    values: Dict[str, Optional[str]], key: str, argument: str
) -> None:
    """Record a value, unless a bad byte was replaced in it.

    The replacement no longer names what ``ssh`` reads, so using it would connect as,
    or to, something else. The key is recorded as ``None`` rather than left out, so
    that :func:`_store_host_block` knows ``ssh`` took a value here and does not let a
    later stanza supply one. The dialog then does not prefill it from the config.
    """
    if key in values:
        # ssh keeps the first value in a stanza, so a later line never replaces it,
        # whether that first value was usable or dropped.
        return
    value = _unquote_argument(argument)
    values[key] = None if _REPLACEMENT_CHARACTER in value else value


def _store_host_block(
    aliases: Iterable[str],
    values: Dict[str, Optional[str]],
    host_by_alias: Dict[str, SshConfigHost],
    dropped: Dict[str, Set[str]],
) -> None:
    port: Optional[int] = None
    raw_port = values.get("port")
    if raw_port is not None:
        try:
            parsed = int(raw_port)
        except ValueError:
            parsed = None
        if parsed is not None and 1 <= parsed <= 65535:
            port = parsed

    for alias in aliases:
        existing = host_by_alias.get(alias)
        dropped_keys = dropped.setdefault(alias, set())
        # OpenSSH uses the first value obtained for each parameter, so a repeated alias
        # only contributes the keywords an earlier stanza left unset, and a keyword an
        # earlier stanza set to a dropped value stays unset.
        host_name = _merge_text(existing, "hostName", values, dropped_keys)
        user = _merge_text(existing, "user", values, dropped_keys)
        host_by_alias[alias] = SshConfigHost(
            host=alias,
            hostName=host_name,
            user=user,
            port=_first_set(existing.port if existing else None, port),
        )
        dropped_keys.update(key for key, value in values.items() if value is None)


def _merge_text(
    existing: Optional[SshConfigHost],
    key: str,
    values: Dict[str, Optional[str]],
    dropped_keys: Set[str],
) -> Optional[str]:
    earlier = getattr(existing, key) if existing else None
    if earlier is not None or key in dropped_keys:
        return earlier
    return values.get(key)


def _first_set(existing: Optional[T], candidate: Optional[T]) -> Optional[T]:
    return existing if existing is not None else candidate


def _unquote_argument(argument: str) -> str:
    """Drop the quoting OpenSSH accepts around a keyword's value.

    ``User "alice"`` connects as ``alice``, so keeping the quotes would prefill the
    dialog with a username no remote host recognises. Only the first token is taken:
    these keywords are single-argument, and OpenSSH rejects a file that supplies two.
    """
    if not argument:
        return argument

    tokens = _split_on_argument_separators(argument)

    return tokens[0] if tokens else ""


def _strip_ssh_config_comment(line: str) -> str:
    """Drop a trailing comment, honouring quotes so a ``#`` inside a value survives.

    As in OpenSSH, ``#`` starts a comment only where a word starts: at the start of the
    line or after a space or tab. ``Host lab#x`` is the alias ``lab#x``, and in
    ``Host lab<CR># note`` the ``#`` is part of the word ``lab<CR>#``. A ``#`` right
    after ``Keyword=`` is handled by :func:`_split_ssh_config_line`.

    The scan below is per character, and the picker re-parses the whole include tree on every
    dialog open, so lines that cannot contain a comment skip it: the loop only ever returns
    early on ``#``, and quote state is discarded afterwards.
    """
    if "#" not in line:
        return line

    in_single = False
    in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif (
            char == "#"
            and not in_single
            and not in_double
            and (index == 0 or line[index - 1] in _ARGUMENT_SEPARATORS)
        ):
            return line[:index]
    return line


def _split_ssh_config_line(line: str) -> tuple[Optional[str], str]:
    """Split ``Keyword value``, ``Keyword=value`` or ``Keyword = value``.

    OpenSSH allows whitespace, a single ``=``, or both between a keyword and its
    argument, so the whole separator has to be consumed at once — splitting on the
    first ``=`` alone reads ``Host = alias`` as the two aliases ``=`` and ``alias``.
    """
    match = _KEYWORD_SEPARATOR_PATTERN.match(line)
    if match is None:
        return None, ""

    # Not stripped: the pattern has consumed the blanks OpenSSH skips, and a U+0085 or
    # form feed left at the start belongs to the first word, as it does for OpenSSH.
    argument = match.group(2)
    if argument.startswith("#"):
        # `Host=#x lab`: the first word starts at the `#`, so the rest is a comment.
        argument = ""
    return match.group(1), argument


def _tokenise_host_patterns(argument: str) -> List[str]:
    """Split a Host argument into the patterns OpenSSH reads, keeping only typeable ones.

    OpenSSH separates patterns with spaces and tabs only, so ``Host lab<U+0085>other``
    is the one pattern ``lab<U+0085>other``. A pattern that is empty or holds a
    character ``str.isprintable`` rejects (other whitespace, a control or format
    character) is not a name to offer in a picker, so it is left out rather than
    offered in pieces.
    """
    if not argument:
        return []

    return [
        pattern
        for pattern in _split_on_argument_separators(argument)
        if pattern and pattern.isprintable()
    ]


def _split_on_argument_separators(argument: str) -> List[str]:
    """Split an argument into words as OpenSSH does: on spaces and tabs, honouring quotes.

    ``shlex.split`` builds a lexer and reads the string a character at a time, and it
    dominated the parse of a large generated config — the sort the module docstring
    anticipates. Arguments carrying no quote or escape character are the overwhelming
    majority and need no lexer, so it is reserved for the rest. Unbalanced quotes fall
    back to the plain split rather than losing the line.
    """
    if any(char in argument for char in _QUOTING_CHARACTERS):
        lexer = shlex.shlex(argument, posix=True)
        lexer.whitespace = _ARGUMENT_SEPARATORS
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            return list(lexer)
        except ValueError:
            pass

    return [word for word in _ARGUMENT_SEPARATOR_RUN.split(argument) if word]


def _is_non_literal_host_pattern(pattern: str) -> bool:
    # Wildcards and negations describe a set of hosts rather than one you can connect
    # to, so neither belongs in a picker of concrete aliases.
    return pattern.startswith("!") or "*" in pattern or "?" in pattern


def _expand_include_paths(argument: str, base_dir: Path) -> List[Path]:
    # Split as OpenSSH does: `Include a.conf<U+0085>b.conf` names one file, not two,
    # and a second word would also be globbed against the SSH directory.
    patterns = _split_on_argument_separators(argument)
    resolved: List[Path] = []
    for pattern in patterns:
        expanded = os.path.expanduser(pattern)
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = base_dir / expanded

        # Globs also match directories, sockets and device nodes; reading one of
        # those would raise per match at best and block the worker at worst.
        matches = sorted(
            match
            for match in (Path(entry) for entry in glob.glob(str(candidate)))
            if match.is_file()
        )
        if matches:
            resolved.extend(matches)
        elif candidate.is_file():
            resolved.append(candidate)

    return resolved
