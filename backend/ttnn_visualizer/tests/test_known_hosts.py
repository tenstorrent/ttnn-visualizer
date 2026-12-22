# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import subprocess
import sys
from http import HTTPStatus
from pathlib import Path

import pytest
from ttnn_visualizer import known_hosts
from ttnn_visualizer.enums import HostKeyIssue
from ttnn_visualizer.exceptions import UnreadableSshConfigValue
from ttnn_visualizer.known_hosts import (
    append_host_keys,
    host_key_fingerprint,
    known_hosts_entry_name,
    rekey_host_line,
    resolve_ssh_target,
    scan_host_keys,
    search_known_hosts,
)
from ttnn_visualizer.models import HostKeyOffer, HostKeyTarget

HOST_KEY_ENDPOINT = "/api/remote/host-key"
HOST_KEY_TRUST_ENDPOINT = "/api/remote/host-key/trust"

# Real GitHub host keys, kept with the fingerprints `ssh-keygen -l` prints for them so
# the pure fingerprint computation is pinned against OpenSSH rather than against itself.
ED25519_BLOB = "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
ED25519_FINGERPRINT = "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"
ECDSA_BLOB = (
    "AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwF"
    "B9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg="
)
ECDSA_FINGERPRINT = "SHA256:p2QAMXNIC1TJYWeIOttrVc98/R1BUFWu3/LiyKgUfQM"

SCAN_HOST = "gpu-host-05"
SCAN_PORT = 45985
SCAN_ENTRY = f"[{SCAN_HOST}]:{SCAN_PORT}"


def _target(**overrides) -> HostKeyTarget:
    return HostKeyTarget(
        **{"host": SCAN_HOST, "port": SCAN_PORT, "identityFile": None, **overrides}
    )


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    """A finished OpenSSH tool. Bytes, as the module captures them and decodes itself."""
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=stdout.encode(),
        stderr=stderr.encode(),
    )


def _offer_line(blob: str = ED25519_BLOB, entry: str = SCAN_ENTRY) -> str:
    key_type = "ssh-ed25519" if blob == ED25519_BLOB else "ecdsa-sha2-nistp256"
    return f"{entry} {key_type} {blob}"


# `ssh-keygen -F` stdout as OpenSSH 9.9p2 writes it: a `# Host … found: line N` comment
# before every matched line, with `CA` or `REVOKED` appended for a marker line and nothing
# at all for a pin. Kept verbatim rather than paraphrased — the whole failure this guards
# was a parser that treated OpenSSH's output as tidier than it is.
_CERT_AUTHORITY_STDOUT = (
    f"# Host {SCAN_ENTRY} found: line 1 CA\n"
    f"@cert-authority * ssh-ed25519 {ED25519_BLOB}\n"
)
_REVOKED_STDOUT = (
    f"# Host {SCAN_ENTRY} found: line 5 REVOKED\n"
    f"@revoked {SCAN_ENTRY} ssh-ed25519 {ED25519_BLOB}\n"
)


def _patch_run(monkeypatch, handler):
    """Route `subprocess.run` in this module by the program being invoked."""
    monkeypatch.setattr("ttnn_visualizer.known_hosts.subprocess.run", handler)


def _patch_raw_programs(monkeypatch, outputs):
    """Answer each OpenSSH tool from a real child that writes raw bytes.

    ``outputs`` maps a program name to its stdout bytes, or to a
    ``(stdout, stderr, returncode)`` tuple. The real `subprocess.run` carries the
    bytes, so the module's own decoding is what is tested, separators and all. Returns
    the keyword arguments each call was made with, keyed by program.
    """
    real_run = subprocess.run
    seen: dict = {}

    def run_emitting_raw_bytes(argv, *args, **kwargs):
        program = argv[0]
        assert program in outputs, f"unexpected command {argv!r}"
        seen.setdefault(program, []).append(kwargs)
        output = outputs[program]
        stdout, stderr, returncode = (
            output if isinstance(output, tuple) else (output, b"", 0)
        )
        child = (
            f"import sys; sys.stdout.buffer.write({stdout!r}); "
            f"sys.stderr.buffer.write({stderr!r}); sys.exit({returncode})"
        )
        return real_run([sys.executable, "-c", child], *args, **kwargs)

    _patch_run(monkeypatch, run_emitting_raw_bytes)
    return seen


def _record_argv(monkeypatch):
    """Wrap the patched `subprocess.run`, returning each call's argv keyed by program."""
    import ttnn_visualizer.known_hosts as known_hosts_module

    patched_run = known_hosts_module.subprocess.run
    argvs: dict = {}

    def recording_run(argv, *args, **kwargs):
        argvs.setdefault(argv[0], []).append(list(argv))
        return patched_run(argv, *args, **kwargs)

    _patch_run(monkeypatch, recording_run)
    return argvs


@pytest.fixture
def latin1_filesystem(monkeypatch):
    """The module's `os.fsdecode` as a Linux host with a Latin-1 locale has it."""
    monkeypatch.setattr(
        "ttnn_visualizer.known_hosts.os.fsdecode", lambda raw: raw.decode("latin-1")
    )


def _patch_ssh_g_raw(monkeypatch, raw: bytes):
    """Answer `ssh -G` from a real child that writes ``raw`` to stdout, bytes and all."""
    return _patch_raw_programs(monkeypatch, {"ssh": raw})


@pytest.fixture(autouse=True)
def isolated_known_hosts(monkeypatch, tmp_path):
    """Keep every test in this module away from the real ``~/.ssh/known_hosts``.

    ``append_host_keys`` and ``search_known_hosts`` fall back to
    ``DEFAULT_KNOWN_HOSTS_PATH`` when given no path, and the trust endpoint reaches
    ``append_host_keys`` for real. One test that forgets to stub it would otherwise
    append host keys to the developer's own security-sensitive file — so this is pinned
    for the module rather than remembered per test. Both functions read the module
    global at call time, so patching it is enough.
    """
    isolated = tmp_path / "isolated_ssh" / "known_hosts"
    monkeypatch.setattr(
        "ttnn_visualizer.known_hosts.DEFAULT_KNOWN_HOSTS_PATH", isolated
    )
    return isolated


def _resolved(**overrides):
    """A `ResolvedSshTarget` whose fields differ from the payload unless overridden."""
    from ttnn_visualizer.known_hosts import ResolvedSshTarget

    fields = {
        "requested_host": SCAN_HOST,
        "username": None,
        "scan_host": SCAN_HOST,
        "scan_port": SCAN_PORT,
        "entry_name": SCAN_ENTRY,
        "is_proxied": False,
        "known_hosts_files": (Path("/home/u/.ssh/known_hosts"),),
        "write_target": Path("/home/u/.ssh/known_hosts"),
    }
    fields.update(overrides)
    return ResolvedSshTarget(**fields)


class TestFingerprints:
    @pytest.mark.parametrize(
        "blob,expected",
        [(ED25519_BLOB, ED25519_FINGERPRINT), (ECDSA_BLOB, ECDSA_FINGERPRINT)],
    )
    def test_the_fingerprint_matches_what_ssh_keygen_prints(self, blob, expected):
        assert host_key_fingerprint(blob) == expected

    @pytest.mark.parametrize("blob", ["not base64!", "", "===="])
    def test_an_unreadable_blob_has_no_fingerprint(self, blob):
        assert host_key_fingerprint(blob) is None


class TestEntryNames:
    def test_the_default_port_is_keyed_on_the_bare_host(self):
        assert known_hosts_entry_name("h", 22) == "h"

    def test_any_other_port_is_keyed_in_brackets(self):
        assert known_hosts_entry_name("h", 2222) == "[h]:2222"


