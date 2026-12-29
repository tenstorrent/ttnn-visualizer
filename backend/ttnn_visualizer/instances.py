# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import json
import os
import secrets
import string
from logging import getLogger
from pathlib import Path
from typing import Optional

from ttnn_visualizer.csv_queries import OpsPerformanceReportQueries
from ttnn_visualizer.exceptions import (
    InstanceUpdateFailed,
    InvalidProfilerPath,
    InvalidReportPath,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import (
    InstanceTable,
    RemoteConnection,
    ReportLocation,
    stored_remote_connection,
)
from ttnn_visualizer.perf_report_cache import (
    performance_report_cache_directory,
    performance_report_cache_max_bytes,
)
from ttnn_visualizer.utils import (
    get_mlir_path,
    get_npe_path,
    get_performance_path,
    get_profiler_path,
)

logger = getLogger(__name__)

from flask import current_app
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

# Active report dictionary keys
KEY_PROFILER_NAME = "profiler_name"
KEY_PROFILER_LOCATION = "profiler_location"
KEY_PERFORMANCE_NAME = "performance_name"
KEY_PERFORMANCE_LOCATION = "performance_location"
KEY_NPE_NAME = "npe_name"
KEY_NPE_LOCATION = "npe_location"
KEY_MLIR_NAME = "mlir_name"
KEY_MLIR_LOCATION = "mlir_location"

_sentinel = object()


def _get_remote_connection(
    active_report: dict,
    report_name_key: str,
    report_location_key: str,
    remote_connection: RemoteConnection | None,
) -> RemoteConnection | None:
    if not active_report.get(report_name_key):
        return None
    if active_report.get(report_location_key) == ReportLocation.REMOTE.value:
        return remote_connection
    return None


def _resolve_report_path(
    report_name: str | None,
    path_getter,
    report_name_key: str,
    report_location_key: str,
    active_report: dict,
    remote_connection: RemoteConnection | None,
) -> str | None:
    # If report_name is provided, use it; otherwise check if it's in active_report
    name_to_resolve = report_name or active_report.get(report_name_key)
    if not name_to_resolve:
        return None
    return path_getter(
        name_to_resolve,
        current_app,
        remote_connection=_get_remote_connection(
            active_report, report_name_key, report_location_key, remote_connection
        ),
    )


def _is_opened_by_path(active_report: dict, location_key: str) -> bool:
    """Stored with no location, as `create_instance_from_local_paths` leaves a report:
    nothing says where its name resolves, so its path stays as opened (#2119)."""
    return active_report.get(location_key) is None


def _update_active_report(
    active_report: dict,
    report_name: str | None,
    report_location,
    name_key: str,
    location_key: str,
) -> str | None:
    """Store a name only with its location: a name with none reads as opened by path.
    Returns the name stored, "" for one cleared, or None when nothing is stored."""
    if report_name == "":
        active_report.pop(name_key, None)
        active_report.pop(location_key, None)
    elif report_name is not None and report_location is not None:
        active_report[name_key] = report_name
        active_report[location_key] = report_location
    else:
        return None
    return report_name


def _gather_active_reports(
    profiler_name: str | None,
    profiler_location,
    performance_name: str | None,
    performance_location,
    npe_name: str | None,
    npe_location,
    mlir_name: str | None,
    mlir_location,
) -> dict:
    report = {}
    if profiler_name and profiler_location is not None:
        report[KEY_PROFILER_NAME] = profiler_name
        report[KEY_PROFILER_LOCATION] = profiler_location
    if performance_name and performance_location is not None:
        report[KEY_PERFORMANCE_NAME] = performance_name
        report[KEY_PERFORMANCE_LOCATION] = performance_location
    if npe_name and npe_location is not None:
        report[KEY_NPE_NAME] = npe_name
        report[KEY_NPE_LOCATION] = npe_location
    if mlir_name and mlir_location is not None:
        report[KEY_MLIR_NAME] = mlir_name
        report[KEY_MLIR_LOCATION] = mlir_location
    return report


def update_existing_instance(
    instance_data,
    profiler_name,
    profiler_location,
    performance_name,
    performance_location,
    npe_name,
    npe_location,
    mlir_name,
    mlir_location,
    remote_connection,
    remote_profiler_folder,
    remote_performance_folder,
    clear_remote,
    profiler_path=_sentinel,
    performance_path=_sentinel,
    npe_path=_sentinel,
    mlir_path=_sentinel,
):
    active_report = instance_data.active_report or {}

    # Each name narrows to what is stored, so no path follows a name that isn't.
    # Profiler
    profiler_name = _update_active_report(
        active_report,
        profiler_name,
        profiler_location,
        KEY_PROFILER_NAME,
        KEY_PROFILER_LOCATION,
    )
    # Performance
    performance_name = _update_active_report(
        active_report,
        performance_name,
        performance_location,
        KEY_PERFORMANCE_NAME,
        KEY_PERFORMANCE_LOCATION,
    )
    # NPE
    npe_name = _update_active_report(
        active_report, npe_name, npe_location, KEY_NPE_NAME, KEY_NPE_LOCATION
    )
    # MLIR
    mlir_name = _update_active_report(
        active_report, mlir_name, mlir_location, KEY_MLIR_NAME, KEY_MLIR_LOCATION
    )

    instance_data.active_report = active_report

    if remote_connection:
        instance_data.remote_connection = remote_connection.model_dump()
    if remote_profiler_folder:
        instance_data.remote_profiler_folder = remote_profiler_folder.model_dump()
    if remote_performance_folder:
        instance_data.remote_performance_folder = remote_performance_folder.model_dump()

    if clear_remote:
        clear_remote_data(instance_data)

    effective_remote_connection = remote_connection
    if (
        effective_remote_connection is None
        and instance_data.remote_connection is not None
    ):
        # Same failsafe as reading an instance: a row stored before the current validators
        # must not make every update against it a 500 the user can't clear from the UI.
        effective_remote_connection = stored_remote_connection(
            instance_data.remote_connection
        )

    def next_path(
        current,
        explicit,
        name,
        path_getter,
        name_key,
        location_key,
        keep_if_unnamed=False,
    ):
        if explicit is not _sentinel:
            return explicit
        if name is None and (
            keep_if_unnamed
            or current_app.config["SERVER_MODE"]
            or _is_opened_by_path(active_report, location_key)
        ):
            # A report the update leaves out keeps its path when the caller asks, when
            # hosted (its stored name may never have been checked against the session),
            # or when opened by path (no location says where its name resolves, #2119).
            return current
        return _resolve_report_path(
            name,
            path_getter,
            name_key,
            location_key,
            active_report,
            effective_remote_connection,
        )

    instance_data.profiler_path = next_path(
        instance_data.profiler_path,
        profiler_path,
        profiler_name,
        get_profiler_path,
        KEY_PROFILER_NAME,
        KEY_PROFILER_LOCATION,
    )
    instance_data.performance_path = next_path(
        instance_data.performance_path,
        performance_path,
        performance_name,
        get_performance_path,
        KEY_PERFORMANCE_NAME,
        KEY_PERFORMANCE_LOCATION,
    )
    # Locally too, an NPE report the update leaves out keeps its file: the name can't
    # tell apart uploads that share it (`trace.json`, `trace.npeviz.zst`).
    instance_data.npe_path = next_path(
        instance_data.npe_path,
        npe_path,
        npe_name,
        get_npe_path,
        KEY_NPE_NAME,
        KEY_NPE_LOCATION,
        keep_if_unnamed=True,
    )
    instance_data.mlir_path = next_path(
        instance_data.mlir_path,
        mlir_path,
        mlir_name,
        get_mlir_path,
        KEY_MLIR_NAME,
        KEY_MLIR_LOCATION,
    )


def clear_remote_data(instance_data):
    instance_data.remote_connection = None
    instance_data.remote_profiler_folder = None
    instance_data.remote_performance_folder = None


def handle_sqlalchemy_error(error):
    current_app.logger.error(f"Failed to update tab instance: {str(error)}")
    db.session.rollback()


def commit_and_log_session(instance_data, instance_id):
    db.session.commit()

    instance_data = InstanceTable.query.filter_by(instance_id=instance_id).first()
    current_app.logger.info(
        f"Data for instance {instance_id}: {json.dumps(instance_data.to_dict(), indent=4)}"
    )


def create_new_instance(
    instance_id,
    profiler_name,
    profiler_location,
    performance_name,
    performance_location,
    npe_name,
    npe_location,
    mlir_name,
    mlir_location,
    remote_connection,
    remote_profiler_folder,
    remote_performance_folder,
    clear_remote,
    profiler_path=_sentinel,
    performance_path=_sentinel,
    npe_path=_sentinel,
    mlir_path=_sentinel,
):
    active_report = _gather_active_reports(
        profiler_name,
        profiler_location,
        performance_name,
        performance_location,
        npe_name,
        npe_location,
        mlir_name,
        mlir_location,
    )

    if clear_remote:
        remote_connection = None
        remote_profiler_folder = None
        remote_performance_folder = None

    resolved_profiler_path = (
        profiler_path
        if profiler_path is not _sentinel
        else _resolve_report_path(
            profiler_name,
            get_profiler_path,
            KEY_PROFILER_NAME,
            KEY_PROFILER_LOCATION,
            active_report,
            remote_connection,
        )
    )

    instance_data = InstanceTable(
        instance_id=instance_id,
        active_report=active_report,
        profiler_path=resolved_profiler_path,
        remote_connection=(
            remote_connection.model_dump() if remote_connection else None
        ),
        remote_profiler_folder=(
            remote_profiler_folder.model_dump() if remote_profiler_folder else None
        ),
        remote_performance_folder=(
            remote_performance_folder.model_dump()
            if remote_performance_folder
            else None
        ),
    )

    if performance_path is not _sentinel:
        instance_data.performance_path = performance_path
    else:
        instance_data.performance_path = _resolve_report_path(
            performance_name,
            get_performance_path,
            KEY_PERFORMANCE_NAME,
            KEY_PERFORMANCE_LOCATION,
            active_report,
            remote_connection,
        )

    if npe_path is not _sentinel:
        instance_data.npe_path = npe_path
    else:
        instance_data.npe_path = _resolve_report_path(
            npe_name,
            get_npe_path,
            KEY_NPE_NAME,
            KEY_NPE_LOCATION,
            active_report,
            remote_connection,
        )

    if mlir_path is not _sentinel:
        instance_data.mlir_path = mlir_path
    else:
        instance_data.mlir_path = _resolve_report_path(
            mlir_name,
            get_mlir_path,
            KEY_MLIR_NAME,
            KEY_MLIR_LOCATION,
            active_report,
            remote_connection,
        )

    db.session.add(instance_data)
    return instance_data


def update_instance(
    instance_id,
    profiler_name=None,
    profiler_location=None,
    performance_name=None,
    performance_location=None,
    npe_name=None,
    npe_location=None,
    mlir_name=None,
    mlir_location=None,
    remote_connection=None,
    remote_profiler_folder=None,
    remote_performance_folder=None,
    clear_remote=False,
    profiler_path=_sentinel,
    performance_path=_sentinel,
    npe_path=_sentinel,
    mlir_path=_sentinel,
) -> None:
    """Store a new report selection for *instance_id*, creating the instance if new.

    Raises `InstanceUpdateFailed` when the database refuses the change, after rolling
    the session back, so a caller can't answer as if the report were attached.
    """
    try:
        instance_data = get_or_create_instance(instance_id)
        previous_performance_path = (
            instance_data.performance_path if instance_data else None
        )

        if instance_data:
            update_existing_instance(
                instance_data,
                profiler_name,
                profiler_location,
                performance_name,
                performance_location,
                npe_name,
                npe_location,
                mlir_name,
                mlir_location,
                remote_connection,
                remote_profiler_folder,
                remote_performance_folder,
                clear_remote,
                profiler_path,
                performance_path,
                npe_path,
                mlir_path,
            )
        else:
            instance_data = create_new_instance(
                instance_id,
                profiler_name,
                profiler_location,
                performance_name,
                performance_location,
                npe_name,
                npe_location,
                mlir_name,
                mlir_location,
                remote_connection,
                remote_profiler_folder,
                remote_performance_folder,
                clear_remote,
                profiler_path,
                performance_path,
                npe_path,
                mlir_path,
            )

        commit_and_log_session(instance_data, instance_id)
        if (
            instance_data.performance_path
            and instance_data.performance_path != previous_performance_path
        ):
            _prebuild_performance_report(instance_data.performance_path)

    except SQLAlchemyError as e:
        handle_sqlalchemy_error(e)
        raise InstanceUpdateFailed() from e


def _prebuild_performance_report(performance_path: str) -> None:
    prebuild_performance_report(
        performance_path,
        performance_report_cache_directory(current_app.config),
        performance_report_cache_max_bytes(current_app.config),
    )


def prebuild_performance_report(
    performance_path: str, cache_directory: Path, max_bytes: int
) -> None:
    """Start building the newly opened report's first view, so it is ready sooner.

    Never fails opening the report: a report that can't be built fails its own
    request.
    """
    try:
        OpsPerformanceReportQueries.prebuild_linked_view(
            performance_path, cache_directory, max_bytes
        )
    except Exception:
        logger.exception("Could not start prebuilding %s", performance_path)


def get_or_create_instance(
    instance_id,
    profiler_name=None,
    profiler_location=None,
    performance_name=None,
    performance_location=None,
    npe_name=None,
    npe_location=None,
    mlir_name=None,
    mlir_location=None,
    remote_connection=None,
    remote_profiler_folder=None,
    owner=None,
):
    """
    Retrieve an existing tab instance or create a new one if it doesn't exist.
    Uses the Instance model to manage instance data and supports conditional updates.
    *owner* is recorded only on a new instance, never on an existing one.
    """
    try:
        # Query the database for the tab instance
        instance_data = InstanceTable.query.filter_by(instance_id=instance_id).first()

        # If instance doesn't exist, initialize it
        if not instance_data:
            instance_data = InstanceTable(
                instance_id=instance_id,
                active_report={},
                remote_connection=None,
                remote_profiler_folder=None,
                owner=owner,
            )
            db.session.add(instance_data)

            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                instance_data = InstanceTable.query.filter_by(
                    instance_id=instance_id
                ).first()

        # Update the instance if any new data is provided
        if (
            profiler_name
            or profiler_location is not None
            or performance_name
            or performance_location is not None
            or npe_name
            or npe_location is not None
            or mlir_name
            or mlir_location is not None
            or remote_connection
            or remote_profiler_folder
        ):
            update_instance(
                instance_id=instance_id,
                profiler_name=profiler_name,
                profiler_location=profiler_location,
                performance_name=performance_name,
                performance_location=performance_location,
                npe_name=npe_name,
                npe_location=npe_location,
                mlir_name=mlir_name,
                mlir_location=mlir_location,
                remote_connection=remote_connection,
                remote_profiler_folder=remote_profiler_folder,
            )

            # Query again to get the updated instance data
            instance_data = InstanceTable.query.filter_by(
                instance_id=instance_id
            ).first()

        return instance_data

    except SQLAlchemyError as e:
        current_app.logger.error(f"Failed to get or create tab instance: {str(e)}")
        db.session.rollback()
        return None


def get_instances(instance_ids):
    instances = []

    for instance_id in instance_ids:
        instance = InstanceTable.query.filter_by(instance_id=instance_id).first()
        if instance:
            instances.append(instance)

    return instances


def any_instance_reads(path_column: str, upload: Path) -> bool:
    """Whether any instance's `path_column` names `upload` or a path inside it.

    For deciding that nothing reads an upload any more, so it errs towards True: also
    the answer when the instances can't be read.
    """
    column = getattr(InstanceTable, path_column)
    try:
        stored_as = {str(upload), str(upload.resolve())}
        reads = [
            condition
            for path in stored_as
            for condition in (
                column == path,
                column.startswith(f"{path}{os.sep}", autoescape=True),
            )
        ]
        return (
            db.session.query(InstanceTable.id).filter(or_(*reads)).first() is not None
        )
    except (SQLAlchemyError, OSError, ValueError):
        # ValueError: a path no filesystem could hold, such as one with a NUL in it.
        logger.warning(
            "Could not tell whether an instance reads an upload", exc_info=True
        )
        db.session.rollback()
        return True


def create_random_instance_id():
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(45))


