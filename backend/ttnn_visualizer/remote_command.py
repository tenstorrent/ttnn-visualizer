# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Construction of remote shell commands, and the quoting they depend on.

Every remote command this app runs is executed by a shell on the remote host:
``ssh host cmd arg…`` concatenates the arguments after the target with spaces and
hands the result to the login shell, and ``scp -O`` expands its remote path there
too. So a report path typed into the connection form reaches a shell, and nothing
but quoting stands between a crafted path and arbitrary remote execution.

``RemoteCommand`` exists so that invariant is checked by the type checker rather
than by reviewer attention: the runners take a ``RemoteCommand``, which is built here
and nowhere else. A naive f-string at a call site is a type error.

That check needs the whole package in one invocation, as ``pnpm flask:mypy`` does.
``follow_imports = "skip"`` in ``pyproject.toml`` means a single-file mypy run
resolves imported types to ``Any`` and reports nothing, so the type error only
surfaces when every module is in the checked set.

One thing here is not run by a remote shell: an sftp batch script, which the local
``sftp`` parses by rules of its own. ``sftp_get_batch`` writes the only one this app
sends; a path goes into a batch through it and never through ``remote_arg`` alone.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Union

from ttnn_visualizer.models import RemoteConnection

PathLike = Union[str, Path]


def remote_arg(value: PathLike) -> str:
    """Quote one value for use as a single argument in a remote shell command.

    Deliberately does not route through ``Path``: that would normalise ``/a/`` to
    ``/a`` and ``//a`` to ``/a``, and ``_report_search_command`` manages
    trailing slashes itself because GNU and BSD ``find`` disagree on whether the
    root they echo keeps one.
    """
    return shlex.quote(str(value))


# C0 controls and DEL.
_CONTROL_CHARACTERS = re.compile("[\x00-\x1f\x7f]")

# sftp reads a batch through a 2048-byte buffer, so it takes a longer line in pieces
# and runs what is left over as a command of its own. Held well under that: a path
# long enough to matter is not one a report has, and the margin costs nothing.
SFTP_BATCH_LINE_MAX_BYTES = 2000

# sftp parses bytes, and the rules below are checked on characters, so the two have to
# be the same thing. In UTF-8 they are: no character but a backslash, a quote or a
# control character holds that byte. In Shift-JIS, Big5 or GBK one character can end in
# the byte for a backslash, so a batch written in the locale's encoding would carry one
# these rules never saw. Whatever runs sftp passes this as its ``encoding``.
SFTP_BATCH_ENCODING = "utf-8"


def sftp_batch_arg(value: PathLike) -> str:
    """Quote one path for a line of an sftp batch script, or refuse it.

    sftp parses a batch itself, and not as a shell does, so ``remote_arg`` alone is
    not enough for a name a remote host chose:

    - it reads the batch a line at a time, so a newline in a name starts a new
      command, and a line that starts with ``!`` runs in a shell on this machine;
    - it reads a backslash before a quote as an escaped quote even inside single
      quotes, so a name holding ``\\'`` closes its quoting somewhere else and the
      rest of the name is parsed as further arguments.

    Refusing both leaves names that ``shlex.quote`` and sftp read the same way, as
    long as sftp is sent them in ``SFTP_BATCH_ENCODING``; a name that encoding cannot
    write is refused too.
    Raises ``ValueError`` for a name the batch cannot carry. The length of the whole
    line matters too, so build one with ``sftp_get_batch`` rather than from this.
    """
    text = str(value)
    try:
        text.encode(SFTP_BATCH_ENCODING)
    except UnicodeEncodeError:
        # A name that was not UTF-8 on the remote host arrives holding surrogates.
        raise ValueError(f"not UTF-8 in an sftp batch path: {text!r}") from None
    if _CONTROL_CHARACTERS.search(text):
        raise ValueError(f"control character in an sftp batch path: {text!r}")
    # A trailing backslash would escape the quote that closes the argument.
    if "\\'" in text or text.endswith("\\"):
        raise ValueError(f"backslash before a quote in an sftp batch path: {text!r}")
    return shlex.quote(text)


def sftp_get_batch(remote_path: PathLike, local_path: PathLike) -> str:
    """The sftp batch script that fetches one file, or ``ValueError`` if none is safe.

    The one place a batch is written, because two of the rules are about more than one
    argument:

    - ``get`` globs its remote path and reads a backslash there as an escape, so a
      remote name holding one would fetch a different file. Any backslash in
      ``remote_path`` is refused; ``local_path`` is not globbed.
    - sftp splits a line longer than its buffer and runs the remainder as a new
      command (``SFTP_BATCH_LINE_MAX_BYTES``). Quoting grows a name, five bytes for
      each apostrophe, so the limit is on the line as written, in bytes.
    """
    if "\\" in str(remote_path):
        raise ValueError(f"backslash in a remote sftp path: {str(remote_path)!r}")
    line = f"get {sftp_batch_arg(remote_path)} {sftp_batch_arg(local_path)}"
    line_bytes = len(line.encode(SFTP_BATCH_ENCODING))
    if line_bytes > SFTP_BATCH_LINE_MAX_BYTES:
        raise ValueError(
            f"sftp batch line of {line_bytes} bytes is over the "
            f"{SFTP_BATCH_LINE_MAX_BYTES} byte limit"
        )
    return f"{line}\nquit\n"


def remote_glob_arg(pattern: str) -> str:
    """Shell-quote a remote path while leaving ``*`` free to expand on the host.

    ``shlex.quote`` on the whole pattern would quote the wildcard too, turning a
    glob the caller depends on into a literal filename. Quoting each side of the
    wildcards instead keeps the expansion while closing the quote-escape that a
    hand-rolled ``'{path}'`` leaves open.
    """
    return "*".join(shlex.quote(segment) for segment in pattern.split("*"))


def remote_scp_target(connection: RemoteConnection, remote_path: PathLike) -> str:
    """Build the ``user@host:path`` argument for scp, quoting the path.

    scp splits the argument at the first colon locally and sends the remainder to
    a shell on the remote host, so the path half needs the same quoting as any
    other remote argument even though the whole token is passed through argv.
    """
    return f"{connection.username}@{connection.host}:{remote_arg(remote_path)}"


@dataclass(frozen=True)
class RemoteCommand:
    """A command line ready to be run by a shell on the remote host.

    Build one with :meth:`of` or :meth:`from_shell_fragment`, so a value of this type
    means someone decided how each argument was quoted. The field is private because
    ``RemoteCommand(_command=…)`` would sidestep that decision — nothing in Python can
    forbid it, but a call site reaching for a private name is visible in review.
    """

    _command: str

    def __str__(self) -> str:
        return self._command

    @classmethod
    def of(cls, program: str, *args: PathLike) -> "RemoteCommand":
        """A command whose every argument is quoted as data.

        The right choice whenever the command is a program plus arguments, which
        is most of them. ``shlex.quote`` leaves already-safe tokens such as
        ``-c`` and ``%Y`` untouched, so flags can be passed positionally.
        """
        quoted = " ".join(remote_arg(arg) for arg in args)
        return cls(f"{program} {quoted}" if quoted else program)

    @classmethod
    def from_shell_fragment(cls, fragment: str) -> "RemoteCommand":
        """A command that needs shell syntax the caller has assembled itself.

        For redirections, ``||``, loops and ``find`` expressions, which :meth:`of`
        cannot express because quoting them would strip their meaning. The caller
        is asserting it has already passed every interpolated value through
        :func:`remote_arg` or :func:`remote_glob_arg` — grep for this method to
        review every place that claim is made.
        """
        return cls(fragment)
