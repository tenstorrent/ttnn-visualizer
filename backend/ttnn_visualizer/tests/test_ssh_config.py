# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import logging
from pathlib import Path
from typing import List, Set

import pytest
from ttnn_visualizer.ssh_config import MAX_INCLUDE_DEPTH, load_ssh_config_hosts

SSH_CONFIG_HOSTS_ENDPOINT = "/api/remote/ssh-config-hosts"


def _write_config(tmp_path: Path, text: str, name: str = "config") -> Path:
    """Write an SSH config fixture, stripped so tests can start it on its own line."""
    path = tmp_path / name
    path.write_text(text.strip(), encoding="utf-8")
    return path


def _serve_config(app, monkeypatch, config: Path) -> None:
    """Point the endpoint at a fixture config, with the local-only gate open."""
    app.config["SERVER_MODE"] = False
    monkeypatch.setattr(
        "ttnn_visualizer.views.load_ssh_config_hosts",
        lambda: load_ssh_config_hosts(config),
    )


def _deny_read_bytes(monkeypatch, denied: Path) -> None:
    """Make only ``denied`` unreadable, so unrelated reads still behave normally."""
    original_read_bytes = Path.read_bytes

    def read_bytes(self: Path, *args, **kwargs):
        if self == denied:
            raise PermissionError("nope")
        return original_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


@pytest.fixture
def config_reads(monkeypatch) -> List[Path]:
    """Record each file the parser reads, so Include tests can pin termination.

    Asserting on the resulting host set alone passes whether or not the parser
    revisits files, which is the failure mode these tests exist to catch.
    """
    original_read_bytes = Path.read_bytes
    reads: List[Path] = []

    def recording_read_bytes(self: Path, *args, **kwargs):
        reads.append(self)
        return original_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", recording_read_bytes)
    return reads


def test_load_ssh_config_hosts_missing_file(tmp_path: Path):
    result = load_ssh_config_hosts(tmp_path / "missing-config")
    assert result.configExists is False
    assert result.hosts == []


# Every other test passes config_path explicitly, so the branch production takes — no
# argument, falling back to DEFAULT_SSH_CONFIG_PATH — would otherwise never run. The
# constant is bound from Path.home() at import, so patch the attribute rather than HOME.
def test_load_ssh_config_hosts_defaults_to_the_users_config(
    tmp_path: Path, monkeypatch
):
    config = _write_config(tmp_path, "Host from-default-path")
    monkeypatch.setattr(
        "ttnn_visualizer.ssh_config.DEFAULT_SSH_CONFIG_PATH",
        config,
    )

    result = load_ssh_config_hosts()

    assert result.configExists is True
    assert [host.host for host in result.hosts] == ["from-default-path"]


def test_load_ssh_config_hosts_parses_concrete_hosts(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host *
    User shared

Host work-gpu
    HostName gpu.example.com
    User alice
    Port 2222

Host bastion jump
    HostName bastion.example.com
    User bob

Host "*.internal" ?ingle
    HostName ignored.example.com
""",
    )

    result = load_ssh_config_hosts(config)
    assert result.configExists is True
    hosts = {host.host: host for host in result.hosts}

    assert set(hosts) == {"work-gpu", "bastion", "jump"}
    assert hosts["work-gpu"].hostName == "gpu.example.com"
    assert hosts["work-gpu"].user == "alice"
    assert hosts["work-gpu"].port == 2222
    assert hosts["bastion"].hostName == "bastion.example.com"
    assert hosts["bastion"].user == "bob"
    assert hosts["jump"].hostName == "bastion.example.com"
    assert "?ingle" not in hosts


def test_load_ssh_config_hosts_skips_negated_patterns(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host *.example.com !secret.example.com
    User alice

Host good !bad
    User bob
""",
    )

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"good"}


def test_load_ssh_config_hosts_ignores_identity_file(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host two-keys
    IdentityFile /tmp/first_ed25519
    IdentityFile /tmp/second_ed25519
""",
    )

    hosts = load_ssh_config_hosts(config).hosts
    assert [host.host for host in hosts] == ["two-keys"]
    assert hosts[0].model_dump(exclude_none=True) == {"host": "two-keys"}


def test_load_ssh_config_hosts_include(tmp_path: Path):
    included_dir = tmp_path / "config.d"
    included_dir.mkdir()
    _write_config(
        included_dir,
        """
Host included-host
    HostName included.example.com
    User carol
""",
        name="extra",
    )

    config = _write_config(
        tmp_path,
        f"""
Include {included_dir / "extra"}

Host main
    HostName main.example.com
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"included-host", "main"}
    assert hosts["included-host"].user == "carol"


def test_load_ssh_config_hosts_first_wins_per_keyword_on_duplicate_alias(
    tmp_path: Path,
):
    config = _write_config(
        tmp_path,
        """
Host dup
    User first

Host dup
    User second
    Port 2200
""",
    )

    hosts = load_ssh_config_hosts(config).hosts
    assert len(hosts) == 1
    # OpenSSH keeps the first User it obtains, and takes Port from the later stanza
    # only because the first one never set it.
    assert hosts[0].user == "first"
    assert hosts[0].port == 2200


