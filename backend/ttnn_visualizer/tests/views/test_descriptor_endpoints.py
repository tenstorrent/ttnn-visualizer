# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import json
import logging
import tempfile
import time
import zipfile
from http import HTTPStatus
from pathlib import Path

import pytest
import yaml
from ttnn_visualizer import capped_read, descriptor_yaml, views
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.tests.test_demo_report_archives import DEMO_REPORT_ARCHIVES


def _create_instance_without_profiler(app, instance_id: str) -> None:
    with app.app_context():
        instance = InstanceTable(
            instance_id=instance_id,
            active_report={},
            profiler_path=None,
        )
        db.session.add(instance)
        db.session.commit()


def _register_profiler_instance_with_dir(
    app, instance_id: str, report_dir: Path
) -> None:
    # The mesh-descriptor endpoint resolves files relative to
    # `Path(instance.profiler_path).parent`, so we point profiler_path at any
    # file inside the report directory.
    sentinel = report_dir / "db.sqlite"
    sentinel.touch()
    with app.app_context():
        existing = InstanceTable.query.filter_by(instance_id=instance_id).first()
        if existing:
            db.session.delete(existing)
            db.session.commit()
        instance = InstanceTable(
            instance_id=instance_id,
            active_report={},
            profiler_path=str(sentinel),
        )
        db.session.add(instance)
        db.session.commit()


def test_cluster_descriptor_returns_404_when_no_profiler_path(app, client):
    instance_id = "test-no-profiler-cluster"
    _create_instance_without_profiler(app, instance_id)

    response = client.get(
        "/api/cluster-descriptor",
        query_string={"instanceId": instance_id},
    )

    assert response.status_code == 404
    data = response.get_json()
    assert data is not None
    assert "cluster_descriptor.yaml not found" in data["error"]


def test_mesh_descriptor_returns_404_when_no_profiler_path(app, client):
    instance_id = "test-no-profiler-mesh"
    _create_instance_without_profiler(app, instance_id)

    response = client.get(
        "/api/mesh-descriptor",
        query_string={"instanceId": instance_id},
    )

    assert response.status_code == 404
    data = response.get_json()
    assert data is not None
    assert "physical_chip_mesh_coordinate_mapping.yaml not found" in data["error"]


def test_mesh_descriptor_returns_single_doc_shape_when_file_has_one_doc(app, client):
    instance_id = "test-mesh-single-doc"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        (report_dir / "physical_chip_mesh_coordinate_mapping.yaml").write_text(
            "chips:\n  0: [0, 0]\n  1: [0, 1]\n",
            encoding="utf-8",
        )
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        response = client.get(
            "/api/mesh-descriptor",
            query_string={"instanceId": instance_id},
        )

        assert response.status_code == 200
        data = response.get_json()
        # Legacy single-doc shape: `chips` at top level, no `docs` envelope.
        assert "docs" not in data
        assert data["chips"] == {"0": [0, 0], "1": [0, 1]}


def test_mesh_descriptor_returns_docs_envelope_for_multi_doc_file(app, client):
    """
    Some multi-host reports emit `physical_chip_mesh_coordinate_mapping_*.yaml`
    as a multi-document YAML stream (one `chips:` block per rank). The endpoint
    should surface every doc so the FE can resolve the one that matches the
    requested rank.
    """
    instance_id = "test-mesh-multi-doc"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        (report_dir / "physical_chip_mesh_coordinate_mapping_1_of_2.yaml").write_text(
            "chips:\n  0: [0, 12]\n  5: [0, 8]\n---\nchips:\n  0: [0, 6]\n  5: [0, 2]\n",
            encoding="utf-8",
        )
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        response = client.get(
            "/api/mesh-descriptor",
            query_string={"instanceId": instance_id, "rank": "0"},
        )

        assert response.status_code == 200
        data = response.get_json()
        assert "docs" in data
        assert len(data["docs"]) == 2
        # Both docs surfaced verbatim — rank-doc selection happens in the FE.
        assert data["docs"][0]["chips"] == {"0": [0, 12], "5": [0, 8]}
        assert data["docs"][1]["chips"] == {"0": [0, 6], "5": [0, 2]}


