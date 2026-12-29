# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Hosted uploads leave their volume its free-space floor, and spool only onto it.

The volume is faked through `hosted_uploads.measure_volume`, so each test decides how
much room there is. Bodies are built by hand to know their `Content-Length`, which is
what decides whether an upload can fit before anything reads it.
"""

import contextlib
import errno
import gc
import inspect
import io
import logging
import os
import re
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tracemalloc
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import orjson
import pytest
from flask import request
from ttnn_visualizer import file_locks, file_uploads, hosted_uploads, views
from ttnn_visualizer.decorators import is_local_only
from ttnn_visualizer.enums import ConnectionTestStates
from ttnn_visualizer.exceptions import (
    DataFormatError,
    UploadHoldsUnfinishedWrite,
    UploadStorageFull,
)
from ttnn_visualizer.hosted_uploads import (
    HOSTED_MAX_FORM_MEMORY_SIZE,
    HOSTED_MAX_FORM_PARTS,
    HOSTED_UPLOAD_SPACE_MARKER,
    MAX_HOSTED_UPLOAD_FOLDERS,
    NOT_MULTIPART_REFUSAL,
    UNBOUNDED_UPLOAD_RESERVATION_BYTES,
    UPLOAD_COPIES,
    UPLOAD_RESERVATION_STEP_BYTES,
    UPLOAD_RESERVATION_STEP_PARTS,
    UPLOAD_STORAGE_FULL,
    Reservation,
    Volume,
    expected_upload_bytes,
    reservations_path,
    reserve,
    upload_spool_directory,
)
from ttnn_visualizer.tests.fixture_settings import ROOMY_UPLOAD_VOLUME
from werkzeug.serving import make_server

_FLOOR = 1 << 30
_VOLUME_BYTES = ROOMY_UPLOAD_VOLUME.total_bytes
_PLENTY = ROOMY_UPLOAD_VOLUME.free_bytes
_BLOCK = ROOMY_UPLOAD_VOLUME.block_bytes
_GIB = 1 << 30
# Inodes enough that only a test about inodes ever runs short of them.
_INODES = ROOMY_UPLOAD_VOLUME.free_inodes
# A pid no test process has: `_is_running` is made to report it gone, rather than rely
# on the pid of a process that has ended, which the system may hand out again.
_GONE_PID = 2**30 + 7

_BOUNDARY = "hosted-upload-space-test"

# As shipped: `_fresh_worker_state` makes every test's copy report `_GONE_PID` gone.
_is_running = hosted_uploads._is_running

_UPLOADS = {
    "profiler": [("report/db.sqlite", b"sqlite")],
    "performance": [
        ("perf/profile_log_device.csv", b"csv,bytes\n"),
        ("perf/ops_perf_results_2026.csv", b"op,perf\n"),
    ],
    "npe": [("trace.json", b"{}")],
}

_UPLOAD_DIRECTORY_SETTINGS = {
    "profiler": "PROFILER_DIRECTORY_NAME",
    "performance": "PERFORMANCE_DIRECTORY_NAME",
    "npe": "NPE_DIRECTORY_NAME",
}


@pytest.fixture
def hosted_app(app):
    app.config["SERVER_MODE"] = True
    app.config["MIN_HOSTED_FREE_BYTES"] = _FLOOR
    return app


@pytest.fixture(autouse=True)
def _fresh_worker_state(monkeypatch):
    """Each test starts with no request of this process in flight, and nothing swept
    or logged lately, and ends with no spool slot or turn at the reservations held."""
    monkeypatch.setattr(hosted_uploads, "_own_tokens", set())
    monkeypatch.setattr(hosted_uploads, "_open_spool_files", 0)
    monkeypatch.setattr(hosted_uploads, "_last_spool_sweep", -float("inf"))
    monkeypatch.setattr(hosted_uploads, "_last_logged", {})
    real_is_running = hosted_uploads._is_running
    monkeypatch.setattr(
        hosted_uploads,
        "_is_running",
        lambda pid: pid != _GONE_PID and real_is_running(pid),
    )
    yield
    assert hosted_uploads._open_spool_files == 0, "a spool slot was left held"
    assert not hosted_uploads._reservations_turn().locked()


class _FakeVolume:
    """The upload volume as `hosted_uploads.measure_volume` reports it, and every
    folder it was measured at. `then` changes what it reports after its next reading."""

    def __init__(self, monkeypatch):
        self.measured: list = []
        self._volume = ROOMY_UPLOAD_VOLUME
        self._later = None
        self._unmeasurable = False
        monkeypatch.setattr(hosted_uploads, "measure_volume", self._measure)

    def __call__(
        self,
        free_bytes,
        free_inodes=_INODES,
        total_inodes=_INODES,
        block_bytes=_BLOCK,
        total_bytes=_VOLUME_BYTES,
    ):
        self._volume = Volume(
            total_bytes, free_bytes, total_inodes, free_inodes, block_bytes
        )

    def then(self, free_bytes):
        self._later = self._volume._replace(free_bytes=free_bytes)

    def unmeasurable(self):
        self._unmeasurable = True

    def _measure(self, path):
        self.measured.append(Path(path))
        if self._unmeasurable:
            raise OSError("statvfs failed")
        volume = self._volume
        if self._later is not None:
            self._volume, self._later = self._later, None
        return volume


@pytest.fixture
def volume(monkeypatch):
    """A volume with plenty of room until a test calls `volume(free_bytes, ...)`."""
    return _FakeVolume(monkeypatch)


class _FakeClock:
    """`hosted_uploads`' monotonic clock, which stands still until `advance` moves it."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(
            hosted_uploads,
            "time",
            SimpleNamespace(monotonic=lambda: self.now, time=time.time),
        )

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def fake_clock(monkeypatch):
    return _FakeClock(monkeypatch)


@pytest.fixture
def other_worker():
    """The pid of another process that runs throughout the test, like another worker."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield process.pid
    finally:
        process.kill()
        process.wait()


def _entries(parts) -> int:
    """The files and folders an upload of `parts` parts may make: a saved file per part,
    the one spool file they share, and its folders."""
    return parts + 1 + MAX_HOSTED_UPLOAD_FOLDERS


def _room_for(upload_bytes, block_bytes=_BLOCK) -> int:
    """The room a hosted upload of `upload_bytes` must find before it is read, at the
    default 1,000 parts: two copies, and a block for every file and folder it may make.
    """
    return UPLOAD_COPIES * upload_bytes + _entries(HOSTED_MAX_FORM_PARTS) * block_bytes


def _multipart(parts, fields=None):
    chunks = []
    for name, value in (fields or {}).items():
        chunks.append(
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value
            + b"\r\n"
        )
    for filename, body in parts:
        chunks.append(_part_head(filename) + body + b"\r\n")
    chunks.append(f"--{_BOUNDARY}--\r\n".encode())
    return b"".join(chunks)


def _part_head(filename) -> bytes:
    return (
        f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
        f'filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()


_CHUNKED = {
    "CONTENT_LENGTH": "",
    "HTTP_TRANSFER_ENCODING": "chunked",
    "wsgi.input_terminated": True,
}


def _post(client, kind, body, instance_id="mine", **kwargs):
    return client.post(
        f"/api/local/upload/{kind}",
        query_string={"instanceId": instance_id},
        data=body,
        content_type=f"multipart/form-data; boundary={_BOUNDARY}",
        **kwargs,
    )


def _upload_directory(app, kind) -> Path:
    return (
        Path(app.config["LOCAL_DATA_DIRECTORY"])
        / app.config[_UPLOAD_DIRECTORY_SETTINGS[kind]]
    )


def _saved(app, kind) -> list:
    directory = _upload_directory(app, kind)
    return sorted(directory.iterdir()) if directory.exists() else []


def _reservations(app) -> dict:
    path = reservations_path(app.config)
    return orjson.loads(path.read_bytes()) if path.exists() else {}


def _write_reservations_file(app, contents: bytes) -> Path:
    path = reservations_path(app.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def _hold(app, *reservations) -> None:
    """Write reservations as if other workers' uploads were in flight."""
    _write_reservations_file(
        app,
        orjson.dumps(
            {f"held-{index}": list(held) for index, held in enumerate(reservations)}
        ),
    )


def _block_the_spool(app) -> Path:
    """Put a file where the upload spool's folder goes."""
    spool = upload_spool_directory(app.config)
    if spool.is_dir():
        spool.rmdir()
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_bytes(b"not a folder")
    return spool


def _no_space() -> OSError:
    return OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _assert_left_nothing(app, kind) -> None:
    """An upload that ended saved nothing, and left no reservation, token or spool slot
    behind."""
    assert _saved(app, kind) == []
    assert _reservations(app) == {}
    assert hosted_uploads._own_tokens == set()
    assert hosted_uploads._open_spool_files == 0


def _ok(response) -> bool:
    if response.status_code != HTTPStatus.OK:
        return False
    body = response.get_json()
    return "status" not in body or body["status"] == ConnectionTestStates.OK.value


def _refused(response) -> bool:
    return response.status_code == HTTPStatus.INSUFFICIENT_STORAGE and (
        response.get_json()
        == {"error": UploadStorageFull.DEFAULT_MESSAGE, "reason": UPLOAD_STORAGE_FULL}
    )


def _record_reservations(monkeypatch) -> list:
    """Every (need, fits, token) a hosted upload asks `reserve` for, as answered."""
    asked = []
    real_reserve = hosted_uploads.reserve

    def _recording_reserve(path, need, measure, floor, fits=None):
        token = real_reserve(path, need, measure, floor, fits=fits)
        asked.append((need, fits, token))
        return token

    monkeypatch.setattr(hosted_uploads, "reserve", _recording_reserve)
    return asked


def _record_growth(monkeypatch) -> list:
    """Every reservation total an upload grows to, and whether it was granted."""
    grown = []
    real_grow = hosted_uploads.grow

    def _recording_grow(path, token, total, measure, floor):
        granted = real_grow(path, token, total, measure, floor)
        grown.append((total, granted))
        return granted

    monkeypatch.setattr(hosted_uploads, "grow", _recording_grow)
    return grown


# The reservation step a stepped upload grows by.
_STEP = 64 * 1024


def _stepped_upload(monkeypatch) -> bytes:
    """The body of a memory report upload five `_STEP`s long, with the reservation
    step set to `_STEP`, so it grows several times as it arrives."""
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    return _multipart([("report/db.sqlite", b"x" * (5 * _STEP))])


def _request_head(kind, instance_id, content_length) -> bytes:
    """A hosted upload request sent by hand, up to its body."""
    return (
        f"POST /api/local/upload/{kind}?instanceId={instance_id} HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\n"
        f"Content-Type: multipart/form-data; boundary={_BOUNDARY}\r\n"
        f"Content-Length: {content_length}\r\n\r\n"
    ).encode()


