# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Hosted uploads leave their volume its free-space floor, and spool only onto it.

The volume is faked through `hosted_uploads.measure_volume`, so each test decides how
much room there is. Bodies are built by hand to know their `Content-Length`, which is
what an upload reserves before anything reads it.
"""

import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
from http import HTTPStatus
from pathlib import Path

import orjson
import pytest
from ttnn_visualizer import hosted_uploads, views
from ttnn_visualizer.enums import ConnectionTestStates
from ttnn_visualizer.exceptions import DataFormatError
from ttnn_visualizer.hosted_uploads import (
    HOSTED_MAX_FORM_MEMORY_SIZE,
    MAX_RESERVATION_SECONDS,
    UNBOUNDED_UPLOAD_RESERVATION_BYTES,
    UPLOAD_STORAGE_FULL,
    UPLOAD_STORAGE_FULL_MESSAGE,
    Volume,
    expected_upload_bytes,
    reservations_path,
    upload_spool_directory,
)

_FLOOR = 1 << 30
_VOLUME_BYTES = 1 << 40
_PLENTY = 1 << 39
# Inodes enough that only a test about inodes ever runs short of them.
_INODES = 10**9

_BOUNDARY = "hosted-upload-space-test"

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


class _FakeVolume:
    """The upload volume as `hosted_uploads.measure_volume` reports it, and every
    folder it was measured at."""

    def __init__(self, monkeypatch):
        self.measured: list = []
        self._volume = Volume(_VOLUME_BYTES, _PLENTY, _INODES, _INODES)
        monkeypatch.setattr(hosted_uploads, "measure_volume", self._measure)

    def __call__(self, free_bytes, free_inodes=_INODES, total_inodes=_INODES):
        self._volume = Volume(_VOLUME_BYTES, free_bytes, total_inodes, free_inodes)

    def _measure(self, path):
        self.measured.append(Path(path))
        return self._volume


@pytest.fixture
def volume(monkeypatch):
    """A volume with plenty of room until a test calls `volume(free_bytes, ...)`."""
    return _FakeVolume(monkeypatch)


def _multipart(parts, fields=None):
    chunks = []
    for name, value in (fields or {}).items():
        chunks.append(
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value
            + b"\r\n"
        )
    for filename, body in parts:
        chunks.append(
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode() + body + b"\r\n"
        )
    chunks.append(f"--{_BOUNDARY}--\r\n".encode())
    return b"".join(chunks)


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
    if not path.exists():
        return {}
    contents = path.read_bytes()
    return orjson.loads(contents) if contents else {}


def _hold(app, *reservations) -> None:
    """Write reservations as if other workers' uploads were in flight."""
    path = reservations_path(app.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        orjson.dumps(
            {f"held-{index}": list(held) for index, held in enumerate(reservations)}
        )
    )


def _ok(response) -> bool:
    if response.status_code != HTTPStatus.OK:
        return False
    body = response.get_json()
    return "status" not in body or body["status"] == ConnectionTestStates.OK.value


def _record_tokens(monkeypatch) -> list:
    granted = []
    real_reserve = hosted_uploads.reserve

    def _recording_reserve(*args, **kwargs):
        token = real_reserve(*args, **kwargs)
        granted.append(token)
        return token

    monkeypatch.setattr(hosted_uploads, "reserve", _recording_reserve)
    return granted


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_with_room_for_two_copies_is_saved(hosted_app, volume, kind):
    body = _multipart(_UPLOADS[kind])
    volume(_FLOOR + 2 * len(body))

    response = _post(hosted_app.test_client(), kind, body)

    assert _ok(response), response.get_data(as_text=True)
    assert _saved(hosted_app, kind)
    assert _reservations(hosted_app) == {}


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_that_would_cross_the_floor_is_refused_unread(
    hosted_app, volume, monkeypatch, kind
):
    body = _multipart(_UPLOADS[kind])
    volume(_FLOOR + 2 * len(body) - 1)

    def _never(*args, **kwargs):
        raise AssertionError("the refused upload's body was read")

    monkeypatch.setattr(hosted_uploads, "_spool_file", _never)
    monkeypatch.setattr(views, "save_uploaded_files", _never)

    response = _post(hosted_app.test_client(), kind, body)

    assert response.status_code == HTTPStatus.INSUFFICIENT_STORAGE
    assert response.get_json() == {
        "error": UPLOAD_STORAGE_FULL_MESSAGE,
        "reason": UPLOAD_STORAGE_FULL,
    }
    assert _saved(hosted_app, kind) == []
    assert _reservations(hosted_app) == {}