def test_load_ssh_config_hosts_unquotes_values(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host quoted
    HostName "gpu.example.com"
    User "alice"
    Port "2222"
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert hosts["quoted"].hostName == "gpu.example.com"
    assert hosts["quoted"].user == "alice"
    assert hosts["quoted"].port == 2222


def test_load_ssh_config_hosts_keeps_a_quoted_hash_in_a_value(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host hashed
    HostName "a#b.example.com"
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert hosts["hashed"].hostName == "a#b.example.com"


def test_load_ssh_config_hosts_tolerates_unbalanced_quotes(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host "unclosed
    User "carol
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {'"unclosed'}
    assert hosts['"unclosed'].user == '"carol'


def test_load_ssh_config_hosts_takes_one_token_from_an_unbalanced_value(tmp_path: Path):
    # The fallback for unparseable quoting is a plain whitespace split, so a value the
    # lexer rejects still yields its first token rather than the rest of the line.
    config = _write_config(
        tmp_path,
        """
Host lab
    User "carol smith
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert hosts["lab"].user == '"carol'


def test_load_ssh_config_hosts_existing_but_unreadable(
    tmp_path: Path, monkeypatch, caplog
):
    config = _write_config(tmp_path, "Host lab")
    _deny_read_bytes(monkeypatch, config)

    with caplog.at_level(logging.WARNING):
        result = load_ssh_config_hosts(config)

    assert result.configExists is True
    assert result.hosts == []
    assert "Unable to read SSH config" in caplog.text


_BYTE_ORDER_MARK_BYTES = b"\xef\xbb\xbf"


def _write_with_byte_order_mark(path: Path, text: str) -> Path:
    """``_write_config`` writes plain UTF-8, which can't put a BOM at the start."""
    path.write_bytes(_BYTE_ORDER_MARK_BYTES + text.encode("utf-8"))
    return path


def test_load_ssh_config_hosts_reports_a_byte_order_mark(tmp_path: Path, caplog):
    # The repro from #2719: decoded as UTF-8, the BOM stuck to the first keyword and
    # only `other` was offered, though `ssh` refuses the file for every host.
    config = _write_with_byte_order_mark(
        tmp_path / "config",
        "Host lab\n"
        "    HostName lab.example.com\n"
        "    User alice\n"
        "\n"
        "Host other\n"
        "    HostName other.example.com\n",
    )

    with caplog.at_level(logging.WARNING):
        result = load_ssh_config_hosts(config)

    assert result.configExists is True
    assert result.hosts == []
    assert result.byteOrderMarkFile == str(config)
    assert "byte-order mark" in caplog.text


@pytest.mark.parametrize(
    "after_mark",
    [
        "# comment\nHost lab\n",
        "\nHost lab\n",
        "",
        " Host lab\n",
        "Match all\nHost lab\n",
    ],
    ids=["comment-line", "blank-line", "mark-only", "leading-space", "match-line"],
)
def test_load_ssh_config_hosts_reports_a_byte_order_mark_whatever_follows_it(
    tmp_path: Path, after_mark: str
):
    # OpenSSH 10.2p1 refuses each of these at line 1: neither a comment nor a blank
    # line after the mark makes the file acceptable to it.
    config = _write_with_byte_order_mark(tmp_path / "config", after_mark)

    result = load_ssh_config_hosts(config)

    assert result.hosts == []
    assert result.byteOrderMarkFile == str(config)


@pytest.mark.parametrize(
    "include_line",
    ["Include {included}\n", "Host foo\n    Include {included}\n"],
    ids=["top-level", "under-another-host"],
)
def test_load_ssh_config_hosts_reports_a_byte_order_mark_in_an_include(
    tmp_path: Path, include_line: str
):
    # OpenSSH reads an included file even under a Host block for a different host,
    # and refuses the whole config for every host when that file starts with a BOM.
    included = _write_with_byte_order_mark(
        tmp_path / "extra", "Host included-host\n    User carol\n"
    )
    config = _write_config(
        tmp_path,
        include_line.format(included=included)
        + "\nHost main\n    HostName main.example.com\n",
    )

    result = load_ssh_config_hosts(config)

    assert result.hosts == []
    # Names the file that needs re-saving, not the entry file the user opened.
    assert result.byteOrderMarkFile == str(included)


def test_load_ssh_config_hosts_names_the_first_byte_order_mark_file(tmp_path: Path):
    first = _write_with_byte_order_mark(tmp_path / "a", "Host a-host\n")
    second = _write_with_byte_order_mark(tmp_path / "b", "Host b-host\n")
    config = _write_config(tmp_path, f"Include {first}\nInclude {second}\n")

    result = load_ssh_config_hosts(config)

    assert result.hosts == []
    assert result.byteOrderMarkFile == str(first)


def test_load_ssh_config_hosts_ignores_a_byte_order_mark_after_the_start(
    tmp_path: Path,
):
    config = _write_config(tmp_path, "# note \ufeff here\nHost lab\n")

    result = load_ssh_config_hosts(config)

    assert result.byteOrderMarkFile is None
    assert [host.host for host in result.hosts] == ["lab"]


def test_load_ssh_config_hosts_tolerates_non_utf8_bytes(tmp_path: Path):
    config = tmp_path / "config"
    config.write_bytes(
        b"# Caf\xe9 lab, saved as Latin-1\n"
        b"Host lab\n"
        b"    HostName lab.example.com\n"
        b"    User alice\n"
    )

    result = load_ssh_config_hosts(config)

    assert result.configExists is True
    assert [(host.host, host.hostName, host.user) for host in result.hosts] == [
        ("lab", "lab.example.com", "alice")
    ]


def test_load_ssh_config_hosts_tolerates_non_utf8_bytes_in_an_include(tmp_path: Path):
    included = tmp_path / "extra"
    included.write_bytes(b"# M\xfcller's box\nHost included-host\n    User carol\n")
    config = _write_config(
        tmp_path,
        f"""
Include {included}

Host main
    HostName main.example.com
""",
    )

    result = load_ssh_config_hosts(config)

    assert result.configExists is True
    hosts = {host.host: host for host in result.hosts}
    assert set(hosts) == {"included-host", "main"}
    # The lines after the replaced byte are read intact, not just the stanza header.
    assert hosts["included-host"].user == "carol"


def test_load_ssh_config_hosts_reports_a_byte_order_mark_with_non_utf8_bytes(
    tmp_path: Path,
):
    config = tmp_path / "config"
    config.write_bytes(
        _BYTE_ORDER_MARK_BYTES + b"# Caf\xe9\nHost lab\n    HostName lab.example.com\n"
    )

    result = load_ssh_config_hosts(config)

    assert result.hosts == []
    assert result.byteOrderMarkFile == str(config)


@pytest.mark.parametrize(
    "config_bytes",
    [
        b"Host lab # caf\xe9\n    User alice # caf\xe9\n    Port 2222\n",
        b"# x\xf0\x9f\nHost lab\n    User alice\n",
        b"Host lab # caf\xe9\r\n    User alice # caf\xe9\r\n    Port 2222\r\n",
    ],
    ids=["trailing-comments", "truncated-multibyte-lead", "crlf"],
)
def test_load_ssh_config_hosts_reads_lines_with_a_bad_byte_in_a_comment(
    tmp_path: Path, config_bytes: bytes
):
    config = tmp_path / "config"
    config.write_bytes(config_bytes)

    result = load_ssh_config_hosts(config)

    assert [(host.host, host.user) for host in result.hosts] == [("lab", "alice")]


def test_load_ssh_config_hosts_does_not_split_a_comment_on_a_lone_nel_byte(
    tmp_path: Path,
):
    """A Latin-1 decode would turn 0x85 into U+0085 rather than U+FFFD.

    OpenSSH splits on ``\n`` only, so ``injected`` is never a host to it.
    """
    config = tmp_path / "config"
    config.write_bytes(b"# see the note below\x85 Host injected\nHost lab\n")

    result = load_ssh_config_hosts(config)

    assert {host.host for host in result.hosts} == {"lab"}


def test_load_ssh_config_hosts_drops_tokens_that_a_bad_byte_has_changed(
    tmp_path: Path,
):
    """A replaced byte names something other than what ``ssh`` reads.

    Offering ``b\ufffdro`` would send an alias no stanza matches, or one a wildcard
    stanza matches instead, and prefilling ``m\ufffdller`` would log in as the wrong
    user. Keeping only what the file says unambiguously is the safe reading.
    """
    config = tmp_path / "config"
    config.write_bytes(
        b"Host b\xfcro other\n"
        b"    HostName b\xfccher.example.com\n"
        b"    User m\xfcller\n"
        b"    Port 2222\n"
    )

    result = load_ssh_config_hosts(config)

    assert [
        (host.host, host.hostName, host.user, host.port) for host in result.hosts
    ] == [("other", None, None, 2222)]
    assert "\ufffd" not in result.model_dump_json()


def test_load_ssh_config_hosts_does_not_offer_a_replaced_alias_through_a_wildcard(
    tmp_path: Path,
):
    """``b\ufffdro`` matches ``Host b*``, so offering it would reach the wrong host."""
    config = tmp_path / "config"
    config.write_bytes(
        b"Host b\xfcro\n"
        b"    HostName buero.example.com\n"
        b"\n"
        b"Host b*\n"
        b"    HostName bastion.example.com\n"
    )

    assert load_ssh_config_hosts(config).hosts == []


@pytest.mark.parametrize(
    ("config_bytes", "expected"),
    [
        pytest.param(
            b"Host other\n    User m\xfcller\n\nHost other\n    User fallback\n",
            ("other", None, None),
            id="user-in-a-later-stanza",
        ),
        pytest.param(
            b"Host other\n    HostName b\xfccher.example.com\n\n"
            b"Host other\n    HostName fallback.example.com\n",
            ("other", None, None),
            id="hostname-in-a-later-stanza",
        ),
        pytest.param(
            b"Host other\n    User m\xfcller\n    User fallback\n",
            ("other", None, None),
            id="user-later-in-the-same-stanza",
        ),
        pytest.param(
            b"Host other\n    User m\xfcller\n\nHost other\n    HostName h.example\n"
            b"\nHost other\n    User fallback\n",
            ("other", "h.example", None),
            id="other-keywords-still-merge",
        ),
        pytest.param(
            b"Host other\n    User alice\n\nHost other\n    User m\xfcller\n",
            ("other", None, "alice"),
            id="an-earlier-value-is-kept",
        ),
        pytest.param(
            b"Host other\n    User alice\n    User m\xfcller\n",
            ("other", None, "alice"),
            id="an-earlier-user-in-the-same-stanza-is-kept",
        ),
        pytest.param(
            b"Host other\n    HostName h.example\n    HostName b\xfccher.example.com\n",
            ("other", "h.example", None),
            id="an-earlier-hostname-in-the-same-stanza-is-kept",
        ),
        pytest.param(
            b"Host other\n    User alice\n    User bob\n",
            ("other", None, "alice"),
            id="the-first-of-two-usable-values-is-kept",
        ),
    ],
)
def test_load_ssh_config_hosts_does_not_fill_a_dropped_value_from_a_later_stanza(
    tmp_path: Path, config_bytes: bytes, expected
):
    """``ssh`` keeps the first value it reads, so a dropped one is still taken.

    ``ssh -G -F`` gives ``user m\374ller`` for the first case; filling ``fallback``
    from the later stanza would connect as a user the config never selects for it.
    """
    config = tmp_path / "config"
    config.write_bytes(config_bytes)

    result = load_ssh_config_hosts(config)

    assert [(h.host, h.hostName, h.user) for h in result.hosts] == [expected]


@pytest.mark.parametrize(
    ("included_bytes", "main_fallback"),
    [
        pytest.param(
            b"Host other\n    User m\xfcller\n",
            "Host other\n    User fallback\n",
            id="user",
        ),
        pytest.param(
            b"Host other\n    HostName b\xfccher.example.com\n",
            "Host other\n    HostName fallback.example.com\n",
            id="hostname",
        ),
    ],
)
def test_load_ssh_config_hosts_does_not_fill_a_dropped_value_across_include(
    tmp_path: Path, included_bytes: bytes, main_fallback: str
):
    """A dropped value in an included file still blocks a fallback stanza in the main config."""
    included = tmp_path / "extra"
    included.write_bytes(included_bytes)
    config = _write_config(
        tmp_path,
        f"Include {included}\n\n{main_fallback}",
    )

    result = load_ssh_config_hosts(config)

    assert [(h.host, h.hostName, h.user) for h in result.hosts] == [
        ("other", None, None)
    ]


def test_load_ssh_config_hosts_ignores_match_blocks(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host real
    User real-user

Match host anything
    User matched-user
    HostName matched.example.com
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"real"}
    assert hosts["real"].user == "real-user"
    assert hosts["real"].hostName is None


def test_load_ssh_config_hosts_strips_comments(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
# A whole-line comment
Host commented # trailing comment on the Host line
    User carol # trailing comment on a keyword
    #HostName never.example.com
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"commented"}
    assert hosts["commented"].user == "carol"
    assert hosts["commented"].hostName is None


# Characters `str.splitlines()` and `str.split()` break on that OpenSSH reads as
# ordinary text inside a line and inside a word, as UTF-8 bytes.
_OPENSSH_ORDINARY_CHARACTERS = [
    pytest.param(b"\xc2\x85", id="nel-u0085"),
    pytest.param(b"\xe2\x80\xa8", id="line-separator-u2028"),
    pytest.param(b"\xe2\x80\xa9", id="paragraph-separator-u2029"),
    pytest.param(b"\x0b", id="vertical-tab"),
    pytest.param(b"\x0c", id="form-feed"),
    pytest.param(b"\x1c", id="file-separator"),
    pytest.param(b"\x1d", id="group-separator"),
    pytest.param(b"\x1e", id="record-separator"),
    pytest.param(b"\r", id="lone-carriage-return"),
]


@pytest.mark.parametrize("separator", _OPENSSH_ORDINARY_CHARACTERS)
@pytest.mark.parametrize(
    "before, after",
    [
        pytest.param(
            b"# see the note below",
            b"Host injected\nHost lab\n    User alice\n",
            id="comment-tail",
        ),
        pytest.param(
            b"Host lab\n    User alice",
            b"Host injected\n",
            id="directive-tail",
        ),
    ],
)
def test_load_ssh_config_hosts_splits_lines_on_newline_only(
    tmp_path: Path, separator: bytes, before: bytes, after: bytes
):
    """OpenSSH ends a line at ``\\n`` alone, so ``Host injected`` is never a line.

    Only the host set is pinned here; how the rest of a directive line is split into
    words is covered by the tests that follow. Written with ``write_bytes`` because the
    inputs are bytes; it also pins the bytes read, since ``read_text`` would turn a lone
    ``\\r`` into a line break before any split.
    """
    config = tmp_path / "config"
    config.write_bytes(before + separator + after)

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"lab"}


def test_load_ssh_config_hosts_reads_a_crlf_config(tmp_path: Path):
    config = tmp_path / "config"
    config.write_bytes(
        b"Host lab\r\n"
        b'    HostName "lab.example.com"\r\n'
        b"    # a comment\r\n"
        b"    User alice\r\n"
        b"    Port 2222\r\n"
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"lab"}
    assert hosts["lab"].hostName == "lab.example.com"
    assert hosts["lab"].user == "alice"
    assert hosts["lab"].port == 2222


@pytest.mark.parametrize(
    "separator",
    [*_OPENSSH_ORDINARY_CHARACTERS, pytest.param(b"\xc2\xa0", id="no-break-space")],
)
def test_load_ssh_config_hosts_splits_host_patterns_on_space_and_tab_only(
    tmp_path: Path, separator: bytes
):
    """``Host lab<sep>injected`` is the one pattern ``lab<sep>injected`` to OpenSSH.

    No name a user can type matches it, so neither half is offered.
    """
    config = tmp_path / "config"
    config.write_bytes(
        b"Host lab" + separator + b"injected\n    User alice\nHost real\n"
    )

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"real"}


def test_load_ssh_config_hosts_reads_a_carriage_return_only_config_as_one_line(
    tmp_path: Path,
):
    """OpenSSH reads this whole file as one Host line, split on spaces and tabs.

    Its patterns are ``lab\\r``, ``User``, ``alice\\rHost``, ``other\\r``, ``User``
    and ``bob``. ``ssh -G`` matches ``User`` and ``bob`` (OpenSSH 10.2p1), so the
    picker offers those two, and the following line's ``User zed`` applies to both.
    """
    config = tmp_path / "config"
    config.write_bytes(
        b"Host lab\r    User alice\rHost other\r    User bob\n    User zed\n"
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"User", "bob"}
    assert hosts["bob"].user == "zed"


@pytest.mark.parametrize(
    "line, expected",
    [
        pytest.param(b"Host a\tb  c\n", {"a", "b", "c"}, id="unquoted-tab"),
        pytest.param("Host café\n".encode(), {"café"}, id="printable-non-ascii"),
        pytest.param(
            b'Host "a b"\tc "lab\xc2\x85injected"\n', {"a b", "c"}, id="quoted-nel"
        ),
        # Quoting sends the argument through the lexer, whose default whitespace
        # would split on this carriage return.
        pytest.param(b'Host "a b" lab\rinjected\n', {"a b"}, id="quoted-lone-cr"),
        # Unbalanced quotes fall back to the plain split, which must still split on
        # spaces and tabs only.
        pytest.param(
            b'Host "unclosed lab\xc2\x85injected\n',
            {'"unclosed'},
            id="unbalanced-quote-nel",
        ),
    ],
)
def test_load_ssh_config_hosts_splits_host_patterns_like_openssh(
    tmp_path: Path, line: bytes, expected: Set[str]
):
    config = tmp_path / "config"
    config.write_bytes(line)

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == expected


# A carriage return does end a keyword in OpenSSH, so it is left out here.
_KEYWORD_ORDINARY_CHARACTERS = [
    param
    for param in _OPENSSH_ORDINARY_CHARACTERS
    if param.id != "lone-carriage-return"
]


@pytest.mark.parametrize("separator", _KEYWORD_ORDINARY_CHARACTERS)
def test_load_ssh_config_hosts_keeps_an_ordinary_character_in_the_keyword(
    tmp_path: Path, separator: bytes
):
    """``Host<sep>lab`` and ``HostName<sep>evil`` are unknown keywords to OpenSSH."""
    config = tmp_path / "config"
    config.write_bytes(
        b"Host" + separator + b"injected\n"
        b"Host lab\n"
        b"    HostName" + separator + b"evil.example.com\n"
        b"    User" + separator + b"mallory\n"
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"lab"}
    assert hosts["lab"].hostName is None
    assert hosts["lab"].user is None


@pytest.mark.parametrize(
    "separator",
    [
        *_KEYWORD_ORDINARY_CHARACTERS,
        pytest.param(b"\xc2\xa0", id="no-break-space"),
        pytest.param(b"\xe2\x80\x83", id="em-space-u2003"),
    ],
)
@pytest.mark.parametrize("keyword", [b"Host", b"Match"])
def test_load_ssh_config_hosts_closes_the_open_stanza_at_a_keyword_holding_whitespace(
    tmp_path: Path, separator: bytes, keyword: bytes
):
    """A broken ``Host`` or ``Match`` line must not hand its values to the stanza above."""
    config = tmp_path / "config"
    config.write_bytes(
        b"Host a\n"
        b"    HostName a.example.com\n" + keyword + separator + b"b\n"
        b"    HostName b.example.com\n"
        b"    User mallory\n"
        b"Host c\n"
        b"    User carol\n"
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"a", "c"}
    assert hosts["a"].hostName == "a.example.com"
    assert hosts["a"].user is None
    assert hosts["c"].user == "carol"


def test_load_ssh_config_hosts_ends_a_keyword_at_a_carriage_return(tmp_path: Path):
    # `ssh -G` reads `Host<CR>lab` as `Host lab` (OpenSSH 10.2p1).
    config = tmp_path / "config"
    config.write_bytes(b"Host\rlab\n    User\ralice\n")

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"lab"}
    assert hosts["lab"].user == "alice"


@pytest.mark.parametrize("separator", _OPENSSH_ORDINARY_CHARACTERS)
def test_load_ssh_config_hosts_reads_an_include_argument_like_openssh(
    tmp_path: Path, separator: bytes
):
    """``Include a.conf<sep>b.conf`` names one file, which does not exist."""
    (tmp_path / "a.conf").write_text("Host from-a\n", encoding="utf-8")
    (tmp_path / "b.conf").write_text("Host from-b\n", encoding="utf-8")
    config = tmp_path / "config"
    config.write_bytes(b"Include a.conf" + separator + b"b.conf\nHost real\n")

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"real"}