class TestResolvingTheTarget:
    def test_config_resolves_both_the_hostname_and_the_port(self, monkeypatch):
        """`ssh -G` answers with the stanza's HostName *and* Port.

        Taking only the hostname would key the entry on the port the user typed, which
        is not the port OpenSSH connects to.
        """
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout="user git\nhostname ssh.github.com\nport 443\n"
            ),
        )

        resolved = resolve_ssh_target(_target(port=22))

        assert resolved.scan_host == "ssh.github.com"
        assert resolved.scan_port == 443
        assert resolved.entry_name == "[ssh.github.com]:443"
        assert resolved.alias == SCAN_HOST

    def test_a_host_key_alias_wins_over_the_resolved_name(self, monkeypatch):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout="hostname 10.0.0.1\nport 22\nhostkeyalias lab-key\n"
            ),
        )

        assert resolve_ssh_target(_target()).entry_name == "lab-key"

    def test_a_jump_host_is_reported_as_proxied(self, monkeypatch):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout="hostname internal.example\nport 22\nproxyjump lab\n"
            ),
        )

        assert resolve_ssh_target(_target()).is_proxied is True

    def test_an_unset_proxy_command_is_not_proxied(self, monkeypatch):
        """`ssh -G` spells "no ProxyCommand" as the literal string "none"."""
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout="hostname h\nport 22\nproxycommand none\n"
            ),
        )

        assert resolve_ssh_target(_target()).is_proxied is False

    def test_a_repeated_keyword_keeps_the_first_value(self, monkeypatch):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(stdout="hostname first\nhostname second\n"),
        )

        assert resolve_ssh_target(_target()).scan_host == "first"

    def test_an_identity_file_skips_resolution_entirely(self, monkeypatch):
        """With `-F os.devnull` the connection reads no config, so nor do we.

        Running `ssh -G` here would resolve an alias the real connection never resolves,
        and record the key under a name it will not look up.
        """

        def fail(*args, **kwargs):
            raise AssertionError("ssh -G must not run when an identity file is set")

        _patch_run(monkeypatch, fail)

        resolved = resolve_ssh_target(_target(identityFile="/home/u/.ssh/id_ed25519"))

        assert resolved.scan_host == SCAN_HOST
        assert resolved.scan_port == SCAN_PORT
        assert resolved.entry_name == SCAN_ENTRY
        assert resolved.alias is None

    def test_an_identity_file_still_searches_every_default_known_hosts_file(
        self, monkeypatch, isolated_known_hosts
    ):
        """`-F os.devnull` drops the config, not OpenSSH's default files, global ones included."""
        resolved = resolve_ssh_target(_target(identityFile="/home/u/.ssh/id_ed25519"))

        assert resolved.known_hosts_files == (
            isolated_known_hosts,
            Path.home() / ".ssh" / "known_hosts2",
            Path("/etc/ssh/ssh_known_hosts"),
            Path("/etc/ssh/ssh_known_hosts2"),
        )
        # Only ever the user's own file: the global ones are the administrator's.
        assert resolved.write_target == isolated_known_hosts

    def test_the_port_flag_is_passed_only_for_a_non_default_port(self, monkeypatch):
        """Mirrors `SSHClient._build_base_ssh_cmd`: `-p` only when the port isn't 22.

        Passing it unconditionally would override a stanza's own `Port`, so the resolved
        target would disagree with the connection's.
        """
        argv_seen = []

        def record(argv, *args, **kwargs):
            argv_seen.append(argv)
            return _completed(stdout="hostname h\nport 22\n")

        _patch_run(monkeypatch, record)

        resolve_ssh_target(_target(port=22))
        resolve_ssh_target(_target(port=2222))

        assert "-p" not in argv_seen[0]
        assert argv_seen[1][argv_seen[1].index("-p") + 1] == "2222"

    def test_a_failed_resolution_falls_back_to_what_was_typed(self, monkeypatch):
        _patch_run(monkeypatch, lambda *a, **k: _completed(returncode=255))

        resolved = resolve_ssh_target(_target())

        assert resolved.scan_host == SCAN_HOST
        assert resolved.entry_name == SCAN_ENTRY


class TestScanningHostKeys:
    def test_banner_comments_on_stdout_are_not_read_as_keys(self, monkeypatch):
        """`ssh-keyscan` writes its `# host:port SSH-2.0-…` banner to stdout, not stderr."""
        stdout = (
            f"# {SCAN_HOST}:{SCAN_PORT} SSH-2.0-OpenSSH_9.6\n"
            f"{_offer_line(ED25519_BLOB)}\n"
            f"# {SCAN_HOST}:{SCAN_PORT} SSH-2.0-OpenSSH_9.6\n"
            f"{_offer_line(ECDSA_BLOB)}\n"
        )
        _patch_run(monkeypatch, lambda *a, **k: _completed(stdout=stdout))

        offers = scan_host_keys(SCAN_HOST, SCAN_PORT)

        assert [offer.keyType for offer in offers] == [
            "ssh-ed25519",
            "ecdsa-sha2-nistp256",
        ]
        assert [offer.fingerprint for offer in offers] == [
            ED25519_FINGERPRINT,
            ECDSA_FINGERPRINT,
        ]
        # The line is echoed back verbatim so trusting appends what OpenSSH would.
        assert offers[0].line == _offer_line(ED25519_BLOB)

    def test_a_zero_exit_with_no_keys_is_a_failure_not_an_empty_host(self, monkeypatch):
        """`ssh-keyscan` exits 0 even when every lookup failed.

        Judging success by the status code would report "this host offers no keys" for a
        name that does not resolve, and the trust flow would then append nothing while
        looking like it worked.
        """
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout="",
                stderr=f"getaddrinfo {SCAN_HOST}: nodename nor servname provided\n",
                returncode=0,
            ),
        )

        assert scan_host_keys(SCAN_HOST, SCAN_PORT) == []

    def test_a_key_that_cannot_be_fingerprinted_is_dropped(self, monkeypatch):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout=f"{SCAN_ENTRY} ssh-ed25519 not-base64!\n"
            ),
        )

        assert scan_host_keys(SCAN_HOST, SCAN_PORT) == []

    def test_a_timeout_yields_no_offers(self, monkeypatch):
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="ssh-keyscan", timeout=1)

        _patch_run(monkeypatch, timeout)

        assert scan_host_keys(SCAN_HOST, SCAN_PORT) == []


class TestSearchingKnownHosts:
    def test_a_found_entry_reports_its_lines_and_location(self, monkeypatch):
        stdout = (
            f"# Host {SCAN_ENTRY} found: line 7 \n" f"{_offer_line(ED25519_BLOB)}\n"
        )
        _patch_run(monkeypatch, lambda *a, **k: _completed(stdout=stdout))

        match = search_known_hosts(SCAN_ENTRY, [Path("/home/u/.ssh/known_hosts")])

        assert bool(match) is True
        assert match.location == "/home/u/.ssh/known_hosts:7"

    def test_exit_one_means_nothing_is_recorded(self, monkeypatch):
        _patch_run(monkeypatch, lambda *a, **k: _completed(returncode=1))

        assert bool(search_known_hosts(SCAN_ENTRY)) is False

    def test_exit_two_five_five_means_there_is_no_file(self, monkeypatch):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                returncode=255, stderr="Cannot stat: No such file or directory"
            ),
        )

        assert bool(search_known_hosts(SCAN_ENTRY)) is False

    def test_an_entry_matches_by_key_material_not_by_host_field(self, monkeypatch):
        """The host field differs between a scan and a stored entry under HostKeyAlias.

        Comparing whole lines would then call an already-trusted key "changed".
        """
        stdout = f"# Host x found: line 1 \nlab-key ssh-ed25519 {ED25519_BLOB}\n"
        _patch_run(monkeypatch, lambda *a, **k: _completed(stdout=stdout))

        match = search_known_hosts("lab-key")

        assert match.matches_any([_offer_line(ED25519_BLOB)]) is True
        assert match.matches_any([_offer_line(ECDSA_BLOB)]) is False

    def test_a_cert_authority_stanza_is_not_a_recorded_host_key(self, monkeypatch):
        """`@cert-authority *` is reported as a hit for every hostname there is.

        Counting it as a pin made a CA in `known_hosts` — GitHub's, or a corporate one —
        turn every unknown host into a key that had supposedly changed: #1855's dead end
        with a man-in-the-middle warning attached.
        """
        _patch_run(
            monkeypatch, lambda *a, **k: _completed(stdout=_CERT_AUTHORITY_STDOUT)
        )

        match = search_known_hosts(SCAN_ENTRY)

        assert bool(match) is False
        assert match.lines == []
        assert match.revoked_lines == []

    def test_a_pin_beside_a_cert_authority_reports_the_pin_and_its_own_line(
        self, monkeypatch
    ):
        """The CA is matched first, so reading the first comment pointed at the wrong line."""
        stdout = _CERT_AUTHORITY_STDOUT + (
            f"# Host {SCAN_ENTRY} found: line 4 \n{_offer_line(ED25519_BLOB)}\n"
        )
        _patch_run(monkeypatch, lambda *a, **k: _completed(stdout=stdout))

        match = search_known_hosts(SCAN_ENTRY, [Path("/home/u/.ssh/known_hosts")])

        assert match.lines == [_offer_line(ED25519_BLOB)]
        assert match.location == "/home/u/.ssh/known_hosts:4"
        assert match.matches_any([_offer_line(ED25519_BLOB)]) is True

    def test_a_revocation_is_recorded_apart_from_the_pins(self, monkeypatch):
        """A revoked key is neither trusted nor merely changed, so it is kept separate."""
        _patch_run(monkeypatch, lambda *a, **k: _completed(stdout=_REVOKED_STDOUT))

        match = search_known_hosts(SCAN_ENTRY, [Path("/home/u/.ssh/known_hosts")])

        assert bool(match) is False
        assert match.revoked_location == "/home/u/.ssh/known_hosts:5"
        # The marker shifts every field along by one, so this only matches because the
        # comparison skips it rather than reading the hostname as the key type.
        assert match.revokes_any([_offer_line(ED25519_BLOB)]) is True

    def test_a_revocation_of_some_other_key_does_not_touch_the_one_offered(
        self, monkeypatch
    ):
        """`@revoked` blacklists one key, so a host that has since rotated is fine."""
        _patch_run(monkeypatch, lambda *a, **k: _completed(stdout=_REVOKED_STDOUT))

        match = search_known_hosts(SCAN_ENTRY)

        assert match.revokes_any([_offer_line(ECDSA_BLOB)]) is False