@contextlib.contextmanager
def _serving(app):
    """`app` on a threaded server on a free local port, stopped afterwards."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        serving.join()
        server.server_close()


def _wait_for(read, until, seconds=10):
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if until(value) or time.monotonic() > deadline:
            return value
        time.sleep(0.02)


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_with_room_for_two_copies_is_saved(hosted_app, volume, kind):
    body = _multipart(_UPLOADS[kind])
    volume(_FLOOR + _room_for(len(body)))

    response = _post(hosted_app.test_client(), kind, body)

    assert _ok(response), response.get_data(as_text=True)
    assert _saved(hosted_app, kind)
    assert _reservations(hosted_app) == {}


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_that_would_cross_the_floor_is_refused_unread(
    hosted_app, volume, monkeypatch, kind
):
    body = _multipart(_UPLOADS[kind])
    volume(_FLOOR + _room_for(len(body)) - 1)

    def _never(*args, **kwargs):
        raise AssertionError("the refused upload's body was read")

    monkeypatch.setattr(hosted_uploads, "_SpooledPart", _never)
    monkeypatch.setattr(views, "save_uploaded_files", _never)

    response = _post(hosted_app.test_client(), kind, body)

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, kind)


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
def test_the_shipped_default_floor_is_a_tenth_of_the_volume(
    hosted_app, volume, room, accepted
):
    hosted_app.config["MIN_HOSTED_FREE_BYTES"] = None
    body = _multipart(_UPLOADS["profiler"])
    volume(10 * _GIB + _room_for(len(body)) + room, total_bytes=100 * _GIB)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response) is accepted, response.get_data(as_text=True)


def test_the_refusal_names_no_sizes_or_paths():
    # A literal: the message is what every hosted visitor sees at the floor.
    assert UploadStorageFull.DEFAULT_MESSAGE == (
        "The hosted visualizer has no room for new uploads right now. Try again "
        "later, or open the report in a local install of TT-NN Visualizer."
    )
    assert UPLOAD_STORAGE_FULL == "upload_storage_full"
    assert not any(
        character.isdigit() for character in UploadStorageFull.DEFAULT_MESSAGE
    )
    assert "/" not in UploadStorageFull.DEFAULT_MESSAGE


def test_the_floor_is_measured_on_the_upload_volume(hosted_app, volume):
    _post(hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"]))

    assert volume.measured == [upload_spool_directory(hosted_app.config)]
    assert upload_spool_directory(hosted_app.config).parent == Path(
        hosted_app.config["LOCAL_DATA_DIRECTORY"]
    )


def test_an_upload_reserves_for_its_parts_and_folders_however_few_it_sends():
    # Literals: each bounds how many files and folders one hosted upload may make, and
    # its reservation counts a block and an inode for each.
    assert HOSTED_MAX_FORM_PARTS == 1000
    assert MAX_HOSTED_UPLOAD_FOLDERS == 128


def test_a_reservation_grows_in_steps_of_4_mib_and_50_parts():
    # Literals: they decide how far a stalled upload's hold may run past what it sent.
    assert UPLOAD_RESERVATION_STEP_BYTES == 4 << 20
    assert UPLOAD_RESERVATION_STEP_PARTS == 50


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
@pytest.mark.parametrize("block_bytes", [4096, 65536])
def test_a_reservation_counts_a_block_for_every_file_and_folder(
    hosted_app, volume, block_bytes, room, accepted
):
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + _room_for(len(body), block_bytes) + room, block_bytes=block_bytes)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response) is accepted, response.get_data(as_text=True)


@pytest.mark.parametrize(
    "room, accepted", [(0, True), (-1, False)], ids=["two copies", "a byte short"]
)
def test_a_scanned_upload_needs_room_for_two_copies_too(
    hosted_app, volume, room, accepted
):
    hosted_app.config["MALWARE_SCANNER"] = "true"
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + _room_for(len(body)) + room)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response) is accepted, response.get_data(as_text=True)
    if not accepted:
        assert _refused(response)


@pytest.mark.parametrize(
    "free_inodes, accepted",
    [(51_129, True), (51_128, False)],
    ids=["floor left", "below the floor"],
)
def test_an_upload_leaves_a_twentieth_of_the_inodes_free(
    hosted_app, volume, free_inodes, accepted
):
    # A twentieth of a million is 50,000, and an upload may make a file per part, the
    # spool file they share and its folders: 1,129 at the default 1,000 parts.
    assert hosted_app.config["MAX_FORM_PARTS"] == 1000
    volume(_PLENTY, free_inodes=free_inodes, total_inodes=1_000_000)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response) is accepted, response.get_data(as_text=True)


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
def test_inodes_held_by_uploads_in_flight_count_too(
    hosted_app, volume, other_worker, room, accepted
):
    _hold(hosted_app, Reservation(0, 500, other_worker, time.time()))
    volume(_PLENTY, free_inodes=50_000 + 1_129 + 500 + room, total_inodes=1_000_000)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response) is accepted, response.get_data(as_text=True)


def test_a_volume_that_counts_no_inodes_is_held_to_bytes_alone(hosted_app, volume):
    volume(_PLENTY, free_inodes=0, total_inodes=0)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
def test_uploads_in_flight_elsewhere_count_against_the_room(
    hosted_app, volume, other_worker, room, accepted
):
    held = Reservation(bytes=12_345, inodes=3, pid=other_worker, created=time.time())
    _hold(hosted_app, held)
    body = _multipart(_UPLOADS["profiler"])
    held_room = held.bytes + held.inodes * _BLOCK
    volume(_FLOOR + _room_for(len(body)) + held_room + room)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response) is accepted, response.get_data(as_text=True)
    # Only this request's own reservation went back.
    assert _reservations(hosted_app) == {"held-0": list(held)}


@pytest.mark.parametrize(
    "pid",
    [
        lambda: _GONE_PID,
        # Signalling pid 0 would reach this whole process group and find it running.
        lambda: 0,
        # And -1 every process this one may signal.
        lambda: -1,
        # This process holds no such request: it was never given back.
        os.getpid,
    ],
    ids=[
        "its worker has gone",
        "it names no worker",
        "it names every process",
        "its request has ended",
    ],
)
def test_a_reservation_whose_request_has_ended_stops_counting(hosted_app, volume, pid):
    _hold(
        hosted_app,
        Reservation(bytes=_PLENTY, inodes=0, pid=pid(), created=time.time()),
    )
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + _room_for(len(body)))

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {}


@pytest.mark.parametrize(
    "error, running",
    [(PermissionError, True), (ProcessLookupError, False)],
    ids=["another user's process", "no such process"],
)
def test_a_worker_counts_as_running_unless_it_is_known_to_be_gone(
    monkeypatch, error, running
):
    def _kill(pid, signal):
        raise error()

    monkeypatch.setattr(hosted_uploads.os, "kill", _kill)

    assert _is_running(12_345) is running


def test_a_refusal_drops_ended_reservations_and_keeps_running_ones(
    hosted_app, volume, other_worker
):
    running = Reservation(bytes=1, inodes=0, pid=other_worker, created=time.time())
    ended = Reservation(bytes=1, inodes=0, pid=_GONE_PID, created=time.time())
    _hold(hosted_app, running, ended)
    volume(0)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {"held-0": list(running)}


@pytest.mark.parametrize(
    "age", [2 * 60 * 60, -2 * 60 * 60], ids=["hours old", "hours ahead"]
)
def test_a_running_workers_reservation_counts_however_old(
    hosted_app, volume, other_worker, age
):
    held = Reservation(
        bytes=_PLENTY, inodes=0, pid=other_worker, created=time.time() - age
    )
    _hold(hosted_app, held)
    volume(_PLENTY)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {"held-0": list(held)}


def test_a_reservation_this_worker_never_gave_back_stops_counting_at_its_next_upload(
    hosted_app, volume, monkeypatch
):
    real_release = hosted_uploads.release

    def _release_that_cannot_rewrite(path, token):
        # As when another worker held the reservations too long: the request has ended,
        # but its reservation is still in the file.
        hosted_uploads._own_tokens.discard(token)

    monkeypatch.setattr(hosted_uploads, "release", _release_that_cannot_rewrite)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])
    assert _ok(_post(client, "profiler", body))
    assert len(_reservations(hosted_app)) == 1
    monkeypatch.setattr(hosted_uploads, "release", real_release)
    volume(_FLOOR + _room_for(len(body)))

    response = _post(client, "profiler", body)

    assert _ok(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {}


def test_this_workers_own_upload_in_flight_keeps_counting(tmp_path):
    path = tmp_path / "upload-reservations.json"
    room = Volume(_VOLUME_BYTES, _PLENTY, 0, 0, _BLOCK)
    first = reserve(path, Reservation(1, 0, os.getpid(), time.time()), lambda: room, 1)

    second = reserve(path, Reservation(2, 0, os.getpid(), time.time()), lambda: room, 1)

    assert set(orjson.loads(path.read_bytes())) == {first, second}


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_a_release_that_cannot_rewrite_still_ends_the_request(tmp_path):
    path = tmp_path / "upload-reservations.json"
    need = Reservation(bytes=1, inodes=0, pid=os.getpid(), created=time.time())
    room = Volume(_VOLUME_BYTES, _PLENTY, 0, 0, _BLOCK)
    token = reserve(path, need, lambda: room, 1)
    assert token in hosted_uploads._own_tokens
    lock = tmp_path / "upload-reservations.json.lock"
    lock.unlink()
    lock.mkdir()

    hosted_uploads.release(path, token)

    assert token not in hosted_uploads._own_tokens
    assert token in orjson.loads(path.read_bytes())


def test_a_release_that_fails_leaves_the_response_alone(
    hosted_app, volume, monkeypatch, caplog
):
    real_held_reservations = hosted_uploads._held_reservations
    calls = []

    def _failing_after_the_first(path):
        calls.append(path)
        if len(calls) > 1:
            raise OSError("the lock file went away")
        return real_held_reservations(path)

    monkeypatch.setattr(hosted_uploads, "_held_reservations", _failing_after_the_first)

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )

    assert _ok(response), response.get_data(as_text=True)
    assert len(calls) == 2
    assert "Could not release hosted upload reservation" in caplog.text


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_a_release_that_never_gets_its_turn_is_logged_before_the_lock_file(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(hosted_uploads, "MAX_RESERVATIONS_WAIT_SECONDS", 0)
    path = tmp_path / "upload-reservations.json"
    turn = hosted_uploads._reservations_turn()
    # Another request in this worker holds the reservations past the wait.
    assert turn.acquire(timeout=1)
    try:
        with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
            for token in ("first", "second"):
                hosted_uploads._own_tokens.add(token)
                hosted_uploads.release(path, token)
    finally:
        turn.release()

    assert hosted_uploads._own_tokens == set()
    assert not path.with_name(path.name + ".lock").exists()
    assert caplog.text.count("Could not release hosted upload reservation") == 1


def test_an_unreadable_reservations_file_refuses_uploads_until_it_is_removed(
    hosted_app, volume, caplog
):
    path = reservations_path(hosted_app.config)
    path.write_bytes(b'{"cut short')
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    with caplog.at_level("ERROR", logger=hosted_uploads.__name__):
        response = _post(client, "profiler", body)

    assert _refused(response), response.get_data(as_text=True)
    assert path.read_bytes() == b'{"cut short'
    assert str(path) in caplog.text
    path.unlink()
    assert _ok(_post(client, "profiler", body))


@pytest.mark.parametrize(
    "contents",
    [
        b"[]",
        b'{"a":1}',
        b'{"a":null}',
        b'{"a":[1]}',
        b'{"a":[1,0,1,0,0]}',
        b'{"a":{"0":1}}',
        b'{"a":[1,0,2147483648,0]}',
        b'{"a":[1,0,-2147483649,0]}',
        b'{"a":[1,0,1.5,0]}',
        b'{"a":[1,0,true,0]}',
        b'{"a":[1,0,"1",0]}',
        # Where the pid isn't what is damaged, it names a worker that has gone, so an
        # entry read as valid would be dropped and the upload saved, however large.
        b'{"a":[1.5e300,1,%d,1]}' % _GONE_PID,
        b'{"a":[-1.5e300,1,%d,1]}' % _GONE_PID,
        b'{"a":[-1,0,%d,0]}' % _GONE_PID,
        b'{"a":[1,-1,%d,0]}' % _GONE_PID,
        b'{"a":[9223372036854775808,0,%d,0]}' % _GONE_PID,
        b'{"a":[1.0,0,%d,0]}' % _GONE_PID,
        b'{"a":[true,0,%d,0]}' % _GONE_PID,
        b'{"a":["1",0,%d,0]}' % _GONE_PID,
        b'{"a":[1,9223372036854775808,%d,0]}' % _GONE_PID,
        b'{"a":[1,1.0,%d,0]}' % _GONE_PID,
        b'{"a":[1,true,%d,0]}' % _GONE_PID,
        b'{"a":[1,"1",%d,0]}' % _GONE_PID,
        b'{"a":[1,0,%d,"0"]}' % _GONE_PID,
        b'{"a":[1,0,%d,true]}' % _GONE_PID,
        b'{"a":[1,0,%d,null]}' % _GONE_PID,
    ],
)
def test_a_damaged_reservations_file_refuses_uploads_and_is_left_alone(
    hosted_app, volume, contents
):
    path = _write_reservations_file(hosted_app, contents)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)
    assert path.read_bytes() == contents
    assert hosted_uploads._own_tokens == set()


@pytest.mark.parametrize(
    "pid", [-(2**31), 2**31 - 1], ids=["lowest pid_t", "highest pid_t"]
)
def test_a_reservation_at_the_edge_of_its_ranges_is_read(hosted_app, volume, pid):
    _hold(hosted_app, Reservation(2**63 - 1, 2**63 - 1, pid, 0))

    read = hosted_uploads._read_reservations(reservations_path(hosted_app.config))

    assert read == {"held-0": Reservation(2**63 - 1, 2**63 - 1, pid, 0.0)}
    assert type(read["held-0"].created) is float


def test_a_reservation_whose_write_fails_leaves_no_token(tmp_path, monkeypatch):
    def _unserialisable(path, reservations):
        raise TypeError("Integer exceeds 64-bit range")

    monkeypatch.setattr(hosted_uploads, "_write_reservations", _unserialisable)
    room = Volume(_VOLUME_BYTES, _PLENTY, 0, 0, _BLOCK)

    with pytest.raises(TypeError):
        reserve(
            tmp_path / "upload-reservations.json",
            Reservation(1, 0, os.getpid(), time.time()),
            lambda: room,
            1,
        )

    assert hosted_uploads._own_tokens == set()


def test_a_reservations_file_that_cannot_be_read_refuses_uploads(hosted_app, volume):
    reservations_path(hosted_app.config).mkdir(parents=True)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)


def test_the_reservations_file_is_replaced_whole(hosted_app, volume, other_worker):
    held = Reservation(bytes=1, inodes=0, pid=other_worker, created=time.time())
    _hold(hosted_app, held)
    path = reservations_path(hosted_app.config)
    before = path.stat().st_ino

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)
    assert path.stat().st_ino != before
    assert path.with_name(path.name + ".lock").exists()


def test_the_reservations_file_is_replaced_whole_and_never_synced(
    tmp_path, monkeypatch
):
    path = tmp_path / "upload-reservations.json"
    path.write_bytes(b"{}")
    replaced = []
    real_replace = os.replace

    def _fsync(descriptor):
        raise AssertionError("synced under the reservations' lock")

    def _replace(source, destination):
        replaced.append((Path(source).read_bytes(), Path(destination)))
        real_replace(source, destination)

    monkeypatch.setattr(file_locks.os, "fsync", _fsync)
    monkeypatch.setattr(file_locks.os, "replace", _replace)

    file_locks.replace_file(path, b'{"a":[1,0,1,0]}')

    assert replaced == [(b'{"a":[1,0,1,0]}', path)]
    assert path.read_bytes() == b'{"a":[1,0,1,0]}'


class _SyncWatch(NamedTuple):
    """What `_watch_syncs` records: the reservations' path each time they're held, and
    the name of each sync made while they are."""

    held: list[Path]
    synced: list[str]


def _watch_syncs(monkeypatch) -> _SyncWatch:
    """Each time the reservations are held, and each sync made while they are, from
    waiting for the turn to letting the lock file go. Any other sync is let through."""
    real_held_reservations = hosted_uploads._held_reservations
    holding = [False]
    held: list[Path] = []
    synced: list[str] = []

    @contextlib.contextmanager
    def _watched_held_reservations(path):
        holding[0] = True
        try:
            with real_held_reservations(path) as shared:
                held.append(path)
                yield shared
        finally:
            holding[0] = False

    def _watched(sync):
        def _sync(descriptor):
            if holding[0]:
                synced.append(sync.__name__)
            return sync(descriptor)

        return _sync

    monkeypatch.setattr(
        hosted_uploads, "_held_reservations", _watched_held_reservations
    )
    for name in ("fsync", "fdatasync"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _watched(getattr(os, name)))
    return _SyncWatch(held, synced)


@pytest.mark.skipif(
    not file_locks.can_flock(),
    reason="without file locks, no other worker waits on the reservations",
)
def test_a_hosted_upload_never_syncs_while_it_holds_the_reservations(
    hosted_app, volume, monkeypatch
):
    watch = _watch_syncs(monkeypatch)
    body = _stepped_upload(monkeypatch)
    grown = _record_growth(monkeypatch)

    response = _post(hosted_app.test_client(), "profiler", body)

    # Reserved, grown and released, each holding and rewriting the reservations. Nothing
    # syncs today: this guards against a sync added while they're held.
    assert _ok(response), response.get_data(as_text=True)
    assert grown and all(granted for _, granted in grown)
    assert len(watch.held) == 1 + len(grown) + 1
    assert watch.synced == []
    assert _reservations(hosted_app) == {}


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
@pytest.mark.parametrize(
    "sync_name",
    # Listed apart from the watch's names, so dropping one there fails here on Linux.
    [
        "fsync",
        pytest.param(
            "fdatasync",
            marks=pytest.mark.skipif(
                not hasattr(os, "fdatasync"), reason="needs os.fdatasync"
            ),
        ),
    ],
)
def test_the_sync_watch_records_only_a_sync_made_while_the_reservations_are_held(
    hosted_app, volume, monkeypatch, sync_name
):
    watch = _watch_syncs(monkeypatch)
    body = _stepped_upload(monkeypatch)
    real_take_flock = hosted_uploads.take_flock
    real_append = hosted_uploads._UploadSpool.append
    waited, rewritten, spooled = [], [], []

    def _syncing_take_flock(descriptor, wait_seconds, poll_seconds):
        turn_held = hosted_uploads._reservations_turn().locked()
        getattr(os, sync_name)(descriptor)
        taken = real_take_flock(descriptor, wait_seconds, poll_seconds)
        if taken:
            waited.append((len(watch.held), turn_held))
        return taken

    def _syncing_replace_file(path, contents):
        file_locks.replace_file(path, contents)
        rewritten.append(path)
        with open(path, "rb+") as file:
            getattr(os, sync_name)(file.fileno())

    def _syncing_append(spool, data):
        real_append(spool, data)
        spooled.append(len(data))
        getattr(os, sync_name)(spool._file.fileno())

    monkeypatch.setattr(hosted_uploads, "take_flock", _syncing_take_flock)
    monkeypatch.setattr(hosted_uploads, "replace_file", _syncing_replace_file)
    monkeypatch.setattr(hosted_uploads._UploadSpool, "append", _syncing_append)

    response = _post(hosted_app.test_client(), "profiler", body)

    # Each hold waits once for the lock file, after its turn is taken. That wait and each
    # rewrite sync within the watch's window, each spooled write outside it.
    assert _ok(response), response.get_data(as_text=True)
    assert waited and rewritten and spooled
    assert waited == [(hold, True) for hold in range(len(watch.held))]
    assert watch.synced == [sync_name] * (len(waited) + len(rewritten))


def test_an_empty_reservations_file_holds_none_and_is_logged(
    hosted_app, volume, caplog
):
    # What a host crash can leave of the unsynced file: every worker it named is gone.
    path = _write_reservations_file(hosted_app, b"")

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )

    assert _ok(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {}
    (logged,) = [r for r in caplog.records if "read as holding none" in r.getMessage()]
    assert str(path) in logged.getMessage()


@pytest.mark.parametrize("filler", [b"\x00", b" \t\r\n"], ids=["NULs", "whitespace"])
def test_a_reservations_file_of_nuls_or_whitespace_fails_closed(
    hosted_app, volume, caplog, filler
):
    # A crash on some filesystems keeps a renamed file's length but not its bytes.
    length = len(orjson.dumps({"held-0": list(Reservation(1, 0, _GONE_PID, 0.0))}))
    contents = (filler * length)[:length]
    path = _write_reservations_file(hosted_app, contents)

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )

    assert _refused(response), response.get_data(as_text=True)
    assert path.read_bytes() == contents
    assert _saved(hosted_app, "profiler") == []
    assert hosted_uploads._own_tokens == set()
    (logged,) = [r for r in caplog.records if "can't be read" in r.getMessage()]
    assert logged.levelno == logging.ERROR and str(path) in logged.getMessage()
    assert hosted_uploads._LoggedKind.UNREADABLE in hosted_uploads._last_logged
    assert hosted_uploads._LoggedKind.EMPTIED not in hosted_uploads._last_logged


def test_a_refusal_that_drops_nothing_leaves_the_reservations_file_alone(
    hosted_app, volume, other_worker
):
    held = Reservation(bytes=1, inodes=0, pid=other_worker, created=time.time())
    _hold(hosted_app, held)
    path = reservations_path(hosted_app.config)
    before = path.stat().st_ino
    volume(0)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)
    assert path.stat().st_ino == before
    assert _reservations(hosted_app) == {"held-0": list(held)}


def test_a_rewrite_cut_short_leaves_the_last_full_file_and_refuses(
    hosted_app, volume, other_worker, monkeypatch
):
    held = Reservation(bytes=1, inodes=0, pid=other_worker, created=time.time())
    _hold(hosted_app, held)
    path = reservations_path(hosted_app.config)
    before = path.read_bytes()

    real_replace = file_locks.os.replace

    def _killed_mid_write(*args):
        raise OSError("the worker died here")

    monkeypatch.setattr(file_locks.os, "replace", _killed_mid_write)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    response = _post(client, "profiler", body)

    assert _refused(response), response.get_data(as_text=True)
    assert path.read_bytes() == before
    assert hosted_uploads._own_tokens == set()
    stale = path.with_name(path.name + ".tmp")
    assert stale.exists()
    monkeypatch.setattr(file_locks.os, "replace", real_replace)
    # The next writer replaces the stale temporary file rather than trip over it.
    assert _ok(_post(client, "profiler", body))
    assert _reservations(hosted_app) == {"held-0": list(held)}
    assert not stale.exists()


def test_an_upload_is_refused_when_the_volume_cannot_be_measured(hosted_app, volume):
    volume.unmeasurable()

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, "profiler")


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_an_upload_is_refused_while_another_worker_holds_the_reservations_too_long(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "MAX_RESERVATIONS_WAIT_SECONDS", 0)
    path = reservations_path(hosted_app.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    holder = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR)
    try:
        file_locks.fcntl.flock(holder, file_locks.fcntl.LOCK_EX)

        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )
    finally:
        os.close(holder)

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, "profiler")


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_a_zero_wait_tries_a_held_lock_once_on_a_clock_that_has_not_moved(
    tmp_path, monkeypatch
):
    # A coarse clock can still read the deadline after the first attempt.
    def _polled(_seconds):
        raise AssertionError("a zero wait polled the lock")

    path = tmp_path / "held.lock"
    holder = os.open(path, os.O_CREAT | os.O_RDWR)
    waiter = os.open(path, os.O_RDWR)
    try:
        file_locks.fcntl.flock(holder, file_locks.fcntl.LOCK_EX)
        with monkeypatch.context() as patch:
            patch.setattr(file_locks.time, "monotonic", lambda: 100.0)
            patch.setattr(file_locks.time, "sleep", _polled)

            taken = file_locks.take_flock(waiter, 0, 0.01)
    finally:
        os.close(waiter)
        os.close(holder)

    assert taken is False


def test_flock_is_unavailable_without_fcntl(monkeypatch):
    monkeypatch.setattr(file_locks, "fcntl", None)

    assert not file_locks.can_flock()


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_an_upload_is_refused_when_the_reservations_cannot_be_locked(
    hosted_app, volume
):
    path = reservations_path(hosted_app.config)
    path.with_name(path.name + ".lock").mkdir(parents=True)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)


def test_an_upload_is_refused_when_its_spool_cannot_be_made(hosted_app, volume):
    _block_the_spool(hosted_app)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, "profiler")


# The fake spool file's write buffer, pinned so the writing and flushing cases below
# stay either side of it whatever `io.DEFAULT_BUFFER_SIZE` is.
_SPOOL_BUFFER_BYTES = 8192


class _FullDisk(io.FileIO):
    """A file on a volume with no room left: every write the OS sees fails."""

    def write(self, data):
        raise _no_space()


class _FailingDisk(io.FileIO):
    """A file on a failing volume: it takes writes, and every read the OS sees fails."""

    def readinto(self, buffer):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    def readall(self):
        raise OSError(errno.EIO, os.strerror(errno.EIO))


def _spool_files_on(monkeypatch, disk) -> None:
    """Make each upload's spool file one on `disk`, buffered and unnamed as a real one
    is."""

    def _temporary_file(dir):
        path = Path(dir) / "spooled"
        spooled = io.BufferedRandom(disk(path, "w+"), buffer_size=_SPOOL_BUFFER_BYTES)
        path.unlink()
        return spooled

    monkeypatch.setattr(hosted_uploads.tempfile, "TemporaryFile", _temporary_file)


@pytest.mark.parametrize(
    "disk, part_bytes",
    [
        (None, 1),
        # Past the spool file's write buffer, so the write itself reaches the OS.
        (_FullDisk, 100 * 1024),
        # Within it, so nothing reaches the OS until the spool flushes the part.
        (_FullDisk, 100),
        # Spooled whole, then unreadable as the upload is saved.
        (_FailingDisk, 100),
    ],
    ids=["creating", "writing", "flushing", "reading back"],
)
@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_a_part_that_cannot_be_spooled_refuses_the_upload(
    hosted_app, volume, monkeypatch, kind, disk, part_bytes
):
    if disk is None:

        def _no_spool_file(dir):
            raise _no_space()

        monkeypatch.setattr(hosted_uploads.tempfile, "TemporaryFile", _no_spool_file)
    else:
        _spool_files_on(monkeypatch, disk)
    # Every part the route needs, so the one read back gets as far as being saved.
    body = _multipart([(filename, b"x" * part_bytes) for filename, _ in _UPLOADS[kind]])

    response = _post(hosted_app.test_client(), kind, body)

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, kind)


@pytest.fixture
def no_fcntl(monkeypatch):
    """A system without `fcntl`, which shares no reservations between workers."""
    monkeypatch.setattr(hosted_uploads, "can_flock", lambda: False)


def _no_reservations_file(app) -> bool:
    path = reservations_path(app.config)
    return not path.exists() and not path.with_name(path.name + ".lock").exists()


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
def test_without_fcntl_an_upload_is_checked_against_the_volume_alone(
    hosted_app, volume, no_fcntl, room, accepted
):
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + _room_for(len(body)) + room)

    response = _post(hosted_app.test_client(), "profiler", body)

    answered_as_expected = _ok if accepted else _refused
    assert answered_as_expected(response), response.get_data(as_text=True)
    assert bool(_saved(hosted_app, "profiler")) is accepted
    assert _no_reservations_file(hosted_app)
    assert hosted_uploads._own_tokens == set()


@pytest.mark.parametrize("room_runs_out", [False, True], ids=["room", "no room"])
def test_without_fcntl_an_upload_grows_against_the_volume_alone(
    hosted_app, volume, no_fcntl, monkeypatch, room_runs_out
):
    body = _stepped_upload(monkeypatch)
    grown = _record_growth(monkeypatch)
    if room_runs_out:
        volume(_PLENTY)
        volume.then(_FLOOR)

    response = _post(hosted_app.test_client(), "profiler", body)

    if room_runs_out:
        assert _refused(response), response.get_data(as_text=True)
        assert grown[-1][1] is False
    else:
        assert _ok(response), response.get_data(as_text=True)
        assert len(grown) >= 2 and all(granted for _, granted in grown)
    assert _no_reservations_file(hosted_app)
    assert hosted_uploads._own_tokens == set()


_RESERVING_WORKER = textwrap.dedent("""
    import sys
    import time
    from pathlib import Path

    from ttnn_visualizer.hosted_uploads import Reservation, Volume, reserve

    path, holder, attempts, start, room = sys.argv[1:]
    while not Path(start).exists():
        time.sleep(0.001)
    granted = 0
    for _ in range(int(attempts)):
        need = Reservation(bytes=1000, inodes=0, pid=int(holder), created=time.time())
        volume = Volume(10**12, 1 + int(room) * 1000, 0, 0, 4096)
        if reserve(Path(path), need, lambda: volume, 1) is not None:
            granted += 1
    print(granted)
    """)


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_workers_reserving_at_once_never_take_more_room_than_there_is(tmp_path):
    """Four processes race for room for exactly 100 reservations."""
    path = tmp_path / "upload-reservations.json"
    start = tmp_path / "start"
    workers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _RESERVING_WORKER,
                str(path),
                str(os.getpid()),
                "60",
                str(start),
                "100",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    granted = []
    try:
        start.touch()
        for worker in workers:
            output, _ = worker.communicate(timeout=120)
            assert worker.returncode == 0
            granted.append(int(output))
    finally:
        for worker in workers:
            worker.kill()
            worker.wait()

    assert sum(granted) == 100
    assert len(orjson.loads(path.read_bytes())) == 100


class _LockDescriptors:
    """`os` for `hosted_uploads`, counting the descriptors open on the reservations'
    lock file at once."""

    def __init__(self, lock_path):
        self._lock_path = lock_path
        self.held = set()
        self._guard = threading.Lock()
        self.most = 0

    def open(self, path, flags, mode=0o777):
        descriptor = os.open(path, flags, mode)
        if Path(path) == self._lock_path:
            with self._guard:
                self.held.add(descriptor)
                self.most = max(self.most, len(self.held))
        return descriptor

    def close(self, descriptor):
        with self._guard:
            self.held.discard(descriptor)
        os.close(descriptor)

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_uploads_waiting_on_the_reservations_hold_no_descriptor_on_their_lock(
    tmp_path, monkeypatch
):
    path = tmp_path / "upload-reservations.json"
    lock_path = path.with_name(f"{path.name}.lock")
    counting = _LockDescriptors(lock_path)
    monkeypatch.setattr(hosted_uploads, "os", counting)
    volume = Volume(10**12, 10**11, 0, 0, 4096)
    granted = []

    def _reserve():
        need = Reservation(bytes=1, inodes=0, pid=os.getpid(), created=time.time())
        granted.append(reserve(path, need, lambda: volume, 1))

    # Another worker holds the reservations while uploads in this one wait for them.
    waiters = 20
    holder = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    file_locks.fcntl.flock(holder, file_locks.fcntl.LOCK_EX)
    waiting = [threading.Thread(target=_reserve) for _ in range(waiters)]
    try:
        for thread in waiting:
            thread.start()
        assert _wait_for(lambda: counting.most, until=lambda most: most >= 1) == 1
        # Time enough for every waiter to reach the lock file, were nothing to hold
        # them back.
        time.sleep(0.3)
        assert counting.most == 1
    finally:
        file_locks.fcntl.flock(holder, file_locks.fcntl.LOCK_UN)
        os.close(holder)
        for thread in waiting:
            thread.join()

    assert len(granted) == waiters and None not in granted
    assert counting.most == 1


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
@pytest.mark.parametrize(
    "turn_took, left", [(3.0, 7.0), (11.0, 0.0)], ids=["some left", "none left"]
)
def test_the_lock_file_gets_what_the_turn_left_of_the_wait(
    tmp_path, monkeypatch, turn_took, left
):
    monkeypatch.setattr(hosted_uploads, "MAX_RESERVATIONS_WAIT_SECONDS", 10)
    readings = [100.0, 100.0 + turn_took]
    waited = []

    def _monotonic():
        assert readings, "the clock was read more than once before and once after"
        return readings.pop(0)

    def _take_flock(descriptor, wait_seconds, poll_seconds):
        waited.append(wait_seconds)
        return True

    monkeypatch.setattr(hosted_uploads, "take_flock", _take_flock)
    monkeypatch.setattr(hosted_uploads, "time", SimpleNamespace(monotonic=_monotonic))

    with hosted_uploads._held_reservations(tmp_path / "reservations.json") as shared:
        assert shared

    assert waited == [left]


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_an_upload_whose_turn_never_comes_as_it_grows_is_refused(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    real_grow = hosted_uploads.grow
    turn = hosted_uploads._reservations_turn()
    grown = []

    def _grow_with_the_turn_held(*args):
        # Another request in this worker holds the reservations past the wait, at
        # the first step only, so the release afterwards still gets its turn.
        grown.append(args)
        held, done = threading.Event(), threading.Event()

        def _hold():
            with turn:
                held.set()
                done.wait()

        holder = threading.Thread(target=_hold)
        holder.start()
        held.wait()
        wait = hosted_uploads.MAX_RESERVATIONS_WAIT_SECONDS
        hosted_uploads.MAX_RESERVATIONS_WAIT_SECONDS = 0
        try:
            return real_grow(*args)
        finally:
            hosted_uploads.MAX_RESERVATIONS_WAIT_SECONDS = wait
            done.set()
            holder.join()

    monkeypatch.setattr(hosted_uploads, "grow", _grow_with_the_turn_held)
    body = _multipart([("report/db.sqlite", b"x" * (300 * 1024))])

    response = _post(hosted_app.test_client(), "profiler", body)

    assert len(grown) == 1
    assert _refused(response), response.get_data(as_text=True)
    assert _saved(hosted_app, "profiler") == []
    assert _reservations(hosted_app) == {}
    assert hosted_uploads._own_tokens == set()
    assert hosted_uploads._open_spool_files == 0


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
@pytest.mark.parametrize(
    "failing, growths", [(1, []), (2, [False])], ids=["reserving", "growing"]
)
def test_an_upload_whose_flock_fails_is_refused_and_lets_the_lock_go(
    hosted_app, volume, monkeypatch, caplog, failing, growths
):
    body = _stepped_upload(monkeypatch)
    grown = _record_growth(monkeypatch)
    path = reservations_path(hosted_app.config)
    counting = _LockDescriptors(path.with_name(f"{path.name}.lock"))
    real_take_flock = hosted_uploads.take_flock
    calls = []

    def _take_flock(descriptor, wait_seconds, poll_seconds):
        # Not another holder but a lock that can't be taken, as on NFS without lockd.
        calls.append(descriptor)
        if len(calls) == failing:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_take_flock(descriptor, wait_seconds, poll_seconds)

    client = hosted_app.test_client()
    with monkeypatch.context() as patch:
        patch.setattr(hosted_uploads, "os", counting)
        patch.setattr(hosted_uploads, "take_flock", _take_flock)
        with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
            response = _post(client, "profiler", body)

    assert _refused(response), response.get_data(as_text=True)
    # It failed where it was meant to: before any growth, or at the first.
    assert [granted for _, granted in grown] == growths
    unchecked = [r for r in caplog.records if "can't be checked" in r.getMessage()]
    assert len(unchecked) == 1, caplog.text
    # The turn and the lock file's descriptor went back as the failure was raised.
    assert not hosted_uploads._reservations_turn().locked()
    assert counting.held == set()
    _assert_left_nothing(hosted_app, "profiler")
    assert _ok(_post(client, "profiler", body))


@pytest.mark.skipif(not file_locks.can_flock(), reason="needs POSIX file locks")
def test_an_upload_whose_turn_at_the_reservations_never_comes_is_refused(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "MAX_RESERVATIONS_WAIT_SECONDS", 0)
    turn = hosted_uploads._reservations_turn()
    # Another request in this worker holds the reservations past the wait.
    assert turn.acquire(timeout=1)
    try:
        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )
    finally:
        turn.release()

    assert _refused(response), response.get_data(as_text=True)
    assert _saved(hosted_app, "profiler") == []
    assert _reservations(hosted_app) == {}
    assert hosted_uploads._own_tokens == set()
    # Opened before the reservation was tried, and given back.
    assert hosted_uploads._open_spool_files == 0


def test_an_upload_grows_its_reservation_with_what_it_has_received(
    hosted_app, volume, monkeypatch
):
    body = _stepped_upload(monkeypatch)
    asked = _record_reservations(monkeypatch)
    grown = _record_growth(monkeypatch)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response), response.get_data(as_text=True)
    ((need, fits, _),) = asked
    assert need.bytes == UPLOAD_COPIES * _STEP
    assert fits.bytes == UPLOAD_COPIES * len(body)
    totals = [total.bytes for total, granted in grown if granted]
    assert totals == sorted(totals) and len(totals) >= 2
    # Never more than a step beyond what had arrived, nor past what was declared.
    assert totals[-1] <= UPLOAD_COPIES * len(body)
    assert totals[-1] >= UPLOAD_COPIES * 5 * _STEP
    assert _reservations(hosted_app) == {}


def test_an_upload_admitted_with_exactly_its_room_grows_into_all_of_it(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_PARTS", 2)
    grown = _record_growth(monkeypatch)
    parts = [("report/db.sqlite", b"x" * (5 * _STEP))]
    parts += [(f"report/part-{index}.txt", b"x") for index in range(6)]
    hosted_app.config["MAX_FORM_PARTS"] = len(parts)
    body = _multipart(parts)
    entries = _entries(len(parts))
    volume(
        _FLOOR + UPLOAD_COPIES * len(body) + entries * _BLOCK,
        free_inodes=50_000 + entries,
        total_inodes=1_000_000,
    )

    response = _post(hosted_app.test_client(), "profiler", body)

    # Each step is checked for what it adds, and none covers more than the upload may
    # send: while the volume's free space holds still, as it does here, the room the
    # upload was admitted with lasts to its end.
    assert _ok(response), response.get_data(as_text=True)
    assert all(granted for _, granted in grown)
    assert max(total.inodes for total, _ in grown) == entries
    assert max(total.bytes for total, _ in grown) >= UPLOAD_COPIES * 5 * _STEP


def test_a_reservation_grows_a_step_ahead_of_the_bytes_received(
    hosted_app, volume, monkeypatch
):
    # Larger than Werkzeug's 64 KiB writes, so growing with every write would show.
    step = 256 * 1024
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", step)
    grown = _record_growth(monkeypatch)
    leads = []
    real_received = hosted_uploads._UploadLease.received

    def _recording_received(lease, size):
        real_received(lease, size)
        leads.append(lease.covered_bytes - lease.received_bytes)

    monkeypatch.setattr(hosted_uploads._UploadLease, "received", _recording_received)
    part = 4 * step

    response = _post(
        hosted_app.test_client(),
        "profiler",
        _multipart([("report/db.sqlite", b"x" * part)]),
    )

    # Each step takes the reservations' lock once, and covers what has arrived and a
    # step more, never further ahead.
    assert _ok(response), response.get_data(as_text=True)
    assert 1 <= len(grown) <= part // step
    assert min(leads) >= 0
    assert max(leads) == step


@pytest.mark.parametrize("past", [0, 1], ids=["on the cover", "a byte past it"])
def test_a_reservation_grows_only_once_what_has_arrived_passes_what_it_covers(
    hosted_app, volume, monkeypatch, past
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    grown = _record_growth(monkeypatch)
    # The volume fills once the upload is admitted, so any growth is refused.
    volume(_PLENTY)
    volume.then(_FLOOR)

    response = _post(
        hosted_app.test_client(),
        "profiler",
        _multipart([("report/db.sqlite", b"x" * (_STEP + past))]),
    )

    if past:
        assert _refused(response), response.get_data(as_text=True)
        assert [granted for _, granted in grown] == [False]
        _assert_left_nothing(hosted_app, "profiler")
    else:
        assert _ok(response), response.get_data(as_text=True)
        assert grown == []


def test_a_reservation_grows_a_step_ahead_of_the_parts_received(
    hosted_app, volume, monkeypatch
):
    grown = _record_growth(monkeypatch)
    parts = [("report/db.sqlite", b"sqlite")]
    parts += [(f"report/part-{index}.txt", b"x") for index in range(119)]

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    # Grown at the 51st part to cover 101, and at the 102nd to cover 152.
    assert _ok(response), response.get_data(as_text=True)
    assert [total.inodes for total, _ in grown] == [_entries(101), _entries(152)]


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_whose_room_runs_out_as_it_arrives_is_refused_and_saves_nothing(
    hosted_app, volume, monkeypatch, kind
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    volume(_PLENTY)
    volume.then(_FLOOR)
    filename = _UPLOADS[kind][0][0]
    body = _multipart([(filename, b"x" * (300 * 1024))])

    response = _post(hosted_app.test_client(), kind, body)

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, kind)


def test_a_reservations_file_removed_mid_upload_charges_the_whole_reservation_again(
    hosted_app, volume, monkeypatch
):
    body = _stepped_upload(monkeypatch)
    real_grow, real_has_room = hosted_uploads.grow, hosted_uploads._has_room
    totals, checked = [], []

    def _grow_after_removal(path, token, total, measure, floor):
        if not totals:
            path.unlink()
        totals.append(total)
        return real_grow(path, token, total, measure, floor)

    def _recording_has_room(measure, need, reservations, floor):
        checked.append(need)
        return real_has_room(measure, need, reservations, floor)

    monkeypatch.setattr(hosted_uploads, "grow", _grow_after_removal)
    monkeypatch.setattr(hosted_uploads, "_has_room", _recording_has_room)

    response = _post(hosted_app.test_client(), "profiler", body)

    # The first check is before reading. The first step finds nothing held and charges
    # its whole total; the next, with its own entry back, charges only what it adds.
    assert _ok(response), response.get_data(as_text=True)
    assert len(totals) >= 2
    assert checked[1] == totals[0]
    assert checked[2].bytes == totals[1].bytes - totals[0].bytes
    assert _reservations(hosted_app) == {}


def _mid_upload(monkeypatch, change) -> tuple[bytes, list]:
    """The body of a stepped upload that runs `change(path)` just before its first
    growth, and a list of every growth's answer."""
    body = _stepped_upload(monkeypatch)
    real_grow = hosted_uploads.grow
    granted: list = []

    def _grow(path, token, total, measure, floor):
        if not granted:
            change(path)
        granted.append(real_grow(path, token, total, measure, floor))
        return granted[-1]

    monkeypatch.setattr(hosted_uploads, "grow", _grow)
    return body, granted


