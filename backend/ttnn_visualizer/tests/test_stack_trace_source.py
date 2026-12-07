# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import shlex
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from ttnn_visualizer.exceptions import (
    NoValidConnectionsError,
    RemoteCommandFailedError,
    SSHException,
)
from ttnn_visualizer.stack_trace_source import (
    _REMOTE_LIST_ROOTS_SCRIPT,
    _candidate_tt_metal_dirs,
    _discover_tt_metal_roots_local,
    _extract_suffix_after_tt_metal,
    _preferred_remote_user_root_for_raw_path,
    _remote_regular_file_exists,
    _remote_roots_for_raw_path,
    _resolve_local_stack_path,
    _safe_join_under_tt_metal_root,
    _validate_stack_trace_raw_path,
    check_stack_source_local,
    check_stack_source_local_with_origin,
    check_stack_source_remote_with_origin,
    read_stack_source_remote,
)


def test_extract_suffix_after_tt_metal():
    assert _extract_suffix_after_tt_metal("/foo/tt-metal/ttnn/x.py") == "ttnn/x.py"
    assert _extract_suffix_after_tt_metal("/tt-metal/tt_metal/y.cc") == "tt_metal/y.cc"
    assert _extract_suffix_after_tt_metal("/prefix/tt-metal") == ""
    assert _extract_suffix_after_tt_metal("/opt/foo/bar") is None


def test_safe_join_under_tt_metal_root_rejects_dotdot(tmp_path):
    root = tmp_path / "tt-metal"
    root.mkdir()
    with pytest.raises(ValueError, match="Unsafe"):
        _safe_join_under_tt_metal_root(root, "a/../../etc/passwd")


def test_safe_join_under_tt_metal_root_ok(tmp_path):
    root = tmp_path / "tt-metal"
    (root / "ttnn").mkdir(parents=True)
    f = root / "ttnn" / "a.py"
    f.write_text("x", encoding="utf-8")
    p = _safe_join_under_tt_metal_root(root, "ttnn/a.py")
    assert p == f.resolve()


def test_resolve_tt_metal_path_direct_same_file_not_remapped(monkeypatch, tmp_path):
    """Canonical path under a discovered root should not set remapped=True."""
    metal = tmp_path / "tt-metal"
    (metal / "ttnn").mkdir(parents=True)
    target = metal / "ttnn" / "hello.py"
    target.write_text("# hi", encoding="utf-8")
    monkeypatch.setenv("TT_METAL_HOME", str(metal))

    raw = str(target)
    assert "/tt-metal/" in raw
    path, remapped = _resolve_local_stack_path(raw)
    assert remapped is False
    assert path.resolve() == target.resolve()