def _report_name(path: Optional[Path]) -> str:
    """The folder's own name, which the app treats as the report being active.

    Empty only for no path: a report directly under `/` is still named, or the app
    would take it for no report at all.
    """
    return path.name if path else ""


def create_instance_from_local_paths(profiler_path, performance_path, prebuild=True):
    """A new instance on report directories; with `prebuild`, starts building a large
    performance report's first view.

    The launcher passes `prebuild=False` and starts it itself once past its port
    check: a build started here would outlive a launch refused there (#2649).
    """
    _profiler_path = Path(profiler_path) if profiler_path else None
    _performance_path = Path(performance_path) if performance_path else None

    # os.path.isdir is False for a path it can't stat; Path.is_dir() raises before 3.14.
    if _profiler_path and not os.path.isdir(_profiler_path):
        raise InvalidReportPath()

    if _performance_path and not os.path.isdir(_performance_path):
        raise InvalidProfilerPath()

    profiler_name = _report_name(_profiler_path)
    performance_name = _report_name(_performance_path)
    instance_data = InstanceTable(
        instance_id=create_random_instance_id(),
        # No locations, so these paths stay when another report is picked or uploaded.
        active_report={
            KEY_PROFILER_NAME: profiler_name,
            KEY_PERFORMANCE_NAME: performance_name,
            KEY_NPE_NAME: None,
            KEY_MLIR_NAME: None,
        },
        profiler_path=f"{_profiler_path}/db.sqlite" if profiler_path else None,
        performance_path=performance_path if performance_path else None,
        remote_connection=None,
        remote_profiler_folder=None,
        remote_performance_folder=None,
    )
    db.session.add(instance_data)
    db.session.commit()
    if prebuild and instance_data.performance_path:
        _prebuild_performance_report(instance_data.performance_path)
    return instance_data