class TestAppendingHostKeys:
    def test_existing_content_is_left_byte_identical(self, tmp_path):
        known_hosts = tmp_path / "known_hosts"
        original = "other.example ssh-rsa AAAAB3Nz\n"
        known_hosts.write_text(original, encoding="utf-8")

        append_host_keys([_offer_line(ED25519_BLOB)], known_hosts)

        contents = known_hosts.read_text(encoding="utf-8")
        assert contents.startswith(original)
        assert contents.endswith(f"{_offer_line(ED25519_BLOB)}\n")

    def test_a_file_without_a_trailing_newline_is_not_joined_onto(self, tmp_path):
        """Appending to an unterminated last line would corrupt both entries."""
        known_hosts = tmp_path / "known_hosts"
        known_hosts.write_text("other.example ssh-rsa AAAAB3Nz", encoding="utf-8")

        append_host_keys([_offer_line(ED25519_BLOB)], known_hosts)

        lines = known_hosts.read_text(encoding="utf-8").splitlines()
        assert lines == ["other.example ssh-rsa AAAAB3Nz", _offer_line(ED25519_BLOB)]

    def test_a_missing_file_and_directory_are_created_with_ssh_modes(self, tmp_path):
        known_hosts = tmp_path / ".ssh" / "known_hosts"

        append_host_keys([_offer_line(ED25519_BLOB)], known_hosts)

        assert known_hosts.read_text(encoding="utf-8") == f"{_offer_line()}\n"
        # OpenSSH refuses a group- or world-readable key store.
        assert known_hosts.stat().st_mode & 0o777 == 0o600
        assert known_hosts.parent.stat().st_mode & 0o777 == 0o700

    def test_an_empty_file_gains_no_leading_blank_line(self, tmp_path):
        known_hosts = tmp_path / "known_hosts"
        known_hosts.touch()

        append_host_keys([_offer_line(ED25519_BLOB)], known_hosts)

        assert known_hosts.read_text(encoding="utf-8") == f"{_offer_line()}\n"


def _open_local_gate(app, monkeypatch, *, resolved=None, existing=None, offers=None):
    """Point both endpoints at fixtures, with the local-only gate open.

    Stubs *record* their arguments rather than ignoring them: the whole point of the
    resolution machinery is that the endpoint searches and scans the resolved target
    rather than the typed one, and argument-ignoring lambdas would keep passing while
    the app recorded a key under a name nothing looks up.
    """
    app.config["SERVER_MODE"] = False
    calls: dict = {"searched": [], "scanned": [], "appended": []}

    if resolved is not None:
        monkeypatch.setattr(
            "ttnn_visualizer.views.resolve_ssh_target", lambda target: resolved
        )
    if existing is not None:

        def record_search(entry, paths=None):
            calls["searched"].append((entry, tuple(paths or ())))
            return existing

        monkeypatch.setattr("ttnn_visualizer.views.search_known_hosts", record_search)
    if offers is not None:

        def record_scan(host, port):
            calls["scanned"].append((host, port))
            return list(offers)

        monkeypatch.setattr("ttnn_visualizer.views.scan_host_keys", record_scan)

    def record_append(lines, path=None):
        calls["appended"].append((list(lines), path))

    monkeypatch.setattr("ttnn_visualizer.views.append_host_keys", record_append)
    return calls


@pytest.fixture
def resolved_target():
    return _resolved()


@pytest.fixture
def offered_key():
    return HostKeyOffer(
        keyType="ssh-ed25519",
        fingerprint=ED25519_FINGERPRINT,
        line=_offer_line(ED25519_BLOB),
    )


def _payload(**overrides):
    return {"host": SCAN_HOST, "port": SCAN_PORT, **overrides}