def test_a_reservations_file_damaged_mid_upload_refuses_it_and_is_left_alone(
    hosted_app, volume, monkeypatch, caplog
):
    body, granted = _mid_upload(
        monkeypatch, lambda path: _write_reservations_file(hosted_app, b"[]")
    )

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        response = _post(hosted_app.test_client(), "profiler", body)

    # Growing it fails closed, and so does giving it back, which must not raise.
    assert _refused(response), response.get_data(as_text=True)
    assert granted == [False]
    assert reservations_path(hosted_app.config).read_bytes() == b"[]"
    assert _saved(hosted_app, "profiler") == []
    assert hosted_uploads._own_tokens == set()
    assert "Could not release hosted upload reservation" in caplog.text


def test_a_volume_that_cannot_be_measured_mid_upload_refuses_it(
    hosted_app, volume, monkeypatch
):
    body, granted = _mid_upload(monkeypatch, lambda path: volume.unmeasurable())

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _refused(response), response.get_data(as_text=True)
    assert granted == [False]
    _assert_left_nothing(hosted_app, "profiler")


def test_an_upload_whose_parts_outrun_its_room_is_refused(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_PARTS", 2)
    volume(_PLENTY)
    volume.then(_FLOOR)
    parts = [("report/db.sqlite", b"sqlite")]
    parts += [(f"report/part-{index}.txt", b"x") for index in range(4)]

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    assert _refused(response), response.get_data(as_text=True)
    _assert_left_nothing(hosted_app, "profiler")


def _upload_head(declared, instance_id) -> bytes:
    """A memory report upload's request line and headers, and its one part's head."""
    return _request_head("profiler", instance_id, declared) + _part_head(
        "report/db.sqlite"
    )


def test_a_stalled_upload_holds_no_more_than_a_step_past_what_it_sent(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    sent = 4 * _STEP
    with _serving(hosted_app) as port:
        with socket.create_connection(("127.0.0.1", port)) as stalled:
            stalled.sendall(_upload_head(_GIB, "stalled") + b"x" * sent)
            held = _wait_for(
                lambda: _reservations(hosted_app),
                until=lambda held: any(
                    bytes_ >= UPLOAD_COPIES * (sent - 1024)
                    for bytes_, *_ in held.values()
                ),
            )
            ((held_bytes, *_),) = held.values()
            assert UPLOAD_COPIES * (sent - 1024) <= held_bytes
            assert held_bytes <= UPLOAD_COPIES * (sent + _STEP)
        # Hung up: the request ends, and its room and spool file go back.
        assert (
            _wait_for(lambda: _reservations(hosted_app), until=lambda held: not held)
            == {}
        )
        assert (
            _wait_for(lambda: hosted_uploads._open_spool_files, until=lambda n: n == 0)
            == 0
        )


def _send_until_hung_up(connection, data) -> None:
    with contextlib.suppress(OSError):
        connection.sendall(data)


def _read_response(connection):
    """The status line and body of a response, read as far as its Content-Length, as
    a client does: the development server drains the rest of the body before it closes.
    """
    received = b""
    while b"\r\n\r\n" not in received:
        received += connection.recv(64 * 1024)
    head, _, body = received.partition(b"\r\n\r\n")
    (length,) = re.findall(rb"(?im)^content-length:\s*(\d+)\s*$", head)
    while len(body) < int(length):
        body += connection.recv(64 * 1024)
    return head.split(b"\r\n", 1)[0], body


@pytest.mark.parametrize(
    "cause", ["room runs out", "part can't be spooled"], ids=["room", "spool"]
)
def test_a_mid_body_refusal_reaches_a_client_still_sending(
    hosted_app, volume, monkeypatch, cause
):
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", _STEP)
    if cause == "room runs out":
        volume(_PLENTY)
        volume.then(_FLOOR)
    else:
        _parts_that_cannot_spool(hosted_app, volume, monkeypatch)

    with _serving(hosted_app) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=30) as client:
            sending = threading.Thread(
                target=_send_until_hung_up,
                args=(client, _upload_head(_GIB, "mid-body") + b"x" * (300 * 1024)),
                daemon=True,
            )
            sending.start()
            status, body = _read_response(client)
        sending.join(timeout=30)

    # Answered while the client was still sending, rather than reset.
    assert status == b"HTTP/1.1 507 INSUFFICIENT STORAGE"
    assert orjson.loads(body) == {
        "error": UploadStorageFull.DEFAULT_MESSAGE,
        "reason": UPLOAD_STORAGE_FULL,
    }
    # The request ends on its server thread once the client hangs up.
    _wait_for(
        lambda: (
            _reservations(hosted_app),
            set(hosted_uploads._own_tokens),
            hosted_uploads._open_spool_files,
        ),
        until=lambda left: left == ({}, set(), 0),
    )
    _assert_left_nothing(hosted_app, "profiler")


def test_an_undeclared_size_reserves_the_request_cap():
    assert expected_upload_bytes(None, 4096) == 4096
    assert expected_upload_bytes(None, None) == UNBOUNDED_UPLOAD_RESERVATION_BYTES
    assert UNBOUNDED_UPLOAD_RESERVATION_BYTES == 1 << 30
    assert expected_upload_bytes(100, 4096) == 100
    assert expected_upload_bytes(5 << 30, None) == 5 << 30
    # Werkzeug refuses a declared size over the cap before reading any of it.
    assert expected_upload_bytes(4097, 4096) is None


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
def test_a_chunked_upload_must_fit_at_the_request_cap(
    hosted_app, volume, room, accepted
):
    hosted_app.config["MAX_CONTENT_LENGTH"] = 1 << 20
    volume(_FLOOR + _room_for(1 << 20) + room)

    response = _post(
        hosted_app.test_client(),
        "profiler",
        _multipart(_UPLOADS["profiler"]),
        environ_overrides=_CHUNKED,
    )

    assert _ok(response) is accepted, response.get_data(as_text=True)


@pytest.mark.parametrize(
    "part_bytes, status",
    [(1024, HTTPStatus.OK), (5000, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)],
    ids=["within its reservation", "past it"],
)
def test_an_uncapped_chunked_upload_ends_where_its_reservation_does(
    hosted_app, volume, monkeypatch, part_bytes, status
):
    hosted_app.config["MAX_CONTENT_LENGTH"] = None
    monkeypatch.setattr(hosted_uploads, "UNBOUNDED_UPLOAD_RESERVATION_BYTES", 4096)
    body = _multipart([("report/db.sqlite", b"x" * part_bytes)])

    response = _post(
        hosted_app.test_client(), "profiler", body, environ_overrides=_CHUNKED
    )

    assert response.status_code == status, response.get_data(as_text=True)
    assert _reservations(hosted_app) == {}


def test_an_upload_over_the_request_cap_still_gets_werkzeugs_413(hosted_app, volume):
    hosted_app.config["MAX_CONTENT_LENGTH"] = 64
    volume(0)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


@pytest.mark.parametrize(
    "server_mode, status",
    [(True, HTTPStatus.REQUEST_ENTITY_TOO_LARGE), (False, HTTPStatus.OK)],
    ids=["hosted", "local"],
)
def test_a_hosted_upload_has_a_bounded_number_of_parts_whatever_the_config(
    hosted_app, volume, monkeypatch, server_mode, status
):
    hosted_app.config["SERVER_MODE"] = server_mode
    hosted_app.config["MAX_FORM_PARTS"] = None
    asked = _record_reservations(monkeypatch)
    parts = [("report/db.sqlite", b"sqlite")]
    parts += [(f"report/part-{index}.txt", b"x") for index in range(1000)]

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    assert response.status_code == status, response.get_data(as_text=True)
    if server_mode:
        ((_, fits, _),) = asked
        assert fits.inodes == _entries(1000)


@pytest.mark.parametrize(
    "configured, parts, status",
    [
        (None, 1000, HTTPStatus.OK),
        (10, 10, HTTPStatus.OK),
        # Werkzeug refuses the first part, and the lease still ends cleanly.
        (0, 0, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
    ids=["unset", "10", "0"],
)
def test_an_upload_reserves_for_as_many_parts_as_the_request_allows(
    hosted_app, volume, monkeypatch, configured, parts, status
):
    hosted_app.config["MAX_FORM_PARTS"] = configured
    asked = _record_reservations(monkeypatch)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert response.status_code == status, response.get_data(as_text=True)
    ((_, fits, _),) = asked
    assert fits.inodes == _entries(parts)
    assert _reservations(hosted_app) == {}
    assert hosted_uploads._own_tokens == set()


def _folders_upload(count, depth=1):
    """A memory report whose parts make `count` new folders below the report's own, each
    `depth` levels deep."""
    parts = [("report/db.sqlite", b"sqlite")]
    for index in range(count // depth):
        nested = "/".join(f"d{index}-{level}" for level in range(depth))
        parts.append((f"report/{nested}/f.txt", b"x"))
    return _multipart(parts)


@pytest.mark.parametrize(
    "server_mode, count, depth, status",
    [
        # The report's own folder is one of them.
        (True, MAX_HOSTED_UPLOAD_FOLDERS - 1, 1, HTTPStatus.OK),
        (True, MAX_HOSTED_UPLOAD_FOLDERS, 1, HTTPStatus.BAD_REQUEST),
        (
            True,
            MAX_HOSTED_UPLOAD_FOLDERS,
            MAX_HOSTED_UPLOAD_FOLDERS,
            HTTPStatus.BAD_REQUEST,
        ),
        (False, MAX_HOSTED_UPLOAD_FOLDERS, 1, HTTPStatus.OK),
    ],
    ids=["hosted at the limit", "hosted over it", "hosted, one deep path", "local"],
)
def test_a_hosted_upload_may_make_a_bounded_number_of_folders(
    hosted_app, volume, server_mode, count, depth, status
):
    hosted_app.config["SERVER_MODE"] = server_mode
    _upload_directory(hosted_app, "profiler").mkdir(parents=True, exist_ok=True)

    response = _post(
        hosted_app.test_client(), "profiler", _folders_upload(count, depth)
    )

    assert response.status_code == status, response.get_data(as_text=True)
    if status == HTTPStatus.BAD_REQUEST:
        assert response.get_json() == {
            "error": "An upload may make at most 128 folders."
        }
        _assert_left_nothing(hosted_app, "profiler")
    else:
        assert _reservations(hosted_app) == {}
        assert hosted_uploads._own_tokens == set()


def _failed_save(error):
    def _save(*args, **kwargs):
        raise error

    return _save


_OUTCOMES = {
    "saved": ([("report/db.sqlite", b"sqlite")], None, HTTPStatus.OK),
    "refused by validation": ([("report/notes.txt", b"x")], None, HTTPStatus.OK),
    "refused while saving": (
        [("report/db.sqlite", b"sqlite")],
        DataFormatError(),
        HTTPStatus.UNPROCESSABLE_ENTITY,
    ),
    "failed while saving": (
        [("report/db.sqlite", b"sqlite")],
        RuntimeError("disk gone"),
        HTTPStatus.INTERNAL_SERVER_ERROR,
    ),
    "failed after saving": (
        [
            ("report/db.sqlite", b"sqlite"),
            ("report/config.json", bytes.fromhex("FFFE7B007D00")),
        ],
        None,
        HTTPStatus.INTERNAL_SERVER_ERROR,
    ),
    "too many parts": (
        [("report/db.sqlite", b"sqlite")]
        + [(f"report/part-{index}.txt", b"x") for index in range(1000)],
        None,
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
    ),
}


@pytest.mark.parametrize("outcome", sorted(_OUTCOMES))
def test_the_reserved_room_goes_back_however_the_upload_ends(
    hosted_app, volume, monkeypatch, outcome
):
    parts, save_error, status = _OUTCOMES[outcome]
    if save_error is not None:
        monkeypatch.setattr(views, "save_uploaded_files", _failed_save(save_error))
    asked = _record_reservations(monkeypatch)

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    assert response.status_code == status, response.get_data(as_text=True)
    assert len(asked) == 1 and asked[0][2] is not None
    assert _reservations(hosted_app) == {}
    assert hosted_uploads._own_tokens == set()
    assert hosted_uploads._open_spool_files == 0


_SCANNERS = {"unscanned": None, "scanned": "true"}


@pytest.mark.parametrize("scanner", sorted(_SCANNERS))
def test_a_hosted_upload_with_a_sqlite_journal_is_refused_and_leaves_nothing(
    hosted_app, volume, scanner
):
    hosted_app.config["MALWARE_SCANNER"] = _SCANNERS[scanner]
    body = _multipart(
        [("report/db.sqlite", b"sqlite"), ("report/db.sqlite-journal", b"journal")]
    )

    response = _post(hosted_app.test_client(), "profiler", body)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json() == {"error": UploadHoldsUnfinishedWrite.DEFAULT_MESSAGE}
    _assert_left_nothing(hosted_app, "profiler")
    assert list(upload_spool_directory(hosted_app.config).iterdir()) == []


@pytest.mark.parametrize("scanner", sorted(_SCANNERS))
def test_a_hosted_upload_keeps_its_wal_and_leaves_out_its_wal_index(
    hosted_app, volume, scanner
):
    hosted_app.config["MALWARE_SCANNER"] = _SCANNERS[scanner]
    body = _multipart(
        [
            ("report/db.sqlite", b"sqlite"),
            ("report/db.sqlite-wal", b"wal"),
            ("report/db.sqlite-shm", b"shm"),
        ]
    )

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response), response.get_data(as_text=True)
    (report,) = _saved(hosted_app, "profiler")
    assert sorted(path.name for path in report.iterdir()) == [
        "db.sqlite",
        "db.sqlite-wal",
    ]
    assert _reservations(hosted_app) == {}
    assert list(upload_spool_directory(hosted_app.config).iterdir()) == []


class _WatchedBody(io.BytesIO):
    """A request body that counts every read of it."""

    def __init__(self, data):
        super().__init__(data)
        self.reads = 0

    def read(self, *args):
        self.reads += 1
        return super().read(*args)

    def readinto(self, buffer):
        self.reads += 1
        return super().readinto(buffer)

    def readline(self, *args):
        self.reads += 1
        return super().readline(*args)


# Bodies that aren't multipart/form-data, as the browser's `FormData` always is.
_NOT_MULTIPART = {
    "urlencoded": ("application/x-www-form-urlencoded", b"files=" + b"x" * 4096),
    "json": ("application/json", b'{"files": []}'),
    "text": ("text/plain", b"files"),
    "no type": (None, b"files"),
    "mixed multipart": (
        f"multipart/mixed; boundary={_BOUNDARY}",
        _multipart(_UPLOADS["profiler"]),
    ),
}


@pytest.mark.parametrize("body_type", sorted(_NOT_MULTIPART))
@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_a_hosted_upload_that_is_not_multipart_is_refused_unread(
    hosted_app, volume, monkeypatch, kind, body_type
):
    content_type, body = _NOT_MULTIPART[body_type]
    watched = _WatchedBody(body)
    asked = _record_reservations(monkeypatch)
    opened = _record_spools(monkeypatch)

    response = hosted_app.test_client().post(
        f"/api/local/upload/{kind}",
        query_string={"instanceId": "mine"},
        data=body,
        content_type=content_type,
        environ_overrides={"wsgi.input": watched},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.get_json() == {"error": NOT_MULTIPART_REFUSAL}
    assert watched.reads == 0
    assert asked == []
    assert opened == []
    assert volume.measured == []
    _assert_left_nothing(hosted_app, kind)
    assert not reservations_path(hosted_app.config).exists()


def test_a_local_upload_that_is_not_multipart_is_read_as_before(hosted_app, volume):
    hosted_app.config["SERVER_MODE"] = False
    content_type, body = _NOT_MULTIPART["urlencoded"]
    watched = _WatchedBody(body)

    response = hosted_app.test_client().post(
        "/api/local/upload/profiler",
        query_string={"instanceId": "mine"},
        data=body,
        content_type=content_type,
        environ_overrides={"wsgi.input": watched},
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert watched.reads > 0


def test_an_upload_refused_for_its_instance_reserves_nothing(
    hosted_app, volume, monkeypatch
):
    owner = hosted_app.test_client()
    assert _ok(_post(owner, "npe", _multipart(_UPLOADS["npe"]), instance_id="taken"))
    asked = _record_reservations(monkeypatch)

    response = _post(
        hosted_app.test_client(),
        "npe",
        _multipart(_UPLOADS["npe"]),
        instance_id="taken",
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert asked == []


def test_every_hosted_route_that_reads_uploaded_files_reserves_room_for_them(app):
    """A hosted route that parses multipart spools to the upload volume, so it must
    reserve room there first. Reading any of these parses the whole body."""
    reading = {}
    for rule in app.url_map.iter_rules():
        view = app.view_functions[rule.endpoint]
        if is_local_only(view):
            continue
        try:
            source = inspect.getsource(inspect.unwrap(view))
        except (OSError, TypeError):
            continue
        if re.search(r"\brequest\.(files|form|values)\b", source):
            reading[rule.rule] = getattr(view, HOSTED_UPLOAD_SPACE_MARKER, False)

    assert set(reading) == {
        "/api/local/upload/profiler",
        "/api/local/upload/performance",
        "/api/local/upload/npe",
    }
    assert all(reading.values()), reading


def _record_spools(monkeypatch) -> list:
    """Every (folder, spool) a hosted request opens to spool its parts to."""
    opened = []
    real_spool = hosted_uploads._UploadSpool

    def _recording_spool(directory):
        spool = real_spool(directory)
        opened.append((directory, spool))
        return spool

    monkeypatch.setattr(hosted_uploads, "_UploadSpool", _recording_spool)
    return opened


def test_a_hosted_upload_read_without_a_reservation_raises(
    hosted_app, volume, monkeypatch
):
    opened = _record_spools(monkeypatch)

    with hosted_app.test_request_context(
        "/api/local/upload/profiler",
        method="POST",
        data=_multipart(_UPLOADS["profiler"]),
        content_type=f"multipart/form-data; boundary={_BOUNDARY}",
    ):
        with pytest.raises(RuntimeError, match="hosted_upload_space_required"):
            request.files.getlist("files")

    assert opened == []
    assert not upload_spool_directory(hosted_app.config).exists()
    assert volume.measured == []
    assert not reservations_path(hosted_app.config).exists()


def test_every_part_of_a_hosted_upload_spools_to_one_file_on_the_upload_volume(
    hosted_app, volume, monkeypatch, tmp_path
):
    # Anything spooled to the system's temporary directory now fails the upload.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "no-system-temp"))
    opened = _record_spools(monkeypatch)
    parts = [
        ("report/db.sqlite", b"sqlite"),
        ("report/config.json", b"{}"),
        ("report/notes.txt", b"small"),
    ]

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    assert _ok(response), response.get_data(as_text=True)
    spool = upload_spool_directory(hosted_app.config)
    ((directory, spooled),) = opened
    assert directory == spool
    assert spooled.size == sum(len(body) for _, body in parts)
    assert spooled.closed
    assert hosted_uploads._open_spool_files == 0
    assert list(spool.iterdir()) == []


def test_a_spool_file_remakes_a_spool_folder_removed_meanwhile(tmp_path):
    spool = tmp_path / "removed" / ".upload-spool"

    hosted_uploads._UploadSpool(spool).close()

    assert spool.is_dir()
    assert list(spool.iterdir()) == []
    assert hosted_uploads._open_spool_files == 0


def test_each_part_reads_back_only_its_own_stretch_of_the_spool(tmp_path):
    spool = hosted_uploads._UploadSpool(tmp_path)
    try:
        first = hosted_uploads._SpooledPart(spool, None)
        first.write(b"first part")
        first.seek(0)
        # Read before the next part is written, which must still land after this one.
        assert first.read(5) == b"first"
        second = hosted_uploads._SpooledPart(spool, None)
        second.write(b"second")
        second.seek(0)
        into = bytearray(3)

        # Read in turns, so each read starts where the other left the shared file.
        assert second.readinto(into) == 3 and into == b"sec"
        assert first.read() == b" part"
        assert first.read() == b""
        assert second.read() == b"ond"
        assert second.seek(-4, io.SEEK_END) == 2 and second.tell() == 2
        assert second.read(100) == b"cond"
        assert first.seek(3) == 3 and first.seek(2, io.SEEK_CUR) == 5
        assert first.read() == b" part"
        with pytest.raises(ValueError):
            first.seek(-1)
        assert first.seek(100) == 100 and first.read() == b""
        assert first.seek(0) == 0 and first.read(0) == b""
        assert first.read(None) == b"first part"
        third = hosted_uploads._SpooledPart(spool, None)
        assert third.write(bytearray(b"by")) == 2
        assert third.write(memoryview(b"tes")) == 3
        third.seek(0)
        assert third.read() == b"bytes"
    finally:
        spool.close()
    assert hosted_uploads._open_spool_files == 0


def test_a_spool_file_gives_its_slot_back_once_however_it_ends(tmp_path):
    closed = hosted_uploads._UploadSpool(tmp_path)
    dropped = hosted_uploads._UploadSpool(tmp_path)
    assert hosted_uploads._open_spool_files == 2

    closed.close()
    closed.close()
    assert hosted_uploads._open_spool_files == 1

    file = dropped._file
    del dropped
    gc.collect()

    assert file.closed
    assert hosted_uploads._open_spool_files == 0


class _FullVolumeFile:
    """A spool file whose writes are buffered, then fail when flushed, as a full volume's
    do."""

    def __init__(self, file):
        self._file = file

    def seek(self, offset):
        return self._file.seek(offset)

    def write(self, data):
        return self._file.write(data)

    def flush(self):
        raise OSError(errno.ENOSPC, "No space left on device")


def test_a_spooled_write_that_fails_does_so_for_its_own_part(tmp_path):
    spool = hosted_uploads._UploadSpool(tmp_path)
    try:
        part = hosted_uploads._SpooledPart(spool, None)
        spool._file = _FullVolumeFile(spool._file)

        with pytest.raises(UploadStorageFull) as refused:
            part.write(b"part")
        assert isinstance(refused.value.__cause__, OSError)
    finally:
        spool.close()


def test_a_write_whose_growth_is_refused_leaves_the_spool_unchanged(
    tmp_path, monkeypatch
):
    step = 64
    monkeypatch.setattr(hosted_uploads, "UPLOAD_RESERVATION_STEP_BYTES", step)
    monkeypatch.setattr(hosted_uploads, "grow", lambda *args: False)
    lease = hosted_uploads._UploadLease(
        path=tmp_path / "reservations",
        spool=tmp_path,
        configured_min_free_bytes=None,
        body_limit=10 * step,
        parts_limit=10,
    )
    lease.token = "token"
    spool = hosted_uploads._UploadSpool(tmp_path)
    try:
        part = hosted_uploads._SpooledPart(spool, lease)
        assert part.write(b"x" * step) == step

        # Every byte spooled is reserved first, so one past the cover is never written.
        with pytest.raises(UploadStorageFull):
            part.write(b"y")
        assert spool.size == step
        assert os.fstat(spool._file.fileno()).st_size == step
        assert part.seek(0, io.SEEK_END) == step
        part.seek(0)
        assert part.read() == b"x" * step
    finally:
        spool.close()


def test_a_spooled_part_lends_out_no_descriptor_and_grows_only_while_newest(tmp_path):
    spool = hosted_uploads._UploadSpool(tmp_path)
    try:
        first = hosted_uploads._SpooledPart(spool, None)
        assert first.readable() and first.writable() and first.seekable()
        assert first.write(b"one") == 3
        first.seek(0)
        # Only at its end: written from here, it would land at the spool's end.
        with pytest.raises(RuntimeError):
            first.write(b"x")
        first.seek(0, io.SEEK_END)
        second = hosted_uploads._SpooledPart(spool, None)
        second.write(b"two")

        # The spool's descriptor reads every part, so no part may hand it out.
        with pytest.raises(io.UnsupportedOperation):
            first.fileno()
        with pytest.raises(RuntimeError):
            first.write(b"more")
        with pytest.raises(ValueError):
            first.seek(0, 3)
        first.close()
        closed_calls = (
            first.read,
            lambda: first.write(b"x"),
            lambda: first.seek(0),
            first.tell,
        )
        for after_close in closed_calls:
            with pytest.raises(ValueError):
                after_close()
        assert not spool.closed
        assert second.seek(0) == 0 and second.read() == b"two"
    finally:
        spool.close()


@pytest.mark.parametrize("scanned", [False, True], ids=["unscanned", "scanned"])
def test_a_report_of_many_files_is_saved_byte_for_byte(hosted_app, volume, scanned):
    if scanned:
        hosted_app.config["MALWARE_SCANNER"] = "true"
    # Sizes either side of Werkzeug's 64 KiB reads, an empty part, and a few hundred
    # small ones, as a performance report with an `npe_viz` folder has.
    sizes = [0, 1, 65_535, 65_536, 65_537, 200_000]
    sizes += [97 * index for index in range(1, 295)]
    sent = {
        # Past a reservation step, as a real device log is: its writes grow the
        # reservation partway through the part.
        "perf/profile_log_device.csv": os.urandom(UPLOAD_RESERVATION_STEP_BYTES + 1),
        "perf/ops_perf_results_2026.csv": os.urandom(5000),
        "perf/npe_viz/manifest.json": b'{"traces": []}',
    }
    for index, size in enumerate(sizes):
        sent[f"perf/npe_viz/_ID{index}.npeviz.zst"] = os.urandom(size)

    response = _post(
        hosted_app.test_client(), "performance", _multipart(list(sent.items()))
    )

    assert _ok(response), response.get_data(as_text=True)
    (report,) = _saved(hosted_app, "performance")
    for name, contents in sent.items():
        assert (report / name.split("/", 1)[1]).read_bytes() == contents, name
    assert hosted_uploads._open_spool_files == 0


def _open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def test_uploads_of_many_small_parts_at_once_hold_one_spool_file_each(
    hosted_app, volume
):
    uploads, parts = 3, 300
    closing = f"--{_BOUNDARY}--\r\n".encode()
    counts_descriptors = os.path.isdir("/dev/fd")
    with _serving(hosted_app) as port:
        before = _open_descriptors() if counts_descriptors else 0
        sent = []
        try:
            for index in range(uploads):
                body = _multipart(
                    _UPLOADS["performance"]
                    + [
                        (f"perf/npe_viz/_ID{part}.zst", b"x" * 512)
                        for part in range(parts)
                    ]
                )
                connection = socket.create_connection(("127.0.0.1", port))
                connection.settimeout(60)
                # Every part but the closing boundary: the request stays mid-body,
                # with each part it has read still held.
                connection.sendall(
                    _request_head("performance", f"many{index}", len(body))
                    + body[: -len(closing)]
                )
                sent.append(connection)

            # Each has read its 102nd part once its reservation covers 152.
            held = _wait_for(
                lambda: _reservations(hosted_app),
                until=lambda held: len(held) == uploads
                and all(inodes >= _entries(152) for _, inodes, *_ in held.values()),
            )
            assert len(held) == uploads, held
            assert all(inodes >= _entries(152) for _, inodes, *_ in held.values())
            assert hosted_uploads._open_spool_files == uploads
            if counts_descriptors:
                added = _open_descriptors() - before
                # Each holds a socket at either end, as client and server share this
                # process, its thread's database connection and one spool file, and
                # may hold the reservations' lock for a moment: never one file per
                # part, 100 and more here.
                assert added <= 5 * uploads, added

            # Finished, every upload is saved.
            for connection in sent:
                connection.sendall(closing)
                assert connection.recv(64).startswith(b"HTTP/1.1 200")
        finally:
            for connection in sent:
                connection.close()
            assert (
                _wait_for(
                    lambda: hosted_uploads._open_spool_files, until=lambda n: n == 0
                )
                == 0
            )
    assert len(_saved(hosted_app, "performance")) == uploads
    assert (
        _wait_for(lambda: _reservations(hosted_app), until=lambda held: not held) == {}
    )


_STALLING_CLIENT = textwrap.dedent("""
    import socket
    import sys
    from pathlib import Path

    port, requests = int(sys.argv[1]), sys.argv[2:]
    sys.stdin.readline()
    held = []
    for request in requests:
        connection = socket.create_connection(("127.0.0.1", port))
        connection.sendall(Path(request).read_bytes())
        held.append(connection)
    print("sent", flush=True)
    sys.stdin.read()
    """)


@pytest.mark.skipif(
    not os.path.isdir("/dev/fd"), reason="counts descriptors in /dev/fd"
)
def test_uploads_at_the_budget_stay_within_their_share_of_the_open_file_limit(
    hosted_app, volume, monkeypatch, tmp_path
):
    # The budget comes from the soft limit: three quarters of 16, at three each, is 4.
    soft_limit = 16
    monkeypatch.setattr(hosted_uploads, "resource", _open_file_limits(soft_limit))
    budget = hosted_uploads._spool_file_budget()
    assert budget == 4
    # Each stops partway through its first part, which is still arriving.
    part = _part_head("report/db.sqlite") + b"x" * 1024
    requests = []
    for index in range(budget):
        request_path = tmp_path / f"held-{index}"
        request_path.write_bytes(
            _request_head("profiler", f"held{index}", len(part) + 1024) + part
        )
        requests.append(str(request_path))
    with _serving(hosted_app) as port:
        # From another process, so that what is counted here is the server's alone,
        # and only once its pipes to this one are counted in what was open before.
        client = subprocess.Popen(
            [sys.executable, "-c", _STALLING_CLIENT, str(port), *requests],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            before = _open_descriptors()
            client.stdin.write("go\n")
            client.stdin.flush()
            assert select.select([client.stdout], [], [], 30)[0], "nothing was sent"
            assert client.stdout.readline() == "sent\n"
            assert (
                _wait_for(
                    lambda: len(_reservations(hosted_app)), until=lambda n: n == budget
                )
                == budget
            )
            # Every upload admitted, and none still holding the reservations' lock.
            assert not _wait_for(
                lambda: hosted_uploads._reservations_turn().locked(),
                until=lambda locked: not locked,
            )

            assert hosted_uploads._open_spool_files == budget
            # Three each for the four, which is all of their share: this counts the
            # whole process, so a descriptor opened meanwhile for anything else fails
            # it, on purpose.
            added = _open_descriptors() - before
            assert added <= soft_limit * hosted_uploads.UPLOADS_SHARE_OF_OPEN_FILES
            # And at the budget, the next upload is refused.
            assert _refused(
                _post(
                    hosted_app.test_client(),
                    "profiler",
                    _multipart(_UPLOADS["profiler"]),
                )
            )
        finally:
            client.stdin.close()
            try:
                client.wait(timeout=30)
            finally:
                if client.poll() is None:
                    client.kill()
                    client.wait()
                client.stdout.close()
            assert (
                _wait_for(
                    lambda: hosted_uploads._open_spool_files, until=lambda n: n == 0
                )
                == 0
            )


def test_an_upload_past_the_workers_spool_budget_is_refused_until_one_closes(
    hosted_app, volume, monkeypatch, caplog
):
    monkeypatch.setattr(hosted_uploads, "_spool_file_budget", lambda: 2)
    spool = upload_spool_directory(hosted_app.config)
    # Two uploads in flight in this worker, each holding its spool file.
    held = [hosted_uploads._UploadSpool(spool) for _ in range(2)]
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["performance"])
    asked = _record_reservations(monkeypatch)
    try:
        with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
            refused = [_post(client, "performance", body) for _ in range(2)]

        assert all(_refused(response) for response in refused), refused
        # Refused before the reservations every worker shares were touched.
        assert asked == []
        assert _saved(hosted_app, "performance") == []
        assert hosted_uploads._open_spool_files == 2
        warnings = [r for r in caplog.records if "spool files open" in r.message]
        assert len(warnings) == 1

        held.pop().close()
        response = _post(client, "performance", body)

        assert _ok(response), response.get_data(as_text=True)
        assert hosted_uploads._open_spool_files == 1
    finally:
        for spooled in held:
            spooled.close()
    assert hosted_uploads._open_spool_files == 0


def test_an_upload_holds_its_spool_slot_before_any_of_its_body_arrives(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "_spool_file_budget", lambda: 1)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])
    with _serving(hosted_app) as port:
        with socket.create_connection(("127.0.0.1", port)) as waiting:
            waiting.sendall(_request_head("profiler", "waiting", len(body)))
            assert (
                _wait_for(
                    lambda: hosted_uploads._open_spool_files, until=lambda n: n == 1
                )
                == 1
            )

            assert _refused(_post(client, "profiler", body))
        assert (
            _wait_for(lambda: hosted_uploads._open_spool_files, until=lambda n: n == 0)
            == 0
        )
        assert _ok(_post(client, "profiler", body))


@pytest.mark.parametrize("kind", ["profiler", "performance"])
def test_a_body_cut_short_closes_its_spool_and_gives_its_room_back(
    hosted_app, volume, kind
):
    # How a hang-up reaches the app under gunicorn: a body that ends early, which
    # Werkzeug parses as no parts at all.
    body = _multipart(_UPLOADS[kind])
    cut_short = body[: body.rindex(f"--{_BOUNDARY}--".encode())]

    response = _post(hosted_app.test_client(), kind, cut_short)

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert response.get_json()["status"] == ConnectionTestStates.FAILED.value
    assert _saved(hosted_app, kind) == []
    assert _reservations(hosted_app) == {}
    assert hosted_uploads._own_tokens == set()
    assert hosted_uploads._open_spool_files == 0


class _FileThatFailsToClose:
    def __init__(self, file):
        self._file = file

    def __getattr__(self, name):
        return getattr(self._file, name)

    def close(self):
        self._file.close()
        raise OSError(errno.EIO, "Input/output error")


def test_a_spool_file_that_fails_to_close_leaves_the_response_alone(
    hosted_app, volume, monkeypatch, caplog
):
    real_spool_file = hosted_uploads._spool_file
    monkeypatch.setattr(
        hosted_uploads,
        "_spool_file",
        lambda directory: _FileThatFailsToClose(real_spool_file(directory)),
    )
    body = _multipart([("report/notes.txt", b"not a report")])

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        response = _post(hosted_app.test_client(), "profiler", body)

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert response.get_json()["status"] == ConnectionTestStates.FAILED.value
    assert hosted_uploads._open_spool_files == 0
    assert any("Could not close" in record.message for record in caplog.records)


def test_a_worker_without_a_budget_takes_uploads_whatever_it_holds(
    hosted_app, volume, monkeypatch
):
    monkeypatch.setattr(hosted_uploads, "_spool_file_budget", lambda: None)
    spool = upload_spool_directory(hosted_app.config)
    held = [hosted_uploads._UploadSpool(spool) for _ in range(3)]
    try:
        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )

        assert _ok(response), response.get_data(as_text=True)
        assert hosted_uploads._open_spool_files == 3
    finally:
        for spooled in held:
            spooled.close()


def _open_file_limits(soft_limit):
    """A stand-in for `resource` whose open-file limit is `soft_limit`."""

    def _getrlimit(which):
        assert which == "nofile"
        return soft_limit, 1 << 40

    return SimpleNamespace(
        RLIMIT_NOFILE="nofile", RLIM_INFINITY=-1, getrlimit=_getrlimit
    )


@pytest.mark.parametrize(
    "soft_limit, budget",
    [(1024, 256), (1023, 255), (65_536, 16_384), (3, 1), (-1, None)],
    ids=["1024", "1023", "65536", "tiny", "unlimited"],
)
def test_a_worker_spools_at_most_a_quarter_of_its_open_file_limit(
    monkeypatch, soft_limit, budget
):
    # Literals: three quarters of the limit for uploads, at three descriptors each, is
    # a quarter of it in spool files.
    monkeypatch.setattr(hosted_uploads, "resource", _open_file_limits(soft_limit))

    assert hosted_uploads._spool_file_budget() == budget


def test_a_worker_without_open_file_limits_spools_without_a_budget(monkeypatch):
    monkeypatch.setattr(hosted_uploads, "resource", None)

    assert hosted_uploads._spool_file_budget() is None


def _parse_peak(app, parts) -> int:
    """The most traced memory a hosted upload of `parts` takes to parse, reserved for as
    the upload routes reserve before reading."""
    body = _multipart(parts)
    with app.test_request_context(
        "/api/local/upload/profiler",
        method="POST",
        input_stream=io.BytesIO(body),
        content_length=len(body),
        content_type=f"multipart/form-data; boundary={_BOUNDARY}",
    ):
        assert hosted_uploads._reserve_for_this_upload() is None
        tracemalloc.start()
        try:
            files = request.files.getlist("files")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(files) == len(parts)
        assert files[-1].read() == parts[-1][1]
    assert _reservations(app) == {}
    return peak


def test_an_upload_holds_far_less_memory_than_its_parts(hosted_app, volume):
    parts = [("report/db.sqlite", b"sqlite")]
    parts += [(f"report/part-{index}.bin", b"x" * 32 * 1024) for index in range(200)]

    peak = _parse_peak(hosted_app, parts)

    # Werkzeug's buffers and a record per part, nothing that grows with the bytes sent:
    # about 445 KB was measured for this 6.3 MB body.
    assert peak < len(_multipart(parts)) // 8, peak


def test_an_upload_of_many_small_parts_holds_a_little_memory_for_each(
    hosted_app, volume
):
    parts = [("report/db.sqlite", b"sqlite")]
    parts += [
        (f"report/part-{index}.txt", b"x" * 64)
        for index in range(HOSTED_MAX_FORM_PARTS - 1)
    ]

    peak = _parse_peak(hosted_app, parts)

    # A record for each part, with no buffer or file of its own: about 1,330 bytes a
    # part was measured.
    assert peak < len(parts) * 2_500, peak


def test_the_volume_is_measured_as_an_unprivileged_writer_sees_it(
    tmp_path, monkeypatch, real_upload_volume
):
    # Every field differs, so taking the wrong one shows: what an unprivileged writer
    # may use rather than all that is free, in the unit the volume allocates in rather
    # than its preferred I/O size. A real volume moves too much to pin this.
    asked = []

    def _statvfs(path):
        asked.append(path)
        return SimpleNamespace(
            f_bsize=1 << 20,
            f_frsize=4096,
            f_blocks=1000,
            f_bfree=600,
            f_bavail=500,
            f_files=900,
            f_ffree=400,
            f_favail=300,
        )

    monkeypatch.setattr(hosted_uploads.os, "statvfs", _statvfs, raising=False)

    assert hosted_uploads.measure_volume(tmp_path) == Volume(
        total_bytes=1000 * 4096,
        free_bytes=500 * 4096,
        total_inodes=900,
        free_inodes=300,
        block_bytes=4096,
    )
    assert asked == [tmp_path]


def test_a_test_that_fakes_no_volume_never_measures_the_runners_disk(
    hosted_app, monkeypatch
):
    def _statvfs(path):
        raise AssertionError("measured the runner's disk")

    monkeypatch.setattr(hosted_uploads.os, "statvfs", _statvfs, raising=False)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)


@pytest.mark.skipif(not hasattr(os, "statvfs"), reason="needs statvfs")
def test_a_real_volume_is_measured_consistently(tmp_path, real_upload_volume):
    # Its free space and inodes move with every write on the machine, and on APFS so
    # does its inode total, so only what one reading must agree on is compared.
    measured = hosted_uploads.measure_volume(tmp_path)

    assert 0 <= measured.free_bytes <= measured.total_bytes
    assert 0 <= measured.free_inodes <= measured.total_inodes
    assert measured.block_bytes == os.statvfs(tmp_path).f_frsize


def test_refusals_are_logged_at_most_once_a_minute(hosted_app, volume, caplog):
    volume(0)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        statuses = [_post(client, "profiler", body).status_code for _ in range(3)]

    assert statuses == [HTTPStatus.INSUFFICIENT_STORAGE] * 3
    refusals = [r for r in caplog.records if "Refusing hosted uploads" in r.message]
    assert len(refusals) == 1


def test_refusal_logs_and_sweeps_start_again_after_a_minute(
    hosted_app, volume, fake_clock, caplog
):
    volume(0)
    spool = upload_spool_directory(hosted_app.config)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    def _upload_after(seconds):
        fake_clock.advance(seconds)
        abandoned = spool / f"scan-{_GONE_PID}-abandoned"
        abandoned.parent.mkdir(parents=True, exist_ok=True)
        abandoned.write_bytes(b"x")
        with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
            caplog.clear()
            assert _refused(_post(client, "profiler", body))
        logged = any("Refusing hosted uploads" in r.message for r in caplog.records)
        return logged, not abandoned.exists()

    assert _upload_after(0) == (True, True)
    assert _upload_after(59) == (False, False)
    assert _upload_after(2) == (True, True)


def test_each_kind_of_refusal_is_logged_at_most_once_a_minute_on_its_own(
    fake_clock, caplog
):
    full, unchecked = (
        hosted_uploads._LoggedKind.FULL,
        hosted_uploads._LoggedKind.UNCHECKED,
    )

    def _logged_after(seconds, kind):
        fake_clock.advance(seconds)
        caplog.clear()
        hosted_uploads._log_throttled(kind, logging.WARNING, "refused: %s", kind.name)
        return [record.getMessage() for record in caplog.records]

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        assert _logged_after(0, full) == ["refused: FULL"]
        assert _logged_after(0, unchecked) == ["refused: UNCHECKED"]
        assert _logged_after(59, full) == []
        assert _logged_after(2, full) == ["refused: FULL"]


def _damaged_reservations(app, volume, monkeypatch):
    _write_reservations_file(app, b"[]")
    return "can't be read", _refused


def _emptied_reservations(app, volume, monkeypatch):
    # Refused for room, so nothing rewrites the empty file and every upload reads it.
    _write_reservations_file(app, b"")
    volume(0)
    return "read as holding none", _refused


def _unmeasurable_volume(app, volume, monkeypatch):
    volume.unmeasurable()
    return "can't be measured", _refused


def _spool_in_the_way(app, volume, monkeypatch):
    _block_the_spool(app)
    return "its spool can't be created", _refused


def _parts_that_cannot_spool(app, volume, monkeypatch):
    _spool_files_on(monkeypatch, _FullDisk)
    return "a part can't be spooled", _refused


def _parts_that_cannot_be_read_back(app, volume, monkeypatch):
    _spool_files_on(monkeypatch, _FailingDisk)
    return "a part can't be read back", _refused


def _no_room(app, volume, monkeypatch):
    volume(0)
    return "free on the upload volume", _refused


def _reservations_that_cannot_be_held(app, volume, monkeypatch):
    def _unavailable(path):
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(hosted_uploads, "_held_reservations", _unavailable)
    return "can't be checked", _refused


def _no_spool_budget(app, volume, monkeypatch):
    monkeypatch.setattr(hosted_uploads, "_spool_file_budget", lambda: 0)
    return "spool files open", _refused


def _releases_that_fail(app, volume, monkeypatch):
    real_held_reservations = hosted_uploads._held_reservations
    calls = []

    def _failing_every_release(path):
        # Each upload holds the reservations twice: to reserve, then to release.
        calls.append(path)
        if len(calls) % 2 == 0:
            raise OSError("the lock file went away")
        return real_held_reservations(path)

    monkeypatch.setattr(hosted_uploads, "_held_reservations", _failing_every_release)
    return "Could not release hosted upload reservation", _ok


def _spool_files_that_fail_to_close(app, volume, monkeypatch):
    # A part whose flush failed is still buffered, so its spool file fails to close.
    _spool_files_on(monkeypatch, _FullDisk)
    return "Could not close a hosted upload spool file", _refused


# How to bring about each kind `_log_throttled` throttles, at each place it is logged:
# each returns what it logs and how every upload then ends.
_LOGGED_KINDS = {
    hosted_uploads._LoggedKind.FULL: [_no_room],
    hosted_uploads._LoggedKind.UNCHECKED: [_reservations_that_cannot_be_held],
    hosted_uploads._LoggedKind.UNMEASURABLE: [_unmeasurable_volume],
    hosted_uploads._LoggedKind.UNREADABLE: [_damaged_reservations],
    hosted_uploads._LoggedKind.EMPTIED: [_emptied_reservations],
    hosted_uploads._LoggedKind.SPOOL_UNMADE: [_spool_in_the_way],
    hosted_uploads._LoggedKind.UNSPOOLED: [_parts_that_cannot_spool],
    hosted_uploads._LoggedKind.NOT_READ_BACK: [_parts_that_cannot_be_read_back],
    hosted_uploads._LoggedKind.AT_SPOOL_BUDGET: [_no_spool_budget],
    hosted_uploads._LoggedKind.UNRELEASED: [_releases_that_fail],
    hosted_uploads._LoggedKind.UNCLOSED: [_spool_files_that_fail_to_close],
}


@pytest.mark.parametrize(
    "kind, bring_about",
    [
        pytest.param(kind, bring_about, id=f"{kind.name}{bring_about.__name__}")
        for kind in hosted_uploads._LoggedKind
        for bring_about in _LOGGED_KINDS[kind]
    ],
)
def test_each_logged_kind_is_logged_once_a_minute_whatever_others_were(
    hosted_app, volume, monkeypatch, caplog, kind, bring_about
):
    message, ended = bring_about(hosted_app, volume, monkeypatch)
    # Every other kind was logged just now, so this one is logged only under its own.
    now = time.monotonic()
    hosted_uploads._last_logged.update(
        {other: now for other in hosted_uploads._LoggedKind if other is not kind}
    )
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        responses = [_post(client, "profiler", body) for _ in range(3)]

    assert all(map(ended, responses)), [r.get_data(as_text=True) for r in responses]
    logged = [r for r in caplog.records if message in r.getMessage()]
    assert len(logged) == 1, caplog.text


def test_a_part_that_cannot_be_written_does_not_silence_one_that_cannot_be_read_back(
    hosted_app, volume, monkeypatch, caplog
):
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        _parts_that_cannot_spool(hosted_app, volume, monkeypatch)
        assert _refused(_post(client, "profiler", body))
        _parts_that_cannot_be_read_back(hosted_app, volume, monkeypatch)
        assert _refused(_post(client, "profiler", body))

    for message in ("a part can't be spooled", "a part can't be read back"):
        logged = [r for r in caplog.records if message in r.getMessage()]
        assert len(logged) == 1, (message, caplog.text)


def test_a_local_upload_reserves_nothing_and_spools_as_werkzeug_does(
    app, volume, monkeypatch
):
    app.config["SERVER_MODE"] = False
    volume(0, free_inodes=0)
    opened = _record_spools(monkeypatch)

    response = _post(app.test_client(), "profiler", _multipart(_UPLOADS["profiler"]))

    assert _ok(response), response.get_data(as_text=True)
    assert volume.measured == []
    assert opened == []
    assert not reservations_path(app.config).exists()
    assert not upload_spool_directory(app.config).exists()


_RECORDING_SCANNER = textwrap.dedent("""
    import sys
    from pathlib import Path

    with Path(sys.argv[1]).open("a") as record:
        record.write(sys.argv[2] + "\\n")
    """)


@pytest.mark.parametrize("server_mode", [True, False], ids=["hosted", "local"])
def test_a_part_waits_for_the_scanner_in_the_spool_only_when_hosted(
    hosted_app, volume, monkeypatch, tmp_path, server_mode
):
    script = tmp_path / "scanner.py"
    script.write_text(_RECORDING_SCANNER)
    record = tmp_path / "scanned.txt"
    system_temp = tmp_path / "system-temp"
    system_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_temp))
    hosted_app.config["SERVER_MODE"] = server_mode
    hosted_app.config["MALWARE_SCANNER"] = shlex.join(
        [sys.executable, str(script), str(record)]
    )

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)
    scanned = Path(record.read_text().strip())
    spool = upload_spool_directory(hosted_app.config)
    assert scanned.parent == (spool if server_mode else system_temp)
    # Named after the worker that made it, so a sweep spares a scan still running.
    assert scanned.name.startswith(f"scan-{os.getpid()}-") is server_mode
    assert not scanned.exists()
    if server_mode:
        assert list(spool.iterdir()) == []