def test_load_ssh_config_hosts_skips_an_empty_quoted_alias(tmp_path: Path):
    config = _write_config(tmp_path, 'Host "" lab')

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"lab"}


_LEADING_ORDINARY_CHARACTERS = [
    *_KEYWORD_ORDINARY_CHARACTERS,
    pytest.param(b"\xc2\xa0", id="no-break-space"),
]


@pytest.mark.parametrize("separator", _LEADING_ORDINARY_CHARACTERS)
@pytest.mark.parametrize("gap", [b" ", b"=", b" = "])
def test_load_ssh_config_hosts_keeps_a_leading_character_in_the_first_word(
    tmp_path: Path, separator: bytes, gap: bytes
):
    """``Host <VT>lab`` is the alias ``<VT>lab`` to OpenSSH, so ``ssh lab`` matches none.

    The parts of the line before and after the gap are written as they are, so the
    character is the first thing after the blanks and ``=`` OpenSSH skips.
    """
    config = tmp_path / "config"
    config.write_bytes(b"Host" + gap + separator + b"lab\n    User alice\nHost real\n")

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"real"}


@pytest.mark.parametrize("separator", _LEADING_ORDINARY_CHARACTERS)
def test_load_ssh_config_hosts_reads_a_value_as_one_word_as_openssh_does(
    tmp_path: Path, separator: bytes
):
    """``ssh -G`` reports ``user <VT>alice`` and ``hostname a<VT>b`` for these lines."""
    config = tmp_path / "config"
    config.write_bytes(
        b"Host lab\n"
        b"    User " + separator + b"alice\n"
        b"    HostName a" + separator + b"b.example.com\n"
    )

    character = separator.decode("utf-8")
    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert hosts["lab"].user == character + "alice"
    assert hosts["lab"].hostName == "a" + character + "b.example.com"


