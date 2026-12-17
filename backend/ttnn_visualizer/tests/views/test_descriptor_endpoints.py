# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import logging
import tempfile
from pathlib import Path

import pytest
from ttnn_visualizer import views
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable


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
    # bite when the suite runs as root, so the route's ``open`` is made to refuse.
    instance_id = "test-unreadable-cluster-descriptor"
    with tempfile.TemporaryDirectory() as tmp:
        report_dir = Path(tmp)
        descriptor = report_dir / "cluster_descriptor.yaml"
        descriptor.write_text("chips: {}\n", encoding="utf-8")
        _register_profiler_instance_with_dir(app, instance_id, report_dir)

        def _refuse(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(views, "open", _refuse, raising=False)
        with caplog.at_level(logging.ERROR, logger="ttnn_visualizer.views"):
            response = client.get(
                "/api/cluster-descriptor", query_string={"instanceId": instance_id}
            )

        assert response.status_code == 500
        assert response.get_json()["error"] == "Failed to read the cluster descriptor."
        assert tmp not in response.get_data(as_text=True)
        assert str(descriptor) in caplog.text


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