_INODE_RECORDING_SCANNER = textwrap.dedent("""
    import os
    import sys
    from pathlib import Path

    with Path(sys.argv[1]).open("a") as record:
        record.write(f"{os.stat(sys.argv[2]).st_ino}\\n")
    """)


def test_a_scanned_part_is_saved_by_rename_so_it_adds_no_copy(
    hosted_app, volume, tmp_path
):
    # Why a scanned upload reserves two copies, not three: the scanner's is the one saved.
    script = tmp_path / "scanner.py"
    script.write_text(_INODE_RECORDING_SCANNER)
    record = tmp_path / "inodes.txt"
    hosted_app.config["MALWARE_SCANNER"] = shlex.join(
        [sys.executable, str(script), str(record)]
    )

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)
    (saved,) = _upload_directory(hosted_app, "profiler").glob("*/db.sqlite")
    assert int(record.read_text()) == saved.stat().st_ino


def test_a_scanned_upload_is_named_for_when_its_scan_finished(
    hosted_app, volume, monkeypatch
):
    # Retention reads an upload's age from its name: one named before a slow scan would
    # reach removal that much sooner.
    taken = []

    def prefix():
        taken.append(f"{1_900_000_000 + len(taken)}_{len(taken):08x}_")
        return taken[-1]

    def scan(files, scanner):
        scanned_after.append(len(taken))
        return real_scan(files, scanner)

    scanned_after: list[int] = []
    real_scan = file_uploads.scan_uploaded_files
    monkeypatch.setattr(file_uploads, "_upload_prefix", prefix)
    monkeypatch.setattr(file_uploads, "scan_uploaded_files", scan)
    hosted_app.config["MALWARE_SCANNER"] = "true"

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)
    (saved,) = _upload_directory(hosted_app, "profiler").glob("*/db.sqlite")
    assert saved.parent.name.startswith(taken[-1])
    assert len(taken) > scanned_after[0]