@pytest.mark.parametrize(
    "separator",
    [*_LEADING_ORDINARY_CHARACTERS, pytest.param(b"\r", id="carriage-return")],
)
@pytest.mark.parametrize(
    "tail", [pytest.param(b' "c"', id="quoted"), pytest.param(b' "c', id="unbalanced")]
)
def test_load_ssh_config_hosts_reads_a_quoted_value_as_openssh_does(
    tmp_path: Path, separator: bytes, tail: bytes
):
    """Quoting sends a value through the lexer, which must split on spaces and tabs only."""
    config = tmp_path / "config"
    config.write_bytes(b"Host lab\n    User a" + separator + b"b" + tail + b"\n")

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert hosts["lab"].user == "a" + separator.decode("utf-8") + "b"


@pytest.mark.parametrize("separator", _LEADING_ORDINARY_CHARACTERS)
def test_load_ssh_config_hosts_keeps_a_leading_character_in_an_include_path(
    tmp_path: Path, separator: bytes
):
    (tmp_path / "a.conf").write_text("Host from-a\n", encoding="utf-8")
    config = tmp_path / "config"
    config.write_bytes(b"Include " + separator + b"a.conf\nHost real\n")

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"real"}


@pytest.mark.parametrize(
    "text, expected",
    [
        pytest.param(b"Host lab#x\n", {"lab#x"}, id="hash-inside-a-word"),
        pytest.param(b"Host lab\t#x\n", {"lab"}, id="hash-after-a-tab"),
        pytest.param(b"Host=#x lab\nHost real\n", {"real"}, id="hash-after-equals"),
        pytest.param(
            b"Host =#x lab\nHost real\n", {"real"}, id="hash-after-space-equals"
        ),
        pytest.param(
            b"Host = #x lab\nHost real\n", {"real"}, id="hash-after-spaced-equals"
        ),
        # The first word is `<VT>#x`, so `lab` is a second pattern, not a comment.
        pytest.param(b"Host=\x0b#x lab\n", {"lab"}, id="hash-after-a-vertical-tab"),
        # OpenSSH's words here are `lab<CR>#`, `comment<CR>Host` and `other`
        # (`ssh -G other` matches; `ssh -G lab` does not).
        pytest.param(
            b"Host lab\r# comment\rHost other\n", {"other"}, id="hash-after-a-cr"
        ),
    ],
)
def test_load_ssh_config_hosts_starts_a_comment_only_where_a_word_starts(
    tmp_path: Path, text: bytes, expected: Set[str]
):
    config = tmp_path / "config"
    config.write_bytes(text)

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == expected