def test_the_refusal_names_no_sizes_or_paths():
    # A literal: the message is what every hosted visitor sees at the floor.
    assert UPLOAD_STORAGE_FULL_MESSAGE == (
        "The hosted visualizer has no room for new uploads right now. Try again "
        "later, or open the report in a local install of TT-NN Visualizer."
    )
    assert UPLOAD_STORAGE_FULL == "upload_storage_full"
    assert not any(character.isdigit() for character in UPLOAD_STORAGE_FULL_MESSAGE)
    assert "/" not in UPLOAD_STORAGE_FULL_MESSAGE


def test_the_floor_is_measured_on_the_upload_volume(hosted_app, volume):
    _post(hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"]))

    assert volume.measured == [upload_spool_directory(hosted_app.config)]
    assert upload_spool_directory(hosted_app.config).parent == Path(
        hosted_app.config["LOCAL_DATA_DIRECTORY"]
    )


@pytest.mark.parametrize(
    "room, accepted", [(0, True), (-1, False)], ids=["two copies", "a byte short"]
)
def test_a_scanned_upload_needs_room_for_two_copies_too(
    hosted_app, volume, room, accepted
):
    hosted_app.config["MALWARE_SCANNER"] = "true"
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + 2 * len(body) + room)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response) is accepted, response.get_data(as_text=True)
    if not accepted:
        assert response.status_code == HTTPStatus.INSUFFICIENT_STORAGE


@pytest.mark.parametrize(
    "free_inodes, accepted",
    [(52_000, True), (51_999, False)],
    ids=["floor left", "below the floor"],
)
def test_an_upload_leaves_a_twentieth_of_the_inodes_free(
    hosted_app, volume, free_inodes, accepted
):
    # A twentieth of a million is 50,000, and an upload takes an inode per part for
    # each of its two copies: 2,000 at the default 1,000 parts.
    assert hosted_app.config["MAX_FORM_PARTS"] == 1000
    volume(_PLENTY, free_inodes=free_inodes, total_inodes=1_000_000)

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
    hosted_app, volume, room, accepted
):
    held = hosted_uploads.Reservation(
        bytes=12_345, inodes=0, pid=hosted_uploads.os.getpid(), created=time.time()
    )
    _hold(hosted_app, held)
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + 2 * len(body) + held.bytes + room)

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response) is accepted, response.get_data(as_text=True)
    # Only this request's own reservation went back.
    assert _reservations(hosted_app) == {"held-0": list(held)}


def _ended_process_id() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