def test_resolve_remaps_under_tt_metal_marker(monkeypatch, tmp_path):
    metal = tmp_path / "tt-metal"
    (metal / "ttnn").mkdir(parents=True)
    target = metal / "ttnn" / "hello.py"
    target.write_text("# hi", encoding="utf-8")

    monkeypatch.delenv("TT_METAL_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Priority: ~/tt-metal
    alt = tmp_path / "tt-metal"
    if alt != metal:
        alt.mkdir(parents=True)
    # Use explicit TT_METAL_HOME to avoid home layout ambiguity
    monkeypatch.setenv("TT_METAL_HOME", str(metal))

    raw = "/anything/tt-metal/ttnn/hello.py"
    path, remapped = _resolve_local_stack_path(raw)
    assert remapped is True
    assert path.resolve() == target.resolve()


def test_resolve_rejects_path_outside_roots(monkeypatch, tmp_path):
    monkeypatch.delenv("TT_METAL_HOME", raising=False)
    metal = tmp_path / "tt-metal"
    metal.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    other = tmp_path / "other.py"
    other.write_text("z", encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="outside"):
        _resolve_local_stack_path(str(other))


def test_discover_tt_metal_priority_tt_metal_home(monkeypatch, tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setenv("TT_METAL_HOME", str(a))
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = _discover_tt_metal_roots_local()
    assert roots[0] == a.resolve()


def test_discover_tt_metal_roots_dedupes(monkeypatch, tmp_path):
    metal = tmp_path / "tt-metal"
    metal.mkdir()
    monkeypatch.setenv("TT_METAL_HOME", str(metal))
    monkeypatch.setenv("HOME", str(tmp_path))
    # home/tt-metal same as metal if HOME is parent
    (tmp_path / "tt-metal").mkdir(exist_ok=True)
    roots = _discover_tt_metal_roots_local()
    assert len(roots) == 1


def test_candidate_dirs_include_sudo_user_home_tt_metal(monkeypatch):
    """When sudo leaves HOME as root, /home/$SUDO_USER/tt-metal must still be tried."""
    monkeypatch.setenv("SUDO_USER", "someuser")
    assert Path("/home/someuser/tt-metal") in _candidate_tt_metal_dirs()


# The existence probe interpolates a caller-supplied path into a `&&` fragment twice,
# and every other test monkeypatches it out — so this is the only place its command
# construction is checked. A stack-trace path arrives from report data, not a form.
def test_remote_regular_file_exists_passes_the_path_as_one_argument():
    raw_path = "/src/o'brien; touch /tmp/pwned/a.py"
    ssh_client = MagicMock()

    _remote_regular_file_exists(ssh_client, raw_path)

    fragment = str(ssh_client.execute_command.call_args[0][0])
    left, right = fragment.split("&&")
    assert shlex.split(left) == ["test", "-f", raw_path]
    assert shlex.split(right) == ["test", "-r", raw_path]


def test_remote_regular_file_exists_is_false_when_the_test_exits_non_zero():
    ssh_client = MagicMock()
    ssh_client.execute_command.side_effect = RemoteCommandFailedError(
        "Command failed: "
    )

    assert _remote_regular_file_exists(ssh_client, "/src/a.py") is False


# The availability endpoint answers with this, and clients keep its answer, so a host
# that never answered must not read as a missing file.
@pytest.mark.parametrize(
    "error",
    [
        NoValidConnectionsError("SSH connection failed: Connection refused"),
        SSHException("SSH command timed out: test -f /src/a.py"),
    ],
)
def test_remote_regular_file_exists_raises_when_the_host_gives_no_answer(error):
    ssh_client = MagicMock()
    ssh_client.execute_command.side_effect = error

    with pytest.raises(type(error)):
        _remote_regular_file_exists(ssh_client, "/src/a.py")


@pytest.mark.parametrize(
    "execute_command",
    [
        # The literal path is missing, and the host goes while its tt-metal roots are listed
        [RemoteCommandFailedError(""), NoValidConnectionsError("lost")],
        # A root was found, and the host goes while the remapped path is checked
        [
            RemoteCommandFailedError(""),
            "/opt/tt-metal\n",
            NoValidConnectionsError("lost"),
        ],
    ],
)
def test_check_stack_source_remote_raises_when_the_host_goes_mid_check(
    execute_command,
):
    ssh_client = MagicMock()
    ssh_client.execute_command.side_effect = execute_command

    with pytest.raises(NoValidConnectionsError):
        check_stack_source_remote_with_origin(ssh_client, "/x/tt-metal/a.py")


def test_check_stack_source_remote_is_unavailable_when_root_listing_exits_non_zero():
    ssh_client = MagicMock()
    ssh_client.execute_command.side_effect = [
        RemoteCommandFailedError(""),
        RemoteCommandFailedError(""),
    ]

    assert check_stack_source_remote_with_origin(ssh_client, "/x/tt-metal/a.py") is None


def test_remote_root_script_matches_local_priority_order():
    home_idx = _REMOTE_LIST_ROOTS_SCRIPT.index('"$HOME/tt-metal"')
    sudo_idx = _REMOTE_LIST_ROOTS_SCRIPT.index("/home/${SUDO_USER}/tt-metal")
    localdev_idx = _REMOTE_LIST_ROOTS_SCRIPT.index('"/localdev/$(id -un)/tt-metal"')
    proj_sw_idx = _REMOTE_LIST_ROOTS_SCRIPT.index('"/proj_sw/$(id -un)/tt-metal"')

    assert home_idx < sudo_idx < localdev_idx < proj_sw_idx


def test_candidate_dirs_include_flask_tt_metal_home(app, tmp_path):
    custom = tmp_path / "cfg-tt-metal"
    custom.mkdir()
    app.config["TT_METAL_HOME"] = str(custom)
    with app.app_context():
        candidates = [p.resolve() for p in _candidate_tt_metal_dirs()]
    assert custom.resolve() in candidates


def test_check_stack_source_local_matches_resolve(monkeypatch, tmp_path):
    metal = tmp_path / "tt-metal"
    (metal / "ttnn").mkdir(parents=True)
    target = metal / "ttnn" / "probe.py"
    target.write_text("# x", encoding="utf-8")
    monkeypatch.setenv("TT_METAL_HOME", str(metal))

    assert check_stack_source_local("/x/tt-metal/ttnn/probe.py") is True
    assert check_stack_source_local("/x/tt-metal/ttnn/missing.py") is False


def test_check_stack_source_local_with_origin_literal_match(monkeypatch, tmp_path):
    """Literal path under a discovered root returns False (no remap)."""
    metal = tmp_path / "tt-metal"
    (metal / "ttnn").mkdir(parents=True)
    target = metal / "ttnn" / "literal.py"
    target.write_text("# x", encoding="utf-8")
    monkeypatch.setenv("TT_METAL_HOME", str(metal))

    assert check_stack_source_local_with_origin(str(target)) is False


def test_check_stack_source_local_with_origin_remapped_match(monkeypatch, tmp_path):
    """Foreign tt-metal prefix that exists under a discovered root returns True."""
    metal = tmp_path / "tt-metal"
    (metal / "ttnn").mkdir(parents=True)
    target = metal / "ttnn" / "remapped.py"
    target.write_text("# x", encoding="utf-8")
    monkeypatch.setenv("TT_METAL_HOME", str(metal))

    assert (
        check_stack_source_local_with_origin("/elsewhere/tt-metal/ttnn/remapped.py")
        is True
    )


def test_check_stack_source_local_with_origin_missing_returns_none(
    monkeypatch, tmp_path
):
    metal = tmp_path / "tt-metal"
    metal.mkdir()
    monkeypatch.setenv("TT_METAL_HOME", str(metal))

    assert (
        check_stack_source_local_with_origin("/elsewhere/tt-metal/ttnn/missing.py")
        is None
    )


def test_check_stack_source_local_with_origin_rejects_bad_input():
    assert check_stack_source_local_with_origin("a\x00b") is None
    assert check_stack_source_local_with_origin("/a/../b") is None


def test_check_stack_source_remote_with_origin_literal_hit(monkeypatch):
    """Literal path hit on the remote returns False (no remap)."""
    import ttnn_visualizer.stack_trace_source as sts

    raw = "/home/dev/tt-metal/ttnn/literal.py"

    def fake_exists(_ssh, path: str) -> bool:
        return path == raw

    monkeypatch.setattr(sts, "_remote_regular_file_exists", fake_exists)

    ssh = MagicMock()
    assert check_stack_source_remote_with_origin(ssh, raw) is False


def test_check_stack_source_remote_with_origin_remapped_hit(monkeypatch):
    """Hit under a discovered root after literal miss returns True."""
    import ttnn_visualizer.stack_trace_source as sts

    monkeypatch.setattr(
        sts,
        "_discover_tt_metal_roots_remote",
        lambda _ssh: ["/good/tt-metal"],
    )

    def fake_exists(_ssh, path: str) -> bool:
        return path == "/good/tt-metal/u/v.py"

    monkeypatch.setattr(sts, "_remote_regular_file_exists", fake_exists)

    ssh = MagicMock()
    assert (
        check_stack_source_remote_with_origin(ssh, "/container/tt-metal/u/v.py") is True
    )


def test_check_stack_source_remote_with_origin_missing_returns_none(monkeypatch):
    import ttnn_visualizer.stack_trace_source as sts

    monkeypatch.setattr(sts, "_discover_tt_metal_roots_remote", lambda _ssh: [])
    monkeypatch.setattr(sts, "_remote_regular_file_exists", lambda _ssh, _p: False)

    ssh = MagicMock()
    assert (
        check_stack_source_remote_with_origin(ssh, "/container/tt-metal/u/v.py") is None
    )


def test_check_stack_source_remote_with_origin_rejects_bad_input():
    ssh = MagicMock()
    # Relative path; remote helper requires absolute POSIX paths.
    assert check_stack_source_remote_with_origin(ssh, "relative.py") is None
    ssh.execute_command.assert_not_called()


def test_read_stack_source_remote_remaps_after_not_found(monkeypatch):
    from http import HTTPStatus

    import ttnn_visualizer.stack_trace_source as sts
    from ttnn_visualizer.exceptions import RemoteFileReadException

    raw = "/container/tt-metal/foo/bar.c"
    remote_root = "/home/dev/tt-metal"

    ssh = MagicMock()

    def read_file(p):
        s = str(p)
        if s == raw:
            raise RemoteFileReadException(
                message="File not found.",
                http_status_code=HTTPStatus.NOT_FOUND,
            )
        if s == f"{remote_root}/foo/bar.c":
            return b"content"
        raise AssertionError(s)

    ssh.read_file.side_effect = read_file
    monkeypatch.setattr(
        sts, "_discover_tt_metal_roots_remote", lambda _ssh: [remote_root]
    )

    text, resolved, remapped = read_stack_source_remote(ssh, raw)
    assert text == "content"
    assert remapped is True
    assert resolved == f"{remote_root}/foo/bar.c"


# Remapping follows only a missing file; a host that gave no answer said nothing about it.
def test_read_stack_source_remote_does_not_remap_when_the_host_gives_no_answer(
    monkeypatch,
):
    import ttnn_visualizer.stack_trace_source as sts

    discover_roots = MagicMock(return_value=["/opt/tt-metal"])
    monkeypatch.setattr(sts, "_discover_tt_metal_roots_remote", discover_roots)
    error = NoValidConnectionsError("lost")
    ssh = MagicMock()
    ssh.read_file.side_effect = error

    with pytest.raises(NoValidConnectionsError) as excinfo:
        read_stack_source_remote(ssh, "/x/tt-metal/a.py")

    assert excinfo.value is error
    discover_roots.assert_not_called()
    ssh.read_file.assert_called_once_with("/x/tt-metal/a.py")


def test_check_stack_source_remote_tries_each_remapped_root(monkeypatch):
    import ttnn_visualizer.stack_trace_source as sts
    from ttnn_visualizer.stack_trace_source import check_stack_source_remote

    monkeypatch.setattr(
        sts,
        "_discover_tt_metal_roots_remote",
        lambda _ssh: ["/wrong/tt-metal", "/good/tt-metal"],
    )

    checked: list[str] = []

    def fake_exists(_ssh, path: str) -> bool:
        checked.append(path)
        return path == "/good/tt-metal/u/v.py"

    monkeypatch.setattr(sts, "_remote_regular_file_exists", fake_exists)

    ssh = MagicMock()
    assert check_stack_source_remote(ssh, "/container/tt-metal/u/v.py") is True
    assert checked[0] == "/container/tt-metal/u/v.py"
    assert "/good/tt-metal/u/v.py" in checked


def test_preferred_remote_user_root_for_raw_path_uses_connection_username():
    from types import SimpleNamespace

    ssh = SimpleNamespace(connection=SimpleNamespace(username="ctr-dblundell"))
    assert (
        _preferred_remote_user_root_for_raw_path(
            ssh, "/localdev/bjanjic/tt-metal/ttnn/ttnn/operations/normalization.py"
        )
        == "/localdev/ctr-dblundell/tt-metal"
    )
    assert (
        _preferred_remote_user_root_for_raw_path(
            ssh, "/proj_sw/bjanjic/tt-metal/ttnn/ops/normalization.py"
        )
        == "/proj_sw/ctr-dblundell/tt-metal"
    )


def test_read_stack_source_remote_literal_attempts_validated_path_first():
    """Validated literal path is tried before remap (user's remote layout)."""
    from http import HTTPStatus

    from ttnn_visualizer.exceptions import RemoteFileReadException

    ssh = MagicMock()
    called: list[str] = []

    def read_file(p):
        called.append(str(p))
        raise RemoteFileReadException(
            message="File not found.",
            http_status_code=HTTPStatus.NOT_FOUND,
        )

    ssh.read_file.side_effect = read_file
    with pytest.raises(RemoteFileReadException):
        read_stack_source_remote(ssh, "/etc/passwd")
    assert called == ["/etc/passwd"]


def test_read_stack_source_remote_succeeds_literal_when_under_root():
    ssh = MagicMock()
    path = "/home/dev/tt-metal/ttnn/x.py"
    ssh.read_file.return_value = b"ok"
    text, resolved, remapped = read_stack_source_remote(ssh, path)
    assert text == "ok"
    assert remapped is False
    assert resolved == path
    ssh.read_file.assert_called_once_with(path)


def test_validate_stack_trace_raw_path_rejects_unsafe():
    with pytest.raises(ValueError, match="null"):
        _validate_stack_trace_raw_path("a\x00b")
    with pytest.raises(ValueError, match="\\.\\."):
        _validate_stack_trace_raw_path("/a/../b")
    with pytest.raises(ValueError, match="absolute"):
        _validate_stack_trace_raw_path("relative-only", require_absolute_posix=True)
    # Reject mid-path control characters (including CR/LF) so DB-stored paths
    # are safe in JSON ``resolved_path`` on stack-trace read responses.
    # Trailing whitespace is fine because strip() removes it before this check.
    for bad in ("/a/b\r\nX-Evil: 1", "/a/inner\nhead.py", "/a/b\x1ftail"):
        with pytest.raises(ValueError, match="control"):
            _validate_stack_trace_raw_path(bad)


def test_remote_roots_for_raw_path_prioritizes_preferred_user_root(monkeypatch):
    from types import SimpleNamespace

    import ttnn_visualizer.stack_trace_source as sts

    ssh = SimpleNamespace(connection=SimpleNamespace(username="ctr-dblundell"))
    monkeypatch.setattr(
        sts,
        "_discover_tt_metal_roots_remote",
        lambda _ssh: ["/localdev/root/tt-metal", "/proj_sw/root/tt-metal"],
    )

    roots = _remote_roots_for_raw_path(
        ssh, "/localdev/bjanjic/tt-metal/ttnn/ttnn/operations/normalization.py"
    )
    assert roots[0] == "/localdev/ctr-dblundell/tt-metal"