def test_load_ssh_config_hosts_parses_keyword_equals_value(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host=eq-host
    HostName=eq.example.com
    User=eq-user
    Port=2200
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"eq-host"}
    assert hosts["eq-host"].hostName == "eq.example.com"
    assert hosts["eq-host"].user == "eq-user"
    assert hosts["eq-host"].port == 2200


def test_load_ssh_config_hosts_parses_keyword_spaced_equals_value(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host = spaced-host
    HostName = spaced.example.com
    User = spaced-user
    Port = 2201
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"spaced-host"}
    assert hosts["spaced-host"].hostName == "spaced.example.com"
    assert hosts["spaced-host"].user == "spaced-user"
    assert hosts["spaced-host"].port == 2201


def test_load_ssh_config_hosts_keeps_equals_inside_a_value(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host odd
    HostName a=b.example.com
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert hosts["odd"].hostName == "a=b.example.com"


def test_load_ssh_config_hosts_include_inside_host_keeps_later_keywords(tmp_path: Path):
    included = _write_config(
        tmp_path,
        """
Host included-host
    User carol
""",
        name="common",
    )

    config = _write_config(
        tmp_path,
        f"""
Host outer
    User outer-user
    Include {included}
    HostName outer.example.com
    Port 2201
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"outer", "included-host"}
    assert hosts["outer"].user == "outer-user"
    assert hosts["outer"].hostName == "outer.example.com"
    assert hosts["outer"].port == 2201
    assert hosts["included-host"].user == "carol"


def test_load_ssh_config_hosts_include_relative_glob(tmp_path: Path):
    included_dir = tmp_path / "conf.d"
    included_dir.mkdir()
    _write_config(included_dir, "Host one\n    User u1", name="one")
    _write_config(included_dir, "Host two\n    User u2", name="two")

    config = _write_config(
        tmp_path,
        """
Include conf.d/*

Host main
    HostName main.example.com
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"one", "two", "main"}


def test_load_ssh_config_hosts_nested_include_resolves_against_the_entry_directory(
    tmp_path: Path,
):
    # ssh_config(5): a relative Include is read from the SSH directory of the config
    # the read started from, so a directive nested one level down still resolves
    # alongside the entry file rather than beside the file containing it.
    included_dir = tmp_path / "conf.d"
    included_dir.mkdir()
    _write_config(included_dir, "Include sibling\n\nHost nested", name="one")
    _write_config(included_dir, "Host beside-the-nested-file", name="sibling")
    _write_config(tmp_path, "Host beside-the-entry-file", name="sibling")

    config = _write_config(tmp_path, "Include conf.d/one")

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"nested", "beside-the-entry-file"}


def test_load_ssh_config_hosts_include_expands_a_home_relative_glob(
    tmp_path: Path, monkeypatch
):
    # `Include ~/.ssh/config.d/*` is the form real configs use, and the only reason
    # the include expansion calls expanduser at all.
    ssh_dir = tmp_path / ".ssh"
    included_dir = ssh_dir / "config.d"
    included_dir.mkdir(parents=True)
    _write_config(included_dir, "Host home-relative\n    User u1", name="one")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    config = _write_config(ssh_dir, "Include ~/.ssh/config.d/*")

    hosts = {host.host for host in load_ssh_config_hosts(config).hosts}
    assert hosts == {"home-relative"}


def test_load_ssh_config_hosts_include_glob_skips_directories(tmp_path: Path, caplog):
    included_dir = tmp_path / "conf.d"
    included_dir.mkdir()
    (included_dir / "nested").mkdir()
    _write_config(included_dir, "Host one\n    User u1", name="one")

    config = _write_config(tmp_path, "Include conf.d/*")

    with caplog.at_level(logging.WARNING):
        hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}

    assert set(hosts) == {"one"}
    assert caplog.records == []


def test_load_ssh_config_hosts_include_cycle_terminates(
    tmp_path: Path, caplog, config_reads: List[Path]
):
    first = tmp_path / "config"
    second = tmp_path / "other"
    first.write_text(f"Include {second}\n\nHost first", encoding="utf-8")
    second.write_text(f"Include {first}\n\nHost second", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        hosts = {host.host for host in load_ssh_config_hosts(first).hosts}

    assert hosts == {"first", "second"}
    # Each file once: re-entering the cycle until the depth cap bites would still
    # produce these hosts, so only the read count distinguishes the two.
    assert len(config_reads) == 2
    assert caplog.records == []


def test_load_ssh_config_hosts_self_matching_include_glob_terminates(
    tmp_path: Path, caplog, config_reads: List[Path]
):
    included_dir = tmp_path / "conf.d"
    included_dir.mkdir()
    part_count = 5
    for index in range(part_count):
        (included_dir / f"part{index}").write_text(
            f"Include {included_dir}/*\n\nHost part{index}", encoding="utf-8"
        )

    config = _write_config(tmp_path, f"Include {included_dir}/*")

    with caplog.at_level(logging.WARNING):
        hosts = {host.host for host in load_ssh_config_hosts(config).hosts}

    assert hosts == {f"part{index}" for index in range(part_count)}
    assert len(config_reads) == part_count + 1
    assert caplog.records == []


def test_load_ssh_config_hosts_stops_at_max_include_depth(tmp_path: Path, caplog):
    # One distinct file per depth level, one level deeper than the cap, so the last
    # file is refused by the depth guard rather than by the already-visited guard.
    chain = [tmp_path / f"config{index}" for index in range(MAX_INCLUDE_DEPTH + 2)]
    for index, path in enumerate(chain):
        include = f"Include {chain[index + 1]}\n" if index + 1 < len(chain) else ""
        path.write_text(f"{include}Host depth{index}\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        hosts = {host.host for host in load_ssh_config_hosts(chain[0]).hosts}

    assert hosts == {f"depth{index}" for index in range(MAX_INCLUDE_DEPTH + 1)}
    assert "Include depth exceeded" in caplog.text


def test_load_ssh_config_hosts_rejects_out_of_range_ports(tmp_path: Path):
    config = _write_config(
        tmp_path,
        """
Host not-a-number
    Port notanumber

Host zero
    Port 0

Host too-large
    Port 70000
""",
    )

    hosts = {host.host: host for host in load_ssh_config_hosts(config).hosts}
    assert set(hosts) == {"not-a-number", "zero", "too-large"}
    assert all(host.port is None for host in hosts.values())


def test_ssh_config_hosts_endpoint_omits_absent_fields(
    app, client, tmp_path: Path, monkeypatch
):
    _serve_config(app, monkeypatch, _write_config(tmp_path, "Host bare"))

    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)

    assert response.status_code == 200
    assert response.get_json() == {"configExists": True, "hosts": [{"host": "bare"}]}


def test_ssh_config_hosts_endpoint_returns_hosts(
    app, client, tmp_path: Path, monkeypatch
):
    config = _write_config(
        tmp_path,
        """
Host lab
    HostName lab.example.com
    User dave
    Port 22
    IdentityFile ~/.ssh/lab_ed25519
""",
    )
    _serve_config(app, monkeypatch, config)

    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)

    assert response.status_code == 200
    payload = response.get_json()
    assert payload == {
        "configExists": True,
        "hosts": [
            {
                "host": "lab",
                "hostName": "lab.example.com",
                "user": "dave",
                "port": 22,
            }
        ],
    }
    assert "identityFile" not in payload["hosts"][0]


def test_ssh_config_hosts_endpoint_existing_but_unreadable(
    app, client, tmp_path: Path, monkeypatch
):
    config = _write_config(tmp_path, "Host lab")
    _deny_read_bytes(monkeypatch, config)
    _serve_config(app, monkeypatch, config)

    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)

    assert response.status_code == 200
    # An unreadable config still answers 200 rather than erroring; the empty host list
    # is what hides the picker.
    assert response.get_json() == {"configExists": True, "hosts": []}


def test_ssh_config_hosts_endpoint_reports_a_byte_order_mark(
    app, client, tmp_path: Path, monkeypatch
):
    config = _write_with_byte_order_mark(tmp_path / "config", "Host lab\n")
    _serve_config(app, monkeypatch, config)

    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)

    assert response.status_code == 200
    assert response.get_json() == {
        "configExists": True,
        "hosts": [],
        "byteOrderMarkFile": str(config),
    }


def test_ssh_config_hosts_endpoint_tolerates_non_utf8_bytes(
    app, client, tmp_path: Path, monkeypatch
):
    config = tmp_path / "config"
    config.write_bytes(
        b"# Caf\xe9 lab, saved as Latin-1\nHost lab\n    HostName lab.example.com\n"
    )
    _serve_config(app, monkeypatch, config)

    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)

    assert response.status_code == 200
    assert response.get_json() == {
        "configExists": True,
        "hosts": [{"host": "lab", "hostName": "lab.example.com"}],
    }


def test_ssh_config_hosts_endpoint_missing_config(
    app, client, tmp_path: Path, monkeypatch
):
    _serve_config(app, monkeypatch, tmp_path / "missing")

    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)

    assert response.status_code == 200
    assert response.get_json() == {"configExists": False, "hosts": []}


def test_ssh_config_hosts_endpoint_forbidden_in_server_mode(app, client):
    assert app.config["SERVER_MODE"] is True
    response = client.get(SSH_CONFIG_HOSTS_ENDPOINT)
    assert response.status_code == 403