@pytest.mark.parametrize(
    "pid, age",
    [
        (_ended_process_id, 0),
        # Signalling pid 0 would reach this whole process group and find it running.
        (lambda: 0, 0),
        (hosted_uploads.os.getpid, MAX_RESERVATION_SECONDS + 5),
        (hosted_uploads.os.getpid, -(MAX_RESERVATION_SECONDS + 5)),
    ],
    ids=[
        "its worker has gone",
        "it names no worker",
        "over an hour old",
        "an hour in the future",
    ],
)
def test_a_stale_reservation_stops_counting(hosted_app, volume, pid, age):
    _hold(
        hosted_app,
        hosted_uploads.Reservation(
            bytes=_PLENTY, inodes=0, pid=pid(), created=time.time() - age
        ),
    )
    body = _multipart(_UPLOADS["profiler"])
    volume(_FLOOR + 2 * len(body))

    response = _post(hosted_app.test_client(), "profiler", body)

    assert _ok(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {}


def test_a_reservation_under_an_hour_old_still_counts(hosted_app, volume):
    held = hosted_uploads.Reservation(
        bytes=_PLENTY,
        inodes=0,
        pid=hosted_uploads.os.getpid(),
        created=time.time() - MAX_RESERVATION_SECONDS + 60,
    )
    _hold(hosted_app, held)
    volume(_PLENTY)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert response.status_code == HTTPStatus.INSUFFICIENT_STORAGE
    assert _reservations(hosted_app) == {"held-0": list(held)}


def test_an_unreadable_reservations_file_is_started_afresh(hosted_app, volume):
    path = reservations_path(hosted_app.config)
    path.write_bytes(b'{"cut short')

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)
    assert _reservations(hosted_app) == {}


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
        volume = Volume(10**12, 1 + int(room) * 1000, 0, 0)
        if reserve(Path(path), need, lambda: volume, 1) is not None:
            granted += 1
    print(granted)
    """)


@pytest.mark.skipif(hosted_uploads.fcntl is None, reason="needs POSIX file locks")
def test_workers_reserving_at_once_never_take_more_room_than_there_is(tmp_path):
    """Four processes race for room for exactly 100 reservations."""
    path = tmp_path / "upload-reservations.lock"
    start = tmp_path / "start"
    workers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _RESERVING_WORKER,
                str(path),
                str(hosted_uploads.os.getpid()),
                "60",
                str(start),
                "100",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    start.touch()
    granted = []
    for worker in workers:
        output, _ = worker.communicate(timeout=120)
        assert worker.returncode == 0
        granted.append(int(output))

    assert sum(granted) == 100
    assert len(orjson.loads(path.read_bytes())) == 100


def test_an_undeclared_size_reserves_the_request_cap():
    assert expected_upload_bytes(None, 4096) == 4096
    assert expected_upload_bytes(None, None) == UNBOUNDED_UPLOAD_RESERVATION_BYTES
    assert UNBOUNDED_UPLOAD_RESERVATION_BYTES == 1 << 30
    assert expected_upload_bytes(100, 4096) == 100
    assert expected_upload_bytes(5 << 30, None) == 5 << 30
    # Werkzeug refuses a declared size over the cap before reading any of it.
    assert expected_upload_bytes(4097, 4096) is None


@pytest.mark.parametrize("room, accepted", [(0, True), (-1, False)])
def test_a_chunked_upload_reserves_the_request_cap(hosted_app, volume, room, accepted):
    hosted_app.config["MAX_CONTENT_LENGTH"] = 1 << 20
    volume(_FLOOR + 2 * (1 << 20) + room)

    response = _post(
        hosted_app.test_client(),
        "profiler",
        _multipart(_UPLOADS["profiler"]),
        environ_overrides={
            "CONTENT_LENGTH": "",
            "HTTP_TRANSFER_ENCODING": "chunked",
            "wsgi.input_terminated": True,
        },
    )

    assert _ok(response) is accepted, response.get_data(as_text=True)


def test_an_upload_over_the_request_cap_still_gets_werkzeugs_413(hosted_app, volume):
    hosted_app.config["MAX_CONTENT_LENGTH"] = 64
    volume(0)

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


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
    granted = _record_tokens(monkeypatch)

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    assert response.status_code == status, response.get_data(as_text=True)
    assert len(granted) == 1 and granted[0] is not None
    assert _reservations(hosted_app) == {}


def test_an_upload_refused_for_its_instance_reserves_nothing(
    hosted_app, volume, monkeypatch
):
    owner = hosted_app.test_client()
    assert _ok(_post(owner, "npe", _multipart(_UPLOADS["npe"]), instance_id="taken"))
    granted = _record_tokens(monkeypatch)

    response = _post(
        hosted_app.test_client(),
        "npe",
        _multipart(_UPLOADS["npe"]),
        instance_id="taken",
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert granted == []


def _record_spool_files(monkeypatch) -> list:
    opened = []
    real_spool_file = hosted_uploads._spool_file

    def _recording_spool_file(directory):
        spooled = real_spool_file(directory)
        opened.append((directory, spooled))
        return spooled

    monkeypatch.setattr(hosted_uploads, "_spool_file", _recording_spool_file)
    return opened


def test_every_hosted_upload_part_spools_to_the_upload_volume(
    hosted_app, volume, monkeypatch, tmp_path
):
    # Anything spooled to the system's temporary directory now fails the upload.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "no-system-temp"))
    opened = _record_spool_files(monkeypatch)
    parts = [
        ("report/db.sqlite", b"sqlite"),
        ("report/config.json", b"{}"),
        ("report/notes.txt", b"small"),
    ]

    response = _post(hosted_app.test_client(), "profiler", _multipart(parts))

    assert _ok(response), response.get_data(as_text=True)
    spool = upload_spool_directory(hosted_app.config)
    assert [directory for directory, _ in opened] == [spool] * len(parts)
    assert all(spooled.closed for _, spooled in opened)
    assert list(spool.iterdir()) == []


def test_a_spooled_part_remakes_a_spool_folder_removed_meanwhile(tmp_path):
    spool = tmp_path / "removed" / ".upload-spool"

    with hosted_uploads._spool_file(spool) as spooled:
        spooled.write(b"part")

    assert spool.is_dir()
    assert list(spool.iterdir()) == []


def test_the_volume_is_measured_as_an_unprivileged_writer_sees_it(tmp_path):
    stat = hosted_uploads.os.statvfs(tmp_path)

    measured = hosted_uploads.measure_volume(tmp_path)

    # Free space and inodes move between the two reads, so only by a little.
    assert measured.total_bytes == stat.f_blocks * stat.f_frsize
    assert measured.total_inodes == stat.f_files
    assert abs(measured.free_bytes - stat.f_bavail * stat.f_frsize) < 64 << 20
    assert abs(measured.free_inodes - stat.f_favail) < 10_000


def test_refusals_are_logged_at_most_once_a_minute(
    hosted_app, volume, monkeypatch, caplog
):
    monkeypatch.setattr(hosted_uploads, "_last_refusal_warning", -float("inf"))
    volume(0)
    client = hosted_app.test_client()
    body = _multipart(_UPLOADS["profiler"])

    with caplog.at_level("WARNING", logger=hosted_uploads.__name__):
        statuses = [_post(client, "profiler", body).status_code for _ in range(3)]

    assert statuses == [HTTPStatus.INSUFFICIENT_STORAGE] * 3
    refusals = [r for r in caplog.records if "Refusing hosted uploads" in r.message]
    assert len(refusals) == 1


def test_a_local_upload_reserves_nothing_and_spools_as_werkzeug_does(
    app, volume, monkeypatch
):
    app.config["SERVER_MODE"] = False
    volume(0, free_inodes=0)
    opened = _record_spool_files(monkeypatch)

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


def test_a_scanner_copy_left_by_a_dead_worker_is_swept(hosted_app, volume):
    spool = upload_spool_directory(hosted_app.config)
    spool.mkdir(parents=True)
    stale = spool / "tmp-stale"
    fresh = spool / "tmp-fresh"
    stale.write_bytes(b"x")
    fresh.write_bytes(b"x")
    long_ago = time.time() - MAX_RESERVATION_SECONDS - 60
    hosted_uploads.os.utime(stale, (long_ago, long_ago))

    response = _post(
        hosted_app.test_client(), "profiler", _multipart(_UPLOADS["profiler"])
    )

    assert _ok(response), response.get_data(as_text=True)
    assert not stale.exists()
    assert fresh.exists()


def test_a_hosted_text_field_is_held_to_64_kib():
    # A literal: hosted routes read one short text field, and Werkzeug holds each in memory.
    assert HOSTED_MAX_FORM_MEMORY_SIZE == 65_536


@pytest.mark.parametrize(
    "server_mode, field_bytes, status",
    [
        (True, HOSTED_MAX_FORM_MEMORY_SIZE, HTTPStatus.OK),
        (True, HOSTED_MAX_FORM_MEMORY_SIZE + 1, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
        (False, HOSTED_MAX_FORM_MEMORY_SIZE + 1, HTTPStatus.OK),
    ],
    ids=["hosted at the limit", "hosted over it", "local over it"],
)
def test_text_fields_are_limited_only_when_hosted(
    hosted_app, volume, server_mode, field_bytes, status
):
    hosted_app.config["SERVER_MODE"] = server_mode
    body = _multipart(_UPLOADS["profiler"], fields={"note": b"x" * field_bytes})

    response = _post(hosted_app.test_client(), "profiler", body)

    assert response.status_code == status, response.get_data(as_text=True)
