# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from flask import current_app
from flask_socketio import join_room, leave_room
from ttnn_visualizer.decorators import session_owns_hosted_instance
from ttnn_visualizer.utils import SerializeableDataclass, is_valid_hosted_instance_id

logger = logging.getLogger(__name__)

# Set in register_handlers; may be None when websockets are disabled
socketio: Any | None = None


def _utc_timestamp() -> str:
    """Now in UTC as a naive ISO 8601 string, the format clients already parse."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


class Messages(object):
    FILE_TRANSFER_PROGRESS = "fileTransferProgress"
    REPORT_GENERATED = "reportGenerated"


class FileStatus(Enum):
    DOWNLOADING = "DOWNLOADING"
    FAILED = "FAILED"
    FINISHED = "FINISHED"
    STARTED = "STARTED"


class ExitStatus(Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"


@dataclass
class FileProgress(SerializeableDataclass):
    current_file_name: str
    number_of_files: int
    percent_of_current: float
    finished_files: int
    status: FileStatus
    # Bytes-level progress is optional so upload paths that have no size info
    # (and any future transport) can omit it without breaking the wire format.
    bytes_transferred: int = 0
    bytes_total: int = 0
    current_file_size: int = 0
    timestamp: str = field(default_factory=_utc_timestamp)

    def __post_init__(self):
        self.percent_of_current = round(self.percent_of_current, 2)


@dataclass
class ReportGenerated(SerializeableDataclass):
    report_name: str
    profiler_path: str | None = None
    performance_path: str | None = None
    exit_status: ExitStatus | None = None
    message_type: str = "report_generated"
    timestamp: str = field(default_factory=_utc_timestamp)


# Every socket joined to each instance's room (instance_id -> socket sids). A
# user may open the same instance in several tabs, so one sid per instance
# would forget all but the latest and mis-track the room on disconnect.
tab_clients: dict[str, set[str]] = {}
_tab_clients_lock = threading.Lock()

debounce_delay = 0.5  # Delay in seconds (adjust as needed)


@dataclass
class _DebounceState:
    """One instance's pending intermediate emit and when it last emitted."""

    timer: threading.Timer | None = None
    last_emit_time: float = 0.0


# Debounce state is per instance: hosted, several users' instances sync at
# once in one process, and a shared timer would let one instance's progress
# cancel or delay another's. An instance's entry is dropped when it emits a
# terminal status, so only a transfer that never reported one leaves an entry.
_debounce_states: dict[str | None, _DebounceState] = {}

# Single lock guards every read/write of `_debounce_states`, plus the body of
# the deferred `emit_now`. Without it, a worker calling
# `emit_file_status(FINISHED, ...)` can cancel the timer *after*
# `Timer.run()` has already begun executing the queued callback, so the
# client would see FINISHED followed by a stale DOWNLOADING. Holding the lock
# in both the cancel/flush path and inside the timer callback collapses that
# window: the timer callback either runs to completion before the terminal
# flush, or sees that its instance's timer has been replaced/cleared and
# bails out.
_emit_lock = threading.Lock()

# Terminal statuses bypass debouncing: a delayed FINISHED/FAILED can land
# *after* the HTTP response and the client-side reset, briefly reopening the
# overlay or leaving the atom non-inactive until the next user action.
_TERMINAL_STATUSES = frozenset({FileStatus.FINISHED, FileStatus.FAILED})