class TestTheOfferEndpoint:
    def test_an_unknown_host_is_offered_with_its_fingerprint(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        assert response.status_code == HTTPStatus.OK
        body = response.get_json()
        assert body["issue"] == HostKeyIssue.UNKNOWN.value
        assert body["offers"][0]["fingerprint"] == ED25519_FINGERPRINT

    def test_a_changed_key_is_reported_without_any_offer(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        """No fingerprint is offered for a changed key, so nothing can be trusted."""
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(
                lines=[f"{SCAN_ENTRY} ssh-ed25519 {ECDSA_BLOB}"],
                location="/home/u/.ssh/known_hosts:3",
            ),
            offers=[offered_key],
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        body = response.get_json()
        assert body["issue"] == HostKeyIssue.CHANGED.value
        assert body["offers"] == []
        assert body["knownHostsEntry"] == "/home/u/.ssh/known_hosts:3"

    @pytest.mark.parametrize("endpoint_suffix", ["", "/trust"], ids=["offer", "trust"])
    def test_a_key_pinned_only_in_a_global_file_is_changed_with_an_identity_file(
        self, app, client, monkeypatch, tmp_path, isolated_known_hosts, endpoint_suffix
    ):
        """With an identity file only the user's file was searched, so a host the
        administrator pinned globally looked new and its changed key was offered."""
        global_file = tmp_path / "etc" / "ssh_known_hosts"
        monkeypatch.setattr(
            "ttnn_visualizer.known_hosts._OTHER_DEFAULT_KNOWN_HOSTS_PATHS",
            (global_file,),
        )
        calls = _open_local_gate(app, monkeypatch)
        searched = []

        def run(argv, **kwargs):
            if argv[0] == "ssh-keygen":
                searched.append(Path(argv[argv.index("-f") + 1]))
                if searched[-1] == global_file:
                    return _completed(
                        stdout=(
                            f"# Host {SCAN_ENTRY} found: line 3\n"
                            f"{SCAN_ENTRY} ssh-ed25519 {ECDSA_BLOB}\n"
                        )
                    )
                return _completed(returncode=1)
            if argv[0] == "ssh-keyscan":
                return _completed(stdout=f"{_offer_line()}\n")
            raise AssertionError(f"unexpected command: {argv}")

        _patch_run(monkeypatch, run)
        target = _payload(identityFile="/home/u/.ssh/id_ed25519")

        if endpoint_suffix:
            response = client.post(
                HOST_KEY_ENDPOINT + endpoint_suffix,
                json={"target": target, "fingerprints": [ED25519_FINGERPRINT]},
            )
        else:
            response = client.post(HOST_KEY_ENDPOINT, json=target)

        assert searched == [isolated_known_hosts, global_file]
        assert calls["appended"] == []
        if endpoint_suffix:
            assert response.status_code != HTTPStatus.OK
        else:
            body = response.get_json()
            assert body["issue"] == HostKeyIssue.CHANGED.value
            assert body["offers"] == []
            assert body["knownHostsEntry"] == f"{global_file}:3"

    def test_an_already_trusted_key_reports_no_issue(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        """A recorded key that still matches means the failure was about something else."""
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=[offered_key.line], location="kh:1"),
            offers=[offered_key],
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        assert response.get_json()["issue"] is None

    def test_a_payload_without_a_host_is_rejected(self, app, client, monkeypatch):
        _open_local_gate(app, monkeypatch)

        response = client.post(HOST_KEY_ENDPOINT, json={"port": 22})

        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_a_port_out_of_range_is_rejected(self, app, client, monkeypatch):
        _open_local_gate(app, monkeypatch)

        response = client.post(HOST_KEY_ENDPOINT, json=_payload(port=99999))

        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_the_offer_endpoint_is_forbidden_in_server_mode(self, app, client):
        assert app.config["SERVER_MODE"] is True

        assert client.post(HOST_KEY_ENDPOINT, json=_payload()).status_code == 403


class TestTheTrustEndpoint:
    def test_a_confirmed_key_is_appended(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )
        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.OK
        assert calls["appended"] == [([offered_key.line], resolved_target.write_target)]

    def test_an_existing_entry_is_refused_and_left_untouched(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        """The refusal that keeps this from being a one-click "trust anyway"."""
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=["something else"], location="kh:2"),
            offers=[offered_key],
        )
        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "ssh-keygen -R" in response.get_json()["error"]
        assert calls["appended"] == []

    def test_a_key_swapped_since_the_offer_is_refused(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        """Guards the gap between showing a fingerprint and the user clicking trust."""
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )
        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ECDSA_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert calls["appended"] == []

    def test_an_extra_key_appearing_since_the_offer_is_refused(
        self, app, client, monkeypatch, resolved_target, offered_key
    ):
        """An exact set match, so a key added between preview and click also refuses."""
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        extra = HostKeyOffer(
            keyType="ecdsa-sha2-nistp256",
            fingerprint=ECDSA_FINGERPRINT,
            line=_offer_line(ECDSA_BLOB),
        )
        calls = _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key, extra],
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_a_proxied_host_cannot_be_trusted(self, app, client, monkeypatch):
        _open_local_gate(
            app,
            monkeypatch,
            resolved=_resolved(
                scan_host="internal.example",
                scan_port=22,
                entry_name="internal.example",
                is_proxied=True,
            ),
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "jump host" in response.get_json()["error"]

    def test_a_host_offering_nothing_is_refused(
        self, app, client, monkeypatch, resolved_target
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=[]),
            offers=[],
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_a_request_without_a_target_is_rejected(self, app, client, monkeypatch):
        _open_local_gate(app, monkeypatch)

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT, json={"fingerprints": [ED25519_FINGERPRINT]}
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_the_trust_endpoint_is_forbidden_in_server_mode(self, app, client):
        """Writing to the server's known_hosts must never be reachable when hosted."""
        assert app.config["SERVER_MODE"] is True

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == 403


def test_a_broken_resolver_does_not_cost_us_the_verdict(monkeypatch):
    """`host_key_status` runs while handling an exception, so it must not raise.

    Losing the host-key verdict to a resolver hiccup is the same class of bug as the one
    this flow fixes, so resolution degrades to the typed host rather than propagating.
    """
    from ttnn_visualizer.known_hosts import host_key_status

    def explode(*args, **kwargs):
        raise RuntimeError("resolver is having a day")

    _patch_run(monkeypatch, explode)

    status = host_key_status(_target(), HostKeyIssue.UNKNOWN)

    assert status.issue == HostKeyIssue.UNKNOWN.value
    assert status.host == SCAN_HOST
    assert status.port == SCAN_PORT


class TestTheEndpointHonoursResolution:
    """The wiring the resolution machinery exists for.

    `resolve_ssh_target` is unit-tested in isolation above, but nothing checked that the
    endpoint *uses* what it returns. With argument-ignoring stubs, passing the typed host
    where the resolved one belongs kept every endpoint test green while the app recorded
    a key under a name OpenSSH never looks up.
    """

    RESOLVED = dict(
        scan_host="ssh.github.com",
        scan_port=443,
        entry_name="lab-key",
        known_hosts_files=(Path("/home/u/.ssh/alt_known_hosts"),),
        write_target=Path("/home/u/.ssh/alt_known_hosts"),
    )

    def test_the_offer_searches_and_scans_the_resolved_target(
        self, app, client, monkeypatch, offered_key
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            resolved=_resolved(**self.RESOLVED),
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )

        body = client.post(HOST_KEY_ENDPOINT, json=_payload()).get_json()

        assert calls["searched"] == [
            ("lab-key", (Path("/home/u/.ssh/alt_known_hosts"),))
        ]
        assert calls["scanned"] == [("ssh.github.com", 443)]
        assert body["host"] == "ssh.github.com"
        assert body["port"] == 443
        assert body["entryName"] == "lab-key"
        assert body["alias"] == SCAN_HOST

    def test_trust_appends_to_the_resolved_file_under_the_resolved_name(
        self, app, client, monkeypatch, offered_key
    ):
        """The HostKeyAlias case: the scanned line is keyed on the address, not the alias.

        Appending it unchanged records the key under a name OpenSSH never reads, so the
        retest fails identically and every retry appends another unused copy.
        """
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            resolved=_resolved(**self.RESOLVED),
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.OK
        lines, path = calls["appended"][0]
        assert path == Path("/home/u/.ssh/alt_known_hosts")
        assert lines == [f"lab-key ssh-ed25519 {ED25519_BLOB}"]

    def test_an_existing_entry_plus_a_failed_scan_is_not_reported_as_changed(
        self, app, client, monkeypatch, resolved_target
    ):
        """A known host that is merely unreachable must not read as an interception.

        Every scan failure — host down, DNS, timeout — comes back as zero keys, so
        judging by "entry exists and nothing matched" cries wolf on the one warning that
        has to be believed, down the same path a real MITM takes.
        """
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        _open_local_gate(
            app,
            monkeypatch,
            resolved=resolved_target,
            existing=KnownHostsMatch(lines=["existing line"], location="kh:1"),
            offers=[],
        )

        body = client.post(HOST_KEY_ENDPOINT, json=_payload()).get_json()

        assert body["issue"] is None
        assert body["scanFailed"] is True

    def test_the_offer_carries_the_commands_the_ui_renders(
        self, app, client, monkeypatch, offered_key
    ):
        """One producer for both commands, so the UI never re-derives them."""
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        _open_local_gate(
            app,
            monkeypatch,
            resolved=_resolved(scan_port=2222, entry_name="[gpu-host-05]:2222"),
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )

        body = client.post(HOST_KEY_ENDPOINT, json=_payload()).get_json()

        assert body["removalCommand"] == "ssh-keygen -R '[gpu-host-05]:2222'"
        assert body["terminalCommand"] == "ssh -p 2222 gpu-host-05"


class TestTheTargetIsSanitisedBeforeReachingArgv:
    """`host` and `username` land in `ssh -G` / `ssh-keyscan` argv positions.

    The model's validators are the only thing between a form field and an option-like
    argument, and nothing pinned them for this model — so a refactor that simplified
    `HostKeyTarget.host` to a plain `str` would reopen option injection with a green
    suite.
    """

    @pytest.mark.parametrize(
        "host",
        ["-oProxyCommand=id", "-J jump", "-p2222", "--"],
        ids=["proxy-command", "jump", "port", "end-of-options"],
    )
    def test_an_option_like_host_is_refused(self, app, client, monkeypatch, host):
        _open_local_gate(app, monkeypatch)

        response = client.post(HOST_KEY_ENDPOINT, json=_payload(host=host))

        assert response.status_code == HTTPStatus.BAD_REQUEST

    @pytest.mark.parametrize(
        "username",
        ["-oProxyCommand=id", "-l root"],
        ids=["proxy-command", "login-name"],
    )
    def test_an_option_like_username_is_refused(
        self, app, client, monkeypatch, username
    ):
        _open_local_gate(app, monkeypatch)

        response = client.post(HOST_KEY_ENDPOINT, json=_payload(username=username))

        assert response.status_code == HTTPStatus.BAD_REQUEST

    @pytest.mark.parametrize("endpoint_suffix", ["", "/trust"], ids=["offer", "trust"])
    @pytest.mark.parametrize(
        "host",
        [
            "host other",
            "host,other",
            "host\nother ssh-ed25519 AAAA",
            "user@host",
            "[::1]",
            "a" * 254,
        ],
        ids=["space", "comma", "newline", "second-username", "bracketed", "too-long"],
    )
    def test_a_host_not_shaped_like_one_is_refused_before_any_command(
        self, app, client, monkeypatch, host, endpoint_suffix
    ):
        """The host names the `known_hosts` entry, where a space or comma adds a name
        and a newline adds an entry, and is handed to `ssh-keyscan` as written."""
        calls = _open_local_gate(app, monkeypatch)
        commands = []
        _patch_run(monkeypatch, lambda argv, **kwargs: commands.append(argv))
        target = _payload(host=host)

        if endpoint_suffix:
            response = client.post(
                HOST_KEY_ENDPOINT + endpoint_suffix,
                json={"target": target, "fingerprints": [ED25519_FINGERPRINT]},
            )
        else:
            response = client.post(HOST_KEY_ENDPOINT, json=target)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert commands == []
        assert calls["appended"] == []

    def test_a_path_bearing_host_is_collapsed_to_an_inert_segment(self):
        """Documents the surprising half: a payload with a separator is basenamed."""
        assert HostKeyTarget(host="/etc/../tmp/pwn", port=22).host == "pwn"


class TestResolvingKnownHostsFiles:
    def test_every_configured_file_is_searched_user_files_first(self, monkeypatch):
        """OpenSSH accepts a key matching an entry in *any* of these.

        Deciding "unknown" from the default file alone would call a globally-pinned host
        new, and appending to the user's file would then override the admin's pin.
        """
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout=(
                    "hostname h\nport 22\n"
                    "userknownhostsfile /u/.ssh/known_hosts /u/.ssh/known_hosts2\n"
                    "globalknownhostsfile /etc/ssh/ssh_known_hosts\n"
                )
            ),
        )

        resolved = resolve_ssh_target(_target())

        assert resolved.known_hosts_files == (
            Path("/u/.ssh/known_hosts"),
            Path("/u/.ssh/known_hosts2"),
            Path("/etc/ssh/ssh_known_hosts"),
        )
        # Never a global file: those are the administrator's, and OpenSSH never writes
        # to them either.
        assert resolved.write_target == Path("/u/.ssh/known_hosts")

    def test_a_global_only_file_is_searched_but_never_written_to(
        self, monkeypatch, isolated_known_hosts
    ):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout=(
                    "hostname h\nport 22\n"
                    "globalknownhostsfile /etc/ssh/ssh_known_hosts\n"
                )
            ),
        )

        resolved = resolve_ssh_target(_target())

        assert Path("/etc/ssh/ssh_known_hosts") in resolved.known_hosts_files
        assert resolved.write_target == isolated_known_hosts

    def test_a_known_hosts_file_of_none_is_dropped(
        self, monkeypatch, isolated_known_hosts
    ):
        """`ssh -G` spells "no file" as the literal string "none"."""
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout="hostname h\nport 22\nuserknownhostsfile none\n"
            ),
        )

        assert resolve_ssh_target(_target()).known_hosts_files == (
            isolated_known_hosts,
        )

    def test_a_path_holding_a_space_is_refused_rather_than_split(self, monkeypatch):
        """`ssh -G` prints a config's `"/u/my hosts"` unquoted, as two paths would read.

        `shlex` split it into `/u/my` and `hosts`, so the key was searched for and saved
        in files OpenSSH never reads.
        """
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile /u/my hosts\n")

        with pytest.raises(UnreadableSshConfigValue) as raised:
            resolve_ssh_target(_target())

        assert raised.value.keyword == "userknownhostsfile"
        assert "unquoted" in str(raised.value)

    @pytest.mark.parametrize(
        ("keyword", "files"),
        [
            (
                "userknownhostsfile",
                (
                    "/home/John Smith/.ssh/known_hosts",
                    "/home/John Smith/.ssh/known_hosts2",
                ),
            ),
            (
                "globalknownhostsfile",
                ("/etc/ssh/ssh_known_hosts", "/etc/ssh/ssh_known_hosts2"),
            ),
        ],
    )
    def test_the_default_list_is_read_whole_under_a_home_holding_a_space(
        self, monkeypatch, keyword, files
    ):
        """With no config, `ssh -G` lists the home directory's files, space and all."""
        monkeypatch.setattr(
            known_hosts, "_ssh_home_directory", lambda: Path("/home/John Smith")
        )
        _patch_ssh_g_raw(monkeypatch, f"{keyword} {' '.join(files)}\n".encode())

        assert resolve_ssh_target(_target()).known_hosts_files[:2] == tuple(
            Path(file) for file in files
        )

    def test_the_default_list_follows_the_password_database_not_home(self, monkeypatch):
        """`ssh` expands `~` from the passwd entry and ignores `$HOME`, as under `sudo -E`."""
        monkeypatch.setenv("HOME", "/root")
        monkeypatch.setattr(
            known_hosts, "_ssh_home_directory", lambda: Path("/home/John Smith")
        )
        _patch_ssh_g_raw(
            monkeypatch,
            b"userknownhostsfile /home/John Smith/.ssh/known_hosts "
            b"/home/John Smith/.ssh/known_hosts2\n",
        )

        assert resolve_ssh_target(_target()).write_target == Path(
            "/home/John Smith/.ssh/known_hosts"
        )

    def test_a_global_list_keeps_its_tilde_and_is_read(self, monkeypatch):
        """`ssh -G` prints `GlobalKnownHostsFile` unexpanded; `ssh` expands it on open."""
        monkeypatch.setattr(known_hosts, "_ssh_home_directory", lambda: Path("/h/u"))
        _patch_ssh_g_raw(
            monkeypatch,
            b"userknownhostsfile /h/u/.ssh/known_hosts\n"
            b"globalknownhostsfile ~/.ssh/known_hosts.corp /etc/ssh/ssh_known_hosts\n",
        )

        assert resolve_ssh_target(_target()).known_hosts_files == (
            Path("/h/u/.ssh/known_hosts"),
            Path("/h/u/.ssh/known_hosts.corp"),
            Path("/etc/ssh/ssh_known_hosts"),
        )

    def test_the_refusal_reads_as_plain_text(self, monkeypatch):
        """The dialog shows the message as is, so backticks would show literally."""
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile /u/my hosts\n")

        with pytest.raises(UnreadableSshConfigValue) as raised:
            resolve_ssh_target(_target())

        assert "`" not in str(raised.value)
        assert "holds a space" in str(raised.value)

    def test_a_list_with_a_relative_path_is_refused(self, monkeypatch):
        """`rel /u/kh` could be those two files, or one relative name holding a space."""
        _patch_ssh_g_raw(monkeypatch, b"globalknownhostsfile kh /etc/ssh/kh\n")

        with pytest.raises(UnreadableSshConfigValue):
            resolve_ssh_target(_target())

    def test_a_lone_relative_path_is_kept(self, monkeypatch):
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile rel_kh\n")

        assert resolve_ssh_target(_target()).write_target == Path("rel_kh")

    @pytest.mark.parametrize(
        "path",
        ["/u/it's", '/u/"quoted"', "/u/back\\slash", "/u/it's/a'b"],
    )
    def test_quotes_and_backslashes_are_part_of_the_name(self, monkeypatch, path):
        """`shlex` stripped them, or failed on one apostrophe and joined two."""
        _patch_ssh_g_raw(monkeypatch, f"userknownhostsfile {path} /u/kh2\n".encode())

        assert resolve_ssh_target(_target()).known_hosts_files[:2] == (
            Path(path),
            Path("/u/kh2"),
        )

    def test_a_unicode_space_inside_a_path_does_not_split_it(self, monkeypatch):
        """The apostrophe fallback's `str.split()` broke on U+00A0 too."""
        _patch_ssh_g_raw(
            monkeypatch, "userknownhostsfile /u/it's\u00a0kh /u/kh2\n".encode()
        )

        assert resolve_ssh_target(_target()).known_hosts_files[:2] == (
            Path("/u/it's\u00a0kh"),
            Path("/u/kh2"),
        )

    def test_the_trust_endpoint_refuses_an_ambiguous_path_without_writing(
        self, app, client, monkeypatch, offered_key, isolated_known_hosts
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile /u/my hosts\n")

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "userknownhostsfile" in response.get_json()["error"]
        assert calls["scanned"] == []
        assert calls["appended"] == []

    def test_the_username_is_passed_so_match_user_stanzas_apply(self, monkeypatch):
        """`Match user …` can set HostName, Port, HostKeyAlias and ProxyJump.

        Resolving without it answers for a different connection than the one that
        failed — and getting `proxyjump` wrong means offering to scan a host only
        reachable through a jump.
        """
        argv_seen = []

        def record(argv, *args, **kwargs):
            argv_seen.append(argv)
            return _completed(stdout="hostname h\nport 22\n")

        _patch_run(monkeypatch, record)

        resolve_ssh_target(_target(username="alice"))
        resolve_ssh_target(_target(username=None))

        assert argv_seen[0][argv_seen[0].index("-l") + 1] == "alice"
        assert "-l" not in argv_seen[1]

    def test_a_search_across_files_reports_the_first_location(self, monkeypatch):
        def per_file(argv, *args, **kwargs):
            if "/u/second" in argv:
                return _completed(
                    stdout=f"# Host x found: line 4 \n{_offer_line(ED25519_BLOB)}\n"
                )
            return _completed(returncode=1)

        _patch_run(monkeypatch, per_file)

        match = search_known_hosts(SCAN_ENTRY, [Path("/u/first"), Path("/u/second")])

        assert bool(match) is True
        assert match.location == "/u/second:4"

    def test_a_single_path_is_accepted_as_well_as_a_sequence(self, monkeypatch):
        _patch_run(
            monkeypatch,
            lambda *a, **k: _completed(
                stdout=f"# Host x found: line 1 \n{_offer_line(ED25519_BLOB)}\n"
            ),
        )

        assert bool(search_known_hosts(SCAN_ENTRY, Path("/u/known_hosts"))) is True


class TestKnownHostsFieldsSplitOnAsciiBlanks:
    """OpenSSH splits a `known_hosts` line on spaces and tabs only.

    `str.split()` also broke on U+00A0 and the like, so one inside a host pattern moved
    the key type and blob along a field.
    """

    def test_a_unicode_space_in_a_host_pattern_still_matches_the_pin(self, monkeypatch):
        stdout = (
            f"# Host {SCAN_ENTRY} found: line 1\n"
            f"lab\u00a0box,{SCAN_ENTRY} ssh-ed25519 {ED25519_BLOB}\n"
        ).encode()
        _patch_raw_programs(monkeypatch, {"ssh-keygen": stdout})

        match = search_known_hosts(SCAN_ENTRY, [Path("/kh")])

        assert match.matches_any([_offer_line(ED25519_BLOB)]) is True
        assert match.location == "/kh:1"

    def test_a_unicode_space_in_a_marker_line_host_pattern_is_classified(
        self, monkeypatch
    ):
        stdout = (
            f"@revoked lab\u00a0box,{SCAN_ENTRY} ssh-ed25519 {ED25519_BLOB}\n"
        ).encode()
        _patch_raw_programs(monkeypatch, {"ssh-keygen": stdout})

        match = search_known_hosts(SCAN_ENTRY, [Path("/kh")])

        assert match.lines == []
        assert match.revokes_any([_offer_line(ED25519_BLOB)]) is True

    def test_a_tab_separated_pin_still_matches(self, monkeypatch):
        stdout = f"{SCAN_ENTRY}\tssh-ed25519\t{ED25519_BLOB}\n".encode()
        _patch_raw_programs(monkeypatch, {"ssh-keygen": stdout})

        match = search_known_hosts(SCAN_ENTRY, [Path("/kh")])

        assert match.matches_any([_offer_line(ED25519_BLOB)]) is True

    @pytest.mark.parametrize("skipped", ["\r", "\f", "\v"])
    def test_a_character_base64_skips_in_the_blob_still_matches(
        self, monkeypatch, skipped
    ):
        """OpenSSH's decoder skips it, so the pin is the same key, not a changed one."""
        blob = f"{ED25519_BLOB[:10]}{skipped}{ED25519_BLOB[10:]}{skipped}"
        stdout = (
            f"{SCAN_ENTRY} ssh-ed25519 {blob} note\n"
            f"@revoked {SCAN_ENTRY} ssh-ed25519 {blob}\n"
        ).encode()
        _patch_raw_programs(monkeypatch, {"ssh-keygen": stdout})

        match = search_known_hosts(SCAN_ENTRY, [Path("/kh")])

        assert match.matches_any([_offer_line(ED25519_BLOB)]) is True
        assert match.revokes_any([_offer_line(ED25519_BLOB)]) is True

    def test_rekeying_keeps_a_trailing_unicode_space_in_the_comment(self):
        line = f"{SCAN_ENTRY} ssh-ed25519 {ED25519_BLOB} note\u00a0"

        assert rekey_host_line(line, "lab-key") == (
            f"lab-key ssh-ed25519 {ED25519_BLOB} note\u00a0"
        )


class TestRekeyingAScannedLine:
    def test_the_host_field_is_replaced_and_the_key_kept(self):
        line = _offer_line(ED25519_BLOB)

        assert rekey_host_line(line, "lab-key") == f"lab-key ssh-ed25519 {ED25519_BLOB}"

    def test_a_line_already_keyed_correctly_is_unchanged(self):
        line = _offer_line(ED25519_BLOB)

        assert rekey_host_line(line, SCAN_ENTRY) == line

    def test_a_truncated_line_is_left_alone(self):
        assert rekey_host_line("just-a-host", "lab-key") == "just-a-host"


class TestTheChangedKeyEntryIsPopulated:
    def test_a_changed_key_status_carries_the_offending_entry(self, monkeypatch):
        """The pointer the changed-key callout renders, which was always null before."""
        from ttnn_visualizer.known_hosts import host_key_status

        def run(argv, *args, **kwargs):
            if "-G" in argv:
                return _completed(stdout="hostname h\nport 22\n")
            return _completed(stdout=f"# Host h found: line 9 \n{_offer_line()}\n")

        _patch_run(monkeypatch, run)

        status = host_key_status(_target(port=22), HostKeyIssue.CHANGED)

        assert status.knownHostsEntry is not None
        assert status.knownHostsEntry.endswith(":9")
        assert status.removalCommand == "ssh-keygen -R h"

    def test_an_unknown_key_does_not_pay_for_the_lookup(self, monkeypatch):
        """Only the changed case needs the entry, and the lookup costs a subprocess."""
        from ttnn_visualizer.known_hosts import host_key_status

        argv_seen = []

        def run(argv, *args, **kwargs):
            argv_seen.append(argv)
            return _completed(stdout="hostname h\nport 22\n")

        _patch_run(monkeypatch, run)

        host_key_status(_target(), HostKeyIssue.UNKNOWN)

        assert all(argv[0] != "ssh-keygen" for argv in argv_seen)

    def test_a_failed_lookup_costs_only_the_pointer(self, monkeypatch):
        """A resolution that worked must not be discarded because the lookup did not."""
        from ttnn_visualizer.known_hosts import host_key_status

        def run(argv, *args, **kwargs):
            if "-G" in argv:
                return _completed(stdout="hostname resolved.example\nport 2222\n")
            raise RuntimeError("lookup exploded")

        _patch_run(monkeypatch, run)

        status = host_key_status(_target(), HostKeyIssue.CHANGED)

        assert status.host == "resolved.example"
        assert status.port == 2222
        assert status.knownHostsEntry is None


class TestMarkerLinesReachingTheEndpoints:
    """End to end over the real lookup parse, because that is where #1855 came back.

    `search_known_hosts` is left unstubbed here and `subprocess.run` is answered instead,
    so these exercise the classification rather than a fixture asserting itself. Every
    other test in this file stubs the search, which is exactly why a parser that counted
    `@cert-authority` as a pin passed all of them.
    """

    @staticmethod
    def _route(lookup_stdout: str, scan_stdout: str):
        """Answer `ssh-keygen -F` and `ssh-keyscan` separately, by program name."""

        def run(argv, *args, **kwargs):
            program = Path(argv[0]).name
            if program == "ssh-keygen":
                return _completed(
                    stdout=lookup_stdout, returncode=0 if lookup_stdout else 1
                )
            if program == "ssh-keyscan":
                return _completed(stdout=scan_stdout)
            raise AssertionError(f"Unexpected subprocess: {argv}")

        return run

    def test_a_cert_authority_stanza_leaves_an_unknown_host_offerable(
        self, app, client, monkeypatch, resolved_target
    ):
        """The regression: a CA in `known_hosts` must not make every host look changed."""
        _open_local_gate(app, monkeypatch, resolved=resolved_target)
        _patch_run(
            monkeypatch,
            self._route(_CERT_AUTHORITY_STDOUT, f"{_offer_line(ED25519_BLOB)}\n"),
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        body = response.get_json()
        assert body["issue"] == HostKeyIssue.UNKNOWN.value
        assert body["offers"][0]["fingerprint"] == ED25519_FINGERPRINT

    def test_a_cert_authority_stanza_does_not_block_trusting(
        self, app, client, monkeypatch, resolved_target
    ):
        """The other half of the dead end: the trust endpoint refused it as "recorded"."""
        calls = _open_local_gate(app, monkeypatch, resolved=resolved_target)
        _patch_run(
            monkeypatch,
            self._route(_CERT_AUTHORITY_STDOUT, f"{_offer_line(ED25519_BLOB)}\n"),
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.OK
        assert calls["appended"] == [
            ([_offer_line(ED25519_BLOB)], resolved_target.write_target)
        ]

    def test_a_revoked_key_is_reported_as_revoked_rather_than_changed(
        self, app, client, monkeypatch, resolved_target
    ):
        """Labelling it CHANGED handed over `ssh-keygen -R`, which deletes the revocation."""
        _open_local_gate(app, monkeypatch, resolved=resolved_target)
        _patch_run(
            monkeypatch, self._route(_REVOKED_STDOUT, f"{_offer_line(ED25519_BLOB)}\n")
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        body = response.get_json()
        assert body["issue"] == HostKeyIssue.REVOKED.value
        assert body["offers"] == []
        assert body["knownHostsEntry"] == "/home/u/.ssh/known_hosts:5"

    def test_a_revoked_key_cannot_be_trusted(
        self, app, client, monkeypatch, resolved_target
    ):
        """Appending it would claim a trust OpenSSH goes on refusing regardless."""
        calls = _open_local_gate(app, monkeypatch, resolved=resolved_target)
        _patch_run(
            monkeypatch, self._route(_REVOKED_STDOUT, f"{_offer_line(ED25519_BLOB)}\n")
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "@revoked" in response.get_json()["error"]
        assert calls["appended"] == []

    def test_a_revocation_of_a_key_no_longer_offered_blocks_nothing(
        self, app, client, monkeypatch, resolved_target
    ):
        """`@revoked` names one key, so the host is trustable again once it has rotated."""
        _open_local_gate(app, monkeypatch, resolved=resolved_target)
        _patch_run(
            monkeypatch, self._route(_REVOKED_STDOUT, f"{_offer_line(ECDSA_BLOB)}\n")
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        body = response.get_json()
        assert body["issue"] == HostKeyIssue.UNKNOWN.value
        assert body["offers"][0]["fingerprint"] == ECDSA_FINGERPRINT


class TestNonUtf8BytesInSshConfig:
    """`ssh -G` echoes config values as raw bytes, which need not be UTF-8.

    A strict decode answered 500 from both host-key routes. A replaced byte in a value
    that names the target would scan, or record the key for, something `ssh` never
    uses, so resolution refuses instead.
    """

    def test_a_bad_byte_in_an_unread_value_does_not_abort_resolution(self, monkeypatch):
        _patch_ssh_g_raw(
            monkeypatch, b"user m\xfcller\nhostname ssh.example.com\nport 443\n"
        )

        resolved = resolve_ssh_target(_target(port=22))

        assert resolved.scan_host == "ssh.example.com"
        assert resolved.scan_port == 443

    @pytest.mark.parametrize(
        "keyword",
        ["hostname", "hostkeyalias", "userknownhostsfile", "globalknownhostsfile"],
    )
    def test_a_bad_byte_in_a_value_that_names_a_target_is_refused(
        self, monkeypatch, keyword
    ):
        _patch_ssh_g_raw(monkeypatch, keyword.encode() + b" /tmp/b\xfcro\nport 22\n")

        with pytest.raises(UnreadableSshConfigValue) as raised:
            resolve_ssh_target(_target(port=22))

        assert raised.value.keyword == keyword
        assert "\ufffd" not in str(raised.value)

    def test_a_bad_byte_in_a_later_known_hosts_path_is_refused(self, monkeypatch):
        _patch_ssh_g_raw(
            monkeypatch,
            b"userknownhostsfile /home/u/.ssh/known_hosts /tmp/kh_m\xfcller\n",
        )

        with pytest.raises(UnreadableSshConfigValue):
            resolve_ssh_target(_target())

    def test_a_bad_byte_in_a_jump_host_still_reads_as_proxied(self, monkeypatch):
        _patch_ssh_g_raw(monkeypatch, b"hostname ssh.example.com\nproxyjump j\xfcmp\n")

        resolved = resolve_ssh_target(_target())

        assert resolved.is_proxied is True

    def test_the_verdict_falls_back_to_the_typed_host(self, monkeypatch):
        from ttnn_visualizer.known_hosts import host_key_status

        _patch_ssh_g_raw(monkeypatch, b"hostkeyalias b\xfcro\n")

        status = host_key_status(_target(), HostKeyIssue.UNKNOWN)

        assert status.issue == HostKeyIssue.UNKNOWN.value
        assert status.host == SCAN_HOST
        assert status.entryName == SCAN_ENTRY

    def test_the_offer_endpoint_refuses_without_searching_or_scanning(
        self, app, client, monkeypatch, offered_key
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )
        _patch_ssh_g_raw(monkeypatch, b"hostkeyalias b\xfcro\n")

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "hostkeyalias" in response.get_json()["error"]
        assert "\ufffd" not in response.get_data(as_text=True)
        assert calls["searched"] == []
        assert calls["scanned"] == []

    def test_the_trust_endpoint_refuses_without_writing(
        self, app, client, monkeypatch, offered_key, isolated_known_hosts
    ):
        from ttnn_visualizer.known_hosts import KnownHostsMatch

        calls = _open_local_gate(
            app,
            monkeypatch,
            existing=KnownHostsMatch(lines=[]),
            offers=[offered_key],
        )
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile /tmp/kh_m\xfcller\n")

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "userknownhostsfile" in response.get_json()["error"]
        assert calls["scanned"] == []
        assert calls["appended"] == []
        assert not isolated_known_hosts.exists()

    def test_a_failed_resolution_with_a_bad_byte_on_stderr_falls_back(
        self, monkeypatch
    ):
        """`ssh -G` quotes the offending line on stderr when it rejects the config."""
        _patch_raw_programs(
            monkeypatch, {"ssh": (b"", b"Bad configuration option: m\xfcller\n", 255)}
        )

        resolved = resolve_ssh_target(_target())

        assert resolved.scan_host == SCAN_HOST
        assert resolved.scan_port == SCAN_PORT

    def test_a_bad_byte_on_stderr_is_logged_printably(self, monkeypatch, caplog):
        """An escaped byte is a lone surrogate, which a UTF-8 log stream cannot write."""
        _patch_raw_programs(
            monkeypatch, {"ssh": (b"", b"Bad configuration option: m\xfcller\n", 255)}
        )

        with caplog.at_level("INFO", logger="ttnn_visualizer.known_hosts"):
            resolve_ssh_target(_target())

        message = "\n".join(record.getMessage() for record in caplog.records)
        assert "m\ufffdller" in message
        message.encode("utf-8")  # raises on a lone surrogate

    @pytest.mark.parametrize("bad", [b"\x80", b"\xff"], ids=["lowest", "highest"])
    def test_every_undecodable_byte_is_refused(self, monkeypatch, bad):
        """The two ends of the range surrogateescape maps undecodable bytes to."""
        _patch_ssh_g_raw(monkeypatch, b"hostkeyalias b" + bad + b"ro\n")

        with pytest.raises(UnreadableSshConfigValue):
            resolve_ssh_target(_target())

    def test_the_refusal_sends_the_user_to_verify_the_key_in_a_terminal(self):
        """The app has not seen the key, so it must not suggest accepting it."""
        message = str(UnreadableSshConfigValue(SCAN_HOST, "hostkeyalias"))

        assert "hostkeyalias" in message and SCAN_HOST in message
        assert "terminal" in message and "verify" in message
        assert "Accept" not in message

    def test_a_replacement_character_the_config_really_holds_is_kept(self, monkeypatch):
        """U+FFFD written as UTF-8 is a valid name: only undecodable bytes are refused."""
        _patch_ssh_g_raw(monkeypatch, "hostkeyalias b\ufffdro\n".encode())

        resolved = resolve_ssh_target(_target())

        assert resolved.entry_name == "b\ufffdro"

    def test_a_line_separator_inside_a_path_does_not_hide_a_bad_byte(self, monkeypatch):
        """`splitlines()` broke at U+2028, cutting the path and dropping its bad tail."""
        _patch_ssh_g_raw(
            monkeypatch,
            "userknownhostsfile /tmp/kh\u2028".encode() + b"m\xfcller\n",
        )

        with pytest.raises(UnreadableSshConfigValue):
            resolve_ssh_target(_target())

    def test_a_carriage_return_inside_a_path_does_not_hide_a_bad_byte(
        self, monkeypatch
    ):
        """Text mode turned a lone CR into a line end, cutting the path short."""
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile /tmp/kh\r\xfcx\n")

        with pytest.raises(UnreadableSshConfigValue):
            resolve_ssh_target(_target())

    def test_a_crlf_line_end_is_not_part_of_the_value(self, monkeypatch):
        _patch_ssh_g_raw(monkeypatch, b"userknownhostsfile /tmp/kh\r\n")

        assert resolve_ssh_target(_target()).write_target == Path("/tmp/kh")

    def test_accepted_paths_re_encode_to_the_bytes_ssh_printed(
        self, monkeypatch, latin1_filesystem
    ):
        """Under a Latin-1 filesystem encoding, `café` must not reach OpenSSH as `caf\\xe9`."""
        raw_path = "/tmp/kh_café".encode()
        _patch_ssh_g_raw(
            monkeypatch,
            b"hostname caf\xc3\xa9.example\nhostkeyalias caf\xc3\xa9\n"
            b"userknownhostsfile " + raw_path + b"\n",
        )

        resolved = resolve_ssh_target(_target())

        assert str(resolved.write_target).encode("latin-1") == raw_path
        # Names are shown and written into `known_hosts` as decoded.
        assert resolved.scan_host == "café.example"
        assert resolved.entry_name == "café"

    def test_names_reach_the_programs_as_the_bytes_ssh_printed(
        self, monkeypatch, latin1_filesystem
    ):
        _patch_raw_programs(
            monkeypatch,
            {"ssh-keygen": (b"", b"", 1), "ssh-keyscan": b""},
        )
        argvs = _record_argv(monkeypatch)

        search_known_hosts("café", [Path("/kh")])
        scan_host_keys("café.example", SCAN_PORT)

        assert argvs["ssh-keygen"][0][-1].encode("latin-1") == "café".encode()
        assert argvs["ssh-keyscan"][0][-1].encode("latin-1") == "café.example".encode()

    def test_the_trust_route_shows_and_writes_a_unicode_alias_as_utf8(
        self, app, client, monkeypatch, latin1_filesystem, tmp_path
    ):
        """Under Latin-1, `café` was shown and saved as `cafÃ©`, a name OpenSSH never reads."""
        app.config["SERVER_MODE"] = False
        known_hosts = tmp_path / "known_hosts"
        _patch_raw_programs(
            monkeypatch,
            {
                "ssh": (
                    f"hostname {SCAN_HOST}\nport {SCAN_PORT}\n"
                    f"hostkeyalias café\nuserknownhostsfile {known_hosts}\n"
                ).encode(),
                "ssh-keygen": (b"", b"", 1),
                "ssh-keyscan": f"{_offer_line(ED25519_BLOB)}\n".encode(),
            },
        )

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.OK
        assert known_hosts.read_bytes() == (
            f"café ssh-ed25519 {ED25519_BLOB}\n".encode()
        )
        offer = client.post(HOST_KEY_ENDPOINT, json=_payload()).get_json()
        assert offer["entryName"] == "café"

    def test_a_trailing_unicode_space_stays_in_the_path(self, monkeypatch):
        """`str.strip()` ate a trailing U+2028 or U+00A0, naming a different file."""
        _patch_ssh_g_raw(monkeypatch, "userknownhostsfile /tmp/kh\u00a0\n".encode())

        assert resolve_ssh_target(_target()).write_target == Path("/tmp/kh\u00a0")

    def test_a_line_separator_inside_a_path_keeps_the_path_whole(self, monkeypatch):
        _patch_ssh_g_raw(monkeypatch, "userknownhostsfile /tmp/kh\u2028tail\n".encode())

        resolved = resolve_ssh_target(_target())

        assert resolved.write_target == Path("/tmp/kh\u2028tail")


class TestNonUtf8BytesFromTheOtherTools:
    """`ssh-keygen -F` and `ssh-keyscan` output need not be UTF-8 either.

    `-F` echoes the matching `known_hosts` line, other host patterns and comment
    included, and `ssh-keyscan` echoes the remote server's banner. Either answered 500
    from both host-key routes under a strict decode.
    """

    _KEYGEN_STDOUT = (
        f"# Host {SCAN_ENTRY} found: line 3 \n".encode()
        + f"{SCAN_ENTRY},caf\xe9host ssh-ed25519 {ED25519_BLOB} note".encode("latin-1")
        + b"\xff\n"
    )
    _KEYSCAN_STDOUT = (
        f"# {SCAN_HOST}:{SCAN_PORT} SSH-2.0-Odd".encode()
        + b"\xff\xfe\n"
        + f"{_offer_line(ED25519_BLOB)}\n".encode()
    )

    def test_a_known_hosts_line_with_a_bad_byte_is_still_matched(self, monkeypatch):
        _patch_raw_programs(monkeypatch, {"ssh-keygen": self._KEYGEN_STDOUT})
        known_hosts = Path("/home/u/.ssh/known_hosts")

        match = search_known_hosts(SCAN_ENTRY, [known_hosts])

        assert match.matches_any([_offer_line(ED25519_BLOB)])
        assert match.location == f"{known_hosts}:3"

    def test_a_banner_with_a_bad_byte_does_not_cost_the_keys(self, monkeypatch):
        _patch_raw_programs(monkeypatch, {"ssh-keyscan": self._KEYSCAN_STDOUT})

        offers = scan_host_keys(SCAN_HOST, SCAN_PORT)

        assert [offer.fingerprint for offer in offers] == [ED25519_FINGERPRINT]
        assert offers[0].line == _offer_line(ED25519_BLOB)

    def test_the_offer_endpoint_reads_through_both(self, app, client, monkeypatch):
        _open_local_gate(app, monkeypatch)
        _patch_raw_programs(
            monkeypatch,
            {
                "ssh": f"hostname {SCAN_HOST}\nport {SCAN_PORT}\n".encode(),
                "ssh-keygen": self._KEYGEN_STDOUT,
                "ssh-keyscan": self._KEYSCAN_STDOUT,
            },
        )

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        assert response.status_code == HTTPStatus.OK
        # The pinned key matches the one offered, so there is nothing to fix.
        assert response.get_json()["issue"] is None

    def test_a_keyscan_failure_with_a_bad_byte_on_stderr_offers_nothing(
        self, monkeypatch
    ):
        _patch_raw_programs(
            monkeypatch, {"ssh-keyscan": (b"", b"getaddrinfo h\xff: x\n", 0)}
        )

        assert scan_host_keys(SCAN_HOST, SCAN_PORT) == []

    def _unknown_host_tools(self):
        return {
            "ssh": f"hostname {SCAN_HOST}\nport {SCAN_PORT}\n".encode(),
            # Exit 1: nothing recorded for this host.
            "ssh-keygen": (b"", b"", 1),
            "ssh-keyscan": self._KEYSCAN_STDOUT,
        }

    def test_an_unknown_host_is_offered_past_a_bad_banner(
        self, app, client, monkeypatch
    ):
        _open_local_gate(app, monkeypatch)
        _patch_raw_programs(monkeypatch, self._unknown_host_tools())

        response = client.post(HOST_KEY_ENDPOINT, json=_payload())

        assert response.status_code == HTTPStatus.OK
        body = response.get_json()
        assert body["issue"] == HostKeyIssue.UNKNOWN.value
        assert body["scanFailed"] is False
        assert [offer["fingerprint"] for offer in body["offers"]] == [
            ED25519_FINGERPRINT
        ]
        assert "\ufffd" not in response.get_data(as_text=True)

    def test_an_unknown_host_is_trusted_past_a_bad_banner(
        self, app, client, monkeypatch, isolated_known_hosts
    ):
        calls = _open_local_gate(app, monkeypatch)
        _patch_raw_programs(monkeypatch, self._unknown_host_tools())

        response = client.post(
            HOST_KEY_TRUST_ENDPOINT,
            json={"target": _payload(), "fingerprints": [ED25519_FINGERPRINT]},
        )

        assert response.status_code == HTTPStatus.OK
        assert calls["appended"] == [
            ([_offer_line(ED25519_BLOB)], isolated_known_hosts)
        ]

    def test_a_form_feed_in_a_cert_authority_comment_is_not_a_pin(self, monkeypatch):
        """`splitlines()` broke at the form feed, and the tail read as a pinned key."""
        stdout = (
            f"# Host {SCAN_ENTRY} found: line 1 CA\n"
            f"@cert-authority * ssh-ed25519 {ED25519_BLOB} note"
            f"\x0c{SCAN_ENTRY} ssh-ed25519 {ED25519_BLOB}\n"
        ).encode()
        _patch_raw_programs(monkeypatch, {"ssh-keygen": stdout})

        match = search_known_hosts(SCAN_ENTRY, [Path("/home/u/.ssh/known_hosts")])

        assert match.lines == []
        assert match.revoked_lines == []
        assert match.location is None

    def test_a_separator_in_a_banner_does_not_start_a_key_line(self, monkeypatch):
        """The banner is the server's text, so a key after a separator in it is not one."""
        stdout = (
            f"# {SCAN_HOST}:{SCAN_PORT} SSH-2.0-x\u2028"
            f"{_offer_line(ED25519_BLOB)}\n"
        ).encode()
        _patch_raw_programs(monkeypatch, {"ssh-keyscan": stdout})

        assert scan_host_keys(SCAN_HOST, SCAN_PORT) == []

    @pytest.mark.parametrize(
        ("program", "call"),
        [
            ("ssh", lambda: resolve_ssh_target(_target())),
            ("ssh-keygen", lambda: search_known_hosts(SCAN_ENTRY, [Path("/kh")])),
            ("ssh-keyscan", lambda: scan_host_keys(SCAN_HOST, SCAN_PORT)),
        ],
        ids=["ssh-G", "ssh-keygen-F", "ssh-keyscan"],
    )
    def test_output_is_captured_as_bytes_and_decoded_by_the_module(
        self, monkeypatch, program, call
    ):
        """Text mode decodes with the locale's encoding and ends a line at a lone CR.

        Under a Latin-1 locale every byte decodes, so none would be marked as bad, and
        patching the locale does not reach `subprocess`'s decode, so the arguments are
        checked instead.
        """
        seen = _patch_raw_programs(monkeypatch, {program: b""})

        call()

        text_mode = ("text", "encoding", "errors", "universal_newlines")
        assert seen[program] and not any(
            key in kwargs for kwargs in seen[program] for key in text_mode
        )

    def test_a_carriage_return_in_a_comment_does_not_start_a_pin(self, monkeypatch):
        """Text mode turned the CR into a line end, and the tail read as a pinned key."""
        stdout = (
            f"# Host {SCAN_ENTRY} found: line 1 CA\n"
            f"@cert-authority * ssh-ed25519 {ED25519_BLOB} note"
            f"\r{SCAN_ENTRY} ssh-ed25519 {ED25519_BLOB}\n"
        ).encode()
        _patch_raw_programs(monkeypatch, {"ssh-keygen": stdout})

        match = search_known_hosts(SCAN_ENTRY, [Path("/home/u/.ssh/known_hosts")])

        assert match.lines == []
        assert match.location is None