def test_only_the_scanner_copies_of_workers_that_have_gone_are_swept(
    hosted_app, volume, other_worker, caplog
):
    spool = upload_spool_directory(hosted_app.config)
    spool.mkdir(parents=True)
    abandoned = spool / f"scan-{_GONE_PID}-abandoned"
    running = spool / f"scan-{other_worker}-running"
    unknown = spool / "unknown"
    unnumbered = spool / "scan-x-unnumbered"
    # Neither names a pid, and reading either as one would end the sweep.
    superscript = spool / "scan-\u00b2-superscript"
    past_pid_t = spool / f"scan-{2**31}-past-pid-t"
    folder = spool / f"scan-{_GONE_PID}-folder"
    folder.mkdir()
    hours_ago = time.time() - 2 * 60 * 60
    kept = (running, unknown, unnumbered, superscript, past_pid_t)
    for path in (abandoned, *kept):
        path.write_bytes(b"x")
        os.utime(path, (hours_ago, hours_ago))

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        response = _post(
            hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
        )

    # The folder is passed over, not tried and failed on, which would end the sweep.
    assert "Could not sweep" not in caplog.text
    assert _ok(response), response.get_data(as_text=True)
    assert not abandoned.exists()
    assert all(path.exists() for path in kept)
    assert folder.is_dir()