def emit_file_status(progress: FileProgress, instance_id=None):
    """Debounced emit for file status updates, debounced per instance.

    Intermediate progress (STARTED/DOWNLOADING) is debounced to avoid
    flooding the socket on fast multi-file syncs. Terminal updates
    (FINISHED/FAILED) flush immediately and cancel any pending debounce so
    the client sees the final state before its own post-request reset.
    """

    def emit_now():
        data = progress.to_dict()
        data.update({"instance_id": instance_id})
        if socketio is not None and hasattr(socketio, "emit"):
            socketio.emit(Messages.FILE_TRANSFER_PROGRESS, data, to=instance_id)

    # Holder lets the deferred callback identify *its own* timer instance
    # without a forward reference. If the callback enters the lock and
    # finds its instance's timer no longer matches, a newer caller has
    # already superseded it and the queued payload is stale.
    scheduled: list[threading.Timer | None] = [None]

    def deferred_emit():
        with _emit_lock:
            state = _debounce_states.get(instance_id)
            if state is None or state.timer is not scheduled[0]:
                return
            state.timer = None
            state.last_emit_time = time.time()
            emit_now()

    with _emit_lock:
        # Cancel this instance's pending debounce timer, if any. We do this
        # for *all* emits — the pending payload is now stale relative to
        # either the new intermediate update or the incoming terminal one.
        # `Timer.cancel()` only prevents a not-yet-started callback; the
        # identity check inside `deferred_emit` handles the case where
        # `run()` already entered the callback before we acquired the lock.
        if progress.status in _TERMINAL_STATUSES:
            _cancel_timer_locked(_debounce_states.pop(instance_id, None))
            emit_now()
            return

        state = _debounce_states.setdefault(instance_id, _DebounceState())
        _cancel_timer_locked(state)

        # Check if this instance last emitted longer than debounce_delay ago
        now = time.time()
        if now - state.last_emit_time > debounce_delay:
            state.last_emit_time = now
            emit_now()
        else:
            new_timer = threading.Timer(debounce_delay, deferred_emit)
            scheduled[0] = new_timer
            state.timer = new_timer
            new_timer.start()


def _cancel_timer_locked(state: _DebounceState | None):
    """Cancel and forget an instance's pending timer. Caller must hold `_emit_lock`."""
    if state is not None and state.timer is not None:
        state.timer.cancel()
        state.timer = None


def emit_report_generated(report_generated: ReportGenerated):
    """Emit a report update notification to all connected clients."""
    if socketio is not None and hasattr(socketio, "emit"):
        data = report_generated.to_dict()
        socketio.emit(Messages.REPORT_GENERATED, data)
        logger.info("Report update notification sent: %r", report_generated.report_name)


def register_handlers(socketio_instance):
    global socketio
    socketio = socketio_instance

    @socketio.on("connect")
    def handle_connect():
        from flask import request

        sid = getattr(request, "sid", "")

        # False refuses the handshake; after disconnect(), Socket.IO still acknowledges it.
        instance_id = request.args.get("instanceId")
        if not instance_id:
            logger.warning("No instanceId provided, refusing the connection.")
            return False
        # Checked before it is logged: a hosted caller chooses it.
        if current_app.config["SERVER_MODE"] and not is_valid_hosted_instance_id(
            instance_id
        ):
            logger.warning("Malformed instanceId provided, refusing the connection.")
            return False
        # A room receives its instance's events, and an instance ID travels in every
        # query string, so holding one must not be enough to listen in.
        if current_app.config["SERVER_MODE"] and not session_owns_hosted_instance(
            instance_id
        ):
            logger.warning(
                "Refusing a hosted socket for an instance this session does not own."
            )
            return False

        logger.info(f"Received instanceId: {instance_id}, socket ID: {sid}")
        join_room(instance_id)  # Join the room identified by the instanceId
        with _tab_clients_lock:
            tab_clients.setdefault(instance_id, set()).add(sid)
        logger.info(f"Joined room: {instance_id}")

    @socketio.on("disconnect")
    def handle_disconnect():
        from flask import request

        sid = getattr(request, "sid", "")
        # A socket joins one instance's room; find it and forget only this socket,
        # leaving any other socket on the same instance in the room.
        with _tab_clients_lock:
            instance_id = next(
                (key for key, sids in tab_clients.items() if sid in sids), None
            )
            if instance_id is None:
                return
            sids = tab_clients[instance_id]
            sids.discard(sid)
            if not sids:
                del tab_clients[instance_id]
        leave_room(instance_id)
        logger.info(
            f"Client disconnected from instanceId: {instance_id}, Socket ID: {sid}"
        )