def test_mesh_descriptor_returns_empty_chips_shape_when_yaml_has_no_dict_docs(
    app, client
):
    """An empty / scalar-only YAML file still returns the single-doc shape so
    the FE doesn't need a separate empty-payload branch."""
    instance_id = "test-mesh-empty-docs"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        (report_dir / "physical_chip_mesh_coordinate_mapping.yaml").write_text(
            "",
            encoding="utf-8",
        )
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        response = client.get(
            "/api/mesh-descriptor",
            query_string={"instanceId": instance_id},
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data == {"chips": {}}


def test_cluster_descriptor_rejects_a_rank_a_lone_descriptor_cannot_answer(app, client):
    """
    The fix for #1939 only reaches the frontend as an HTTP status: the probe loop
    stops when a rank 400s. Nothing asserted that mapping, so remapping
    ``rank_out_of_range`` to 200 or 500 would have passed the suite while
    restoring the 32-host clone.
    """
    instance_id = "test-cluster-lone-descriptor-rank"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        (report_dir / "cluster_descriptor.yaml").write_text(
            "chips: []\n", encoding="utf-8"
        )
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        # Rank 0 is the one host this report describes.
        rank_zero = client.get(
            "/api/cluster-descriptor",
            query_string={"instanceId": instance_id, "rank": 0},
        )
        assert rank_zero.status_code == 200

        # Every rank past it is out of range, not another copy of the same host.
        for rank in (1, 2, 31):
            response = client.get(
                "/api/cluster-descriptor",
                query_string={"instanceId": instance_id, "rank": rank},
            )
            assert response.status_code == 400, f"rank {rank}"


def test_cluster_descriptor_quotes_chip_unique_ids_on_the_wire(app, client):
    """
    The frontend types `chip_unique_ids` as `Record<ChipId, string>` and relies on
    the values arriving quoted: a 64-bit uid sent as a JSON number is rounded by
    `JSON.parse` before any frontend code runs (#1950).

    Asserted on the raw response bytes, not `get_json()` — Python's `json.loads`
    is lossless, so a decoded value proves nothing about what went over the wire.
    Without this, deleting `stringify_chip_unique_ids` from the view leaves the
    whole suite green.
    """
    instance_id = "test-cluster-uid-wire"
    exact = 5313998941933517939
    assert exact > 2**53
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        (report_dir / "cluster_descriptor.yaml").write_text(
            "chips:\n  9: [0, 0, 0, 0]\n"
            f"chip_unique_ids:\n  9: {exact}\n"
            "ethernet_connections_to_remote_devices:\n"
            f"  - - {{chip: 25, chan: 9}}\n    - {{remote_chip_id: {exact + 2}, chan: 9}}\n",
            encoding="utf-8",
        )
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        response = client.get(
            "/api/cluster-descriptor",
            query_string={"instanceId": instance_id},
        )

        assert response.status_code == 200
        body = response.data.decode("utf-8")
        assert f'"{exact}"' in body
        # The bare number would round in the browser, so it must not appear
        # unquoted anywhere in the payload.
        assert f"{exact}," not in body.replace(f'"{exact}"', "")
        assert f'"{exact + 2}"' in body


@pytest.mark.parametrize(
    ("endpoint", "file_name", "message"),
    [
        (
            "/api/cluster-descriptor",
            "cluster_descriptor.yaml",
            "Failed to parse the cluster descriptor.",
        ),
        (
            "/api/mesh-descriptor",
            "physical_chip_mesh_coordinate_mapping.yaml",
            "Failed to parse the mesh descriptor.",
        ),
    ],
)
def test_a_malformed_descriptor_does_not_quote_its_path(
    app, client, caplog, endpoint, file_name, message
):
    # PyYAML's error mark names the file it was reading, which is the server's
    # absolute report path, and hosted users can upload a malformed one (ITSEC-595).
    # The stem: hosted instance IDs are letters, digits, hyphens and underscores.
    instance_id = f"test-malformed-{Path(file_name).stem}"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        (report_dir / file_name).write_text("chips: [unclosed\n", encoding="utf-8")
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.views"):
            response = client.get(endpoint, query_string={"instanceId": instance_id})

        assert response.status_code == 400
        assert response.get_json()["error"] == message
        assert tmp not in response.get_data(as_text=True)
        # The server log keeps the file and PyYAML's line and column for its operator.
        assert str(report_dir / file_name) in caplog.text
        assert "line 1, column" in caplog.text


def test_an_unreadable_cluster_descriptor_does_not_quote_its_path(
    app, client, caplog, monkeypatch
):
    # A real OS error, which names the file it failed on. A permission bit would not
    # bite when the suite runs as root, so the read's ``open`` is made to refuse.
    instance_id = "test-unreadable-cluster-descriptor"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        descriptor = report_dir / "cluster_descriptor.yaml"
        descriptor.write_text("chips: {}\n", encoding="utf-8")
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        def _refuse(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(capped_read, "open", _refuse, raising=False)
        with caplog.at_level(logging.ERROR, logger="ttnn_visualizer.views"):
            response = client.get(
                "/api/cluster-descriptor", query_string={"instanceId": instance_id}
            )

        assert response.status_code == 500
        assert response.get_json()["error"] == "Failed to read the cluster descriptor."
        assert tmp not in response.get_data(as_text=True)
        assert str(descriptor) in caplog.text


# Seven lines of nested aliases: 340 bytes that parse at once into an object whose JSON
# is 39 MB, and nine times that with each line added.
_ALIAS_BOMB = (
    'a0: &a0 ["lol","lol","lol","lol","lol","lol","lol","lol","lol"]\n'
    + "".join(
        f"a{level}: &a{level} [{','.join([f'*a{level - 1}'] * 9)}]\n"
        for level in range(1, 7)
    )
)
# One number, written in base 60: PyYAML reads it in time that grows with the square of
# its length, about 17 s at 512 KiB.
_BASE_60_NUMBER = "a: " + "1:" * 100_000 + "1\n"
_REFUSED = {
    "alias-bomb": _ALIAS_BOMB,
    "one-alias": "a: &x 1\nb: *x\n",
    "merge-key": "base: &base {a: 1}\nchips:\n  <<: *base\n",
    "base-60-number": _BASE_60_NUMBER,
    "long-number": f"a: {'9' * 5000}\n",
    "number-one-past-the-limit": f"a: {'9' * 65}\n",
    "base-60-float": "a: " + "1:" * 100_000 + "1.5\n",
    # Past the interpreter's depth: a RecursionError, not a YAML one.
    "deep-nesting": "[" * 5000,
    # What JSON has no way to write.
    "binary": "a: !!binary aGVsbG8=\n",
    "set": "a: !!set {b, c}\n",
    # PyYAML refuses each from inside its composer, a frame for each level nested.
    "nested-alias": "a: &x 1\nb: " + "[" * 500 + "*x" + "]" * 500 + "\n",
    # Tagged as what they cannot be: PyYAML fails on each without a YAML error.
    "empty-int": 'a: !!int ""\n',
    "empty-float": 'a: !!float ""\n',
    "not-a-bool": 'a: !!bool "maybe"\n',
    "not-a-timestamp": 'a: !!timestamp "x"\n',
}
_DESCRIPTOR_ROUTES = {
    "cluster": ("/api/cluster-descriptor", "cluster_descriptor.yaml"),
    "mesh": ("/api/mesh-descriptor", "physical_chip_mesh_coordinate_mapping.yaml"),
}
_descriptor_routes = pytest.mark.parametrize(
    "route, filename", _DESCRIPTOR_ROUTES.values(), ids=_DESCRIPTOR_ROUTES.keys()
)
_SMALL_DESCRIPTOR = "chips:\n  0: [0, 0]\n"
# Far inside a worker's 60 s timeout, and far past what a refusal takes.
_PROMPT_SECONDS = 5.0


def _get_descriptor(app, client, tmp_path, route: str, filename: str, text):
    if isinstance(text, bytes):
        (tmp_path / filename).write_bytes(text)
    else:
        (tmp_path / filename).write_text(text, encoding="utf-8")
    instance_id = "test-descriptor-bounds"
    _register_profiler_instance_with_dir(app, instance_id, tmp_path)
    return client.get(route, query_string={"instanceId": instance_id})


def test_the_alias_bomb_fixture_expands_when_loaded_without_the_refusal():
    """Pins the fixture, and the figures the loader's docstring gives for it."""
    assert len(_ALIAS_BOMB) == 340
    assert len(json.dumps(yaml.safe_load(_ALIAS_BOMB))) > 39_000_000


def test_the_base_60_fixture_is_slow_when_loaded_without_the_refusal():
    """Pins the fixture on an eighth of it: the time grows with the square."""
    eighth = "a: " + "1:" * 12_500 + "1\n"
    started = time.monotonic()

    yaml.safe_load(eighth)

    # 64 times this for the whole fixture.
    assert time.monotonic() - started > 0.01


@_descriptor_routes
@pytest.mark.parametrize("text", _REFUSED.values(), ids=_REFUSED.keys())
@pytest.mark.parametrize("server_mode", [True, False], ids=["hosted", "local"])
def test_a_descriptor_that_would_cost_more_than_its_size_is_refused(
    app, client, tmp_path, caplog, route, filename, text, server_mode
):
    app.config["SERVER_MODE"] = server_mode
    started = time.monotonic()

    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.views"):
        response = _get_descriptor(app, client, tmp_path, route, filename, text)

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Failed to parse" in response.get_json()["error"]
    assert time.monotonic() - started < _PROMPT_SECONDS
    # A recursion's traceback is a thousand frames; the log keeps none of it.
    assert caplog.text.count("\n") < 100


@_descriptor_routes
def test_a_descriptor_that_is_not_utf_8_is_refused(
    app, client, tmp_path, route, filename
):
    response = _get_descriptor(
        app, client, tmp_path, route, filename, b"chips: \xff\xfe\n"
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_an_alias_in_a_later_document_of_a_mesh_descriptor_is_refused(
    app, client, tmp_path
):
    route, filename = _DESCRIPTOR_ROUTES["mesh"]
    text = "chips:\n  0: [0, 12]\n---\nchips: &c\n  0: [0, 6]\nagain: *c\n"

    response = _get_descriptor(app, client, tmp_path, route, filename, text)

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_the_numbers_a_descriptor_holds_are_read_as_before(tmp_path):
    path = tmp_path / "cluster_descriptor.yaml"
    path.write_text(
        # A chip's 64-bit id, a negative, a float, base 60 and hexadecimal.
        "ids: [18446744073709551615, -7, 2.5, 1:30, 0x1F]\n",
        encoding="utf-8",
    )

    assert descriptor_yaml.load_descriptor(path) == {
        "ids": [18446744073709551615, -7, 2.5, 90, 31]
    }


def test_a_number_as_long_as_a_descriptor_may_hold_is_read(tmp_path):
    path = tmp_path / "cluster_descriptor.yaml"
    path.write_text(f"a: {'9' * 64}\n", encoding="utf-8")

    assert descriptor_yaml.load_descriptor(path) == {"a": int("9" * 64)}


@_descriptor_routes
def test_a_hosted_descriptor_past_the_cap_is_refused_unparsed(
    app, client, tmp_path, monkeypatch, route, filename
):
    app.config["SERVER_MODE"] = True
    cap = len(_SMALL_DESCRIPTOR) - 1
    monkeypatch.setattr(descriptor_yaml, "MAX_HOSTED_DESCRIPTOR_BYTES", cap)
    parsed = []
    monkeypatch.setattr(descriptor_yaml.yaml, "load", parsed.append)
    monkeypatch.setattr(descriptor_yaml.yaml, "load_all", parsed.append)

    response = _get_descriptor(
        app, client, tmp_path, route, filename, _SMALL_DESCRIPTOR
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert f"larger than {cap:,} bytes" in response.get_json()["error"]
    assert not parsed


@_descriptor_routes
@pytest.mark.parametrize(
    "server_mode, over_by", [(True, 0), (False, 1)], ids=["hosted-at-cap", "local"]
)
def test_a_descriptor_the_cap_allows_is_read(
    app, client, tmp_path, monkeypatch, route, filename, server_mode, over_by
):
    app.config["SERVER_MODE"] = server_mode
    monkeypatch.setattr(
        descriptor_yaml,
        "MAX_HOSTED_DESCRIPTOR_BYTES",
        len(_SMALL_DESCRIPTOR) - over_by,
    )

    response = _get_descriptor(
        app, client, tmp_path, route, filename, _SMALL_DESCRIPTOR
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json()["chips"] == {"0": [0, 0]}


def _archives_with_descriptors() -> list:
    return [
        archive_path
        for archive_path in DEMO_REPORT_ARCHIVES
        if any(
            name.endswith(".yaml") for name in zipfile.ZipFile(archive_path).namelist()
        )
    ]


def test_some_demo_reports_come_with_descriptors():
    assert _archives_with_descriptors()


@pytest.mark.parametrize(
    "archive_path", _archives_with_descriptors(), ids=lambda path: path.name
)
def test_the_demo_reports_descriptors_are_read(archive_path, tmp_path):
    with zipfile.ZipFile(archive_path) as archive:
        descriptors = [name for name in archive.namelist() if name.endswith(".yaml")]
        for name in descriptors:
            path = Path(archive.extract(name, tmp_path))
            documents = descriptor_yaml.load_descriptor_documents(
                path, descriptor_yaml.MAX_HOSTED_DESCRIPTOR_BYTES
            )
            assert documents and all(isinstance(doc, dict) for doc in documents)
            assert descriptor_yaml.load_descriptor(path) == documents[0]
            assert documents == list(
                yaml.safe_load_all(path.read_text(encoding="utf-8"))
            )


@pytest.mark.parametrize(
    "endpoint, filename, empty",
    [
        ("/api/config", "config.json", {}),
        ("/api/operation-history", "operation_history.json", []),
    ],
)
def test_no_report_does_not_read_the_working_directory(
    app, client, tmp_path, monkeypatch, endpoint, filename, empty
):
    """Without a report the route once read `Path("None").parent`, the working directory."""
    (tmp_path / filename).write_text('{"planted": true}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    instance_id = f"test-no-profiler-{Path(filename).stem}"
    _create_instance_without_profiler(app, instance_id)

    response = client.get(endpoint, query_string={"instanceId": instance_id})

    assert response.status_code == 200
    assert response.get_json() == empty