def test_the_spool_is_swept_at_most_once_a_minute_in_each_worker(hosted_app, volume):
    spool = upload_spool_directory(hosted_app.config)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])
    assert _ok(_post(client, "profiler", body))
    abandoned = spool / f"scan-{_GONE_PID}-abandoned"
    abandoned.write_bytes(b"x")

    assert _ok(_post(client, "profiler", body))

    assert abandoned.exists()


def test_a_hosted_text_field_is_held_to_128_kib():
    # A literal: hosted routes read one short text field, and Werkzeug holds each in
    # memory. It also holds its 64 KiB reads to this, so it stays well above one.
    assert HOSTED_MAX_FORM_MEMORY_SIZE == 131_072


@pytest.mark.parametrize(
    "parts",
    [
        lambda: [("report/db.sqlite", os.urandom(5 << 20))],
        lambda: [("report/db.sqlite", b"sqlite")]
        + [(f"report/part-{index}.txt", b"x" * 100) for index in range(900)],
    ],
    ids=["one part of several reads", "many parts over several reads"],
)
def test_a_hosted_upload_over_several_of_werkzeugs_reads_is_saved(
    hosted_app, volume, parts
):
    # Built when the test runs, not when the module is collected.
    body = _multipart(parts())
    assert len(body) > 2 * 64 * 1024

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response), response.get_data(as_text=True)


@pytest.mark.parametrize(
    "server_mode, configured, field_bytes, status",
    [
        (True, None, HOSTED_MAX_FORM_MEMORY_SIZE, HTTPStatus.OK),
        (
            True,
            None,
            HOSTED_MAX_FORM_MEMORY_SIZE + 1,
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        ),
        (False, None, HOSTED_MAX_FORM_MEMORY_SIZE + 1, HTTPStatus.OK),
        # A smaller configured limit wins.
        (True, 1024, 1025, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
    ids=["hosted at the limit", "hosted over it", "local over it", "configured lower"],
)
def test_text_fields_are_limited_only_when_hosted(
    hosted_app, volume, server_mode, configured, field_bytes, status
):
    hosted_app.config["SERVER_MODE"] = server_mode
    if configured is not None:
        hosted_app.config["MAX_FORM_MEMORY_SIZE"] = configured
    body = _multipart(_UPLOADS["profiler"], fields={"note": b"x" * field_bytes})

    response = _post(hosted_app.test_client(), "profiler", body)

    assert response.status_code == status, response.get_data(as_text=True)
