# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Tests for the file-status socket debounce behaviour.

The debounce smooths out chatty intermediate updates (STARTED/DOWNLOADING)
during fast multi-file syncs. Terminal updates (FINISHED/FAILED) must
*always* flush immediately so the client sees the final state before its
own post-request reset (otherwise a 500ms-delayed FINISHED can land after
the overlay has been reset and briefly reopen it).
"""

from datetime import datetime
from unittest.mock import MagicMock

import pytest
from ttnn_visualizer import sockets
from ttnn_visualizer.sockets import (
    FileProgress,
    FileStatus,
    ReportGenerated,
    emit_file_status,
)


@pytest.fixture
def fake_socketio(monkeypatch):
    """Replace module-level `socketio` with a mock and reset debounce state."""
    fake = MagicMock()
    monkeypatch.setattr(sockets, "socketio", fake)
    states: dict[str | None, sockets._DebounceState] = {}
    monkeypatch.setattr(sockets, "_debounce_states", states)
    # Tests fire queued timers by hand; a delay no CI pause reaches keeps the
    # real `threading.Timer` from firing first. Still debounces: "within the
    # delay" now means any time during the test.
    monkeypatch.setattr(sockets, "debounce_delay", 3600)
    yield fake
    # Stop any timer the test may have spawned so it doesn't fire post-teardown.
    for state in states.values():
        sockets._cancel_timer_locked(state)


def _pending_timer(instance_id: str | None):
    state = sockets._debounce_states.get(instance_id)
    return None if state is None else state.timer


def _emitted_to(fake_socketio) -> list:
    return [call.kwargs.get("to") for call in fake_socketio.emit.mock_calls]


def _fire_by_hand(timer) -> None:
    """Run a queued timer's callback now, as `Timer.run()` would, without sleeping.

    Cancelling first stops the real timer thread, which would otherwise wait
    out the fixture's long delay and hold up the interpreter's exit.
    """
    timer.cancel()
    timer.function()


def _emitted_statuses(fake_socketio) -> list:
    return [call.args[1]["status"] for call in fake_socketio.emit.mock_calls]


def _progress(status: FileStatus) -> FileProgress:
    return FileProgress(
        current_file_name="example.txt",
        number_of_files=1,
        percent_of_current=0,
        finished_files=0,
        status=status,
    )


def test_intermediate_status_emits_first_call_immediately(fake_socketio):
    # First emit after a long idle period flushes immediately.
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    assert fake_socketio.emit.call_count == 1


def test_intermediate_burst_is_debounced(fake_socketio):
    # First call flushes; immediate follow-ups within the debounce window
    # should *not* emit synchronously (they schedule a timer instead).
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    assert fake_socketio.emit.call_count == 1

    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    assert fake_socketio.emit.call_count == 1
    assert _pending_timer("abc") is not None


def test_finished_status_flushes_immediately_even_during_debounce(fake_socketio):
    # Prime the debounce so the next intermediate call would be queued.
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    assert fake_socketio.emit.call_count == 1
    assert _pending_timer("abc") is not None

    emit_file_status(_progress(FileStatus.FINISHED), instance_id="abc")

    # FINISHED must emit synchronously and cancel the queued intermediate.
    assert fake_socketio.emit.call_count == 2
    assert _pending_timer("abc") is None


def test_failed_status_flushes_immediately(fake_socketio):
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    assert fake_socketio.emit.call_count == 1

    emit_file_status(_progress(FileStatus.FAILED), instance_id="abc")

    assert fake_socketio.emit.call_count == 2
    assert _pending_timer("abc") is None


def test_finished_payload_carries_terminal_status(fake_socketio):
    emit_file_status(_progress(FileStatus.FINISHED), instance_id="abc")
    assert fake_socketio.emit.call_count == 1
    _, args, kwargs = fake_socketio.emit.mock_calls[0]
    payload = args[1]
    assert payload["status"] == FileStatus.FINISHED.value
    assert payload["instance_id"] == "abc"
    assert kwargs.get("to") == "abc"


def test_terminal_status_does_not_race_a_firing_timer(fake_socketio):
    """A queued timer callback that fires *after* a terminal FINISHED has
    cancelled it must bail out, not emit a stale DOWNLOADING.

    Deterministic reconstruction of the production race:
      1. Queue a DOWNLOADING timer (captures its callback closure).
      2. Send FINISHED — flushes immediately, clears the instance's timer.
      3. Manually invoke the captured callback, simulating the case where
         `Timer.run()` had already entered the callback before `cancel()`
         won the race. The identity check inside `deferred_emit` must
         observe its instance's timer `is not scheduled[0]` and return without
         emitting.

    No `time.sleep`, no real timer scheduling — flake-free on slow CI.
    """
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")  # flushes
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")  # queued
    assert fake_socketio.emit.call_count == 1
    assert _pending_timer("abc") is not None

    queued_callback = _pending_timer("abc").function

    emit_file_status(_progress(FileStatus.FINISHED), instance_id="abc")
    assert fake_socketio.emit.call_count == 2
    assert _pending_timer("abc") is None

    # Simulate the racing Timer thread invoking its callback after the
    # terminal flush has already cleared the instance's timer.
    queued_callback()

    assert fake_socketio.emit.call_count == 2  # still 2 — bailed out
    statuses = [call.args[1]["status"] for call in fake_socketio.emit.mock_calls]
    assert statuses == [FileStatus.DOWNLOADING.value, FileStatus.FINISHED.value]
    assert _pending_timer("abc") is None


def test_concurrent_instances_each_get_their_own_first_emit(fake_socketio):
    """Several instances sync at once: one's progress must not hold back another's."""
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-a")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-b")

    assert _emitted_to(fake_socketio) == ["tab-a", "tab-b"]


def test_one_instances_progress_does_not_cancel_anothers_queued_emit(fake_socketio):
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-a")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-a")  # queued
    queued_for_a = _pending_timer("tab-a")
    assert queued_for_a is not None

    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-b")
    emit_file_status(_progress(FileStatus.FINISHED), instance_id="tab-b")

    assert _pending_timer("tab-a") is queued_for_a
    _fire_by_hand(queued_for_a)
    assert _emitted_to(fake_socketio) == ["tab-a", "tab-b", "tab-b", "tab-a"]


@pytest.mark.parametrize("terminal", [FileStatus.FINISHED, FileStatus.FAILED])
@pytest.mark.parametrize("queued", [False, True], ids=["idle", "timer queued"])
def test_a_terminal_status_forgets_its_instances_debounce_state(
    fake_socketio, terminal, queued
):
    """The per-instance map must not grow with every instance that ever synced."""
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-a")
    if queued:
        emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-a")
        assert _pending_timer("tab-a") is not None

    emit_file_status(_progress(terminal), instance_id="tab-a")

    assert "tab-a" not in sockets._debounce_states
    assert _emitted_statuses(fake_socketio) == [
        FileStatus.DOWNLOADING.value,
        terminal.value,
    ]


def test_a_terminal_status_with_no_prior_progress_emits_and_stores_nothing(
    fake_socketio,
):
    emit_file_status(_progress(FileStatus.FAILED), instance_id="tab-a")

    assert _emitted_to(fake_socketio) == ["tab-a"]
    assert sockets._debounce_states == {}


def test_a_timer_left_from_a_finished_transfer_does_not_emit_into_the_next(
    fake_socketio,
):
    """A terminal status drops the instance's state and the next transfer makes
    a new one, so a stale timer's identity check runs against a state it never
    belonged to and must still bail out."""
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    stale = _pending_timer("abc")
    emit_file_status(_progress(FileStatus.FINISHED), instance_id="abc")

    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    current = _pending_timer("abc")
    assert current is not None and current is not stale

    _fire_by_hand(stale)

    assert _emitted_statuses(fake_socketio) == [
        FileStatus.DOWNLOADING.value,
        FileStatus.FINISHED.value,
        FileStatus.DOWNLOADING.value,
    ]
    assert _pending_timer("abc") is current


def test_progress_with_no_instance_is_debounced_apart_from_named_instances(
    fake_socketio,
):
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id=None)
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")

    assert _emitted_to(fake_socketio) == [None, "abc"]


def test_an_update_soon_after_a_deferred_flush_is_queued_again(fake_socketio):
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")
    _fire_by_hand(_pending_timer("abc"))
    assert fake_socketio.emit.call_count == 2

    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="abc")

    assert fake_socketio.emit.call_count == 2
    assert _pending_timer("abc") is not None


@pytest.mark.parametrize(
    "message",
    [_progress(FileStatus.DOWNLOADING), ReportGenerated(report_name="report")],
    ids=["file progress", "report generated"],
)
def test_emitted_timestamps_stay_naive_utc_iso(message):
    """Clients already receive a naive ISO string; a `+00:00` suffix would change it."""
    parsed = datetime.fromisoformat(message.timestamp)

    assert parsed.tzinfo is None
    assert "+" not in message.timestamp
