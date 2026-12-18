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

from unittest.mock import MagicMock

import pytest
from ttnn_visualizer import sockets
from ttnn_visualizer.sockets import FileProgress, FileStatus, emit_file_status


@pytest.fixture
def fake_socketio(monkeypatch):
    """Replace module-level `socketio` with a mock and reset debounce state."""
    fake = MagicMock()
    monkeypatch.setattr(sockets, "socketio", fake)
    states: dict = {}
    monkeypatch.setattr(sockets, "_debounce_states", states)
    yield fake
    # Stop any timer the test may have spawned so it doesn't fire post-teardown.
    for state in states.values():
        if state.timer is not None:
            state.timer.cancel()


def _pending_timer(instance_id: str):
    state = sockets._debounce_states.get(instance_id)
    return None if state is None else state.timer


def _emitted_to(fake_socketio) -> list:
    return [call.kwargs.get("to") for call in fake_socketio.emit.mock_calls]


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
    """Hosted, several instances sync at once: one's progress must not hold back another's."""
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
    # Fire tab-a's timer by hand, as `Timer.run()` would: no sleeping on CI.
    queued_for_a.function()
    assert _emitted_to(fake_socketio) == ["tab-a", "tab-b", "tab-b", "tab-a"]


def test_a_terminal_status_forgets_its_instances_debounce_state(fake_socketio):
    """The per-instance map must not grow with every instance that ever synced."""
    emit_file_status(_progress(FileStatus.DOWNLOADING), instance_id="tab-a")
    emit_file_status(_progress(FileStatus.FINISHED), instance_id="tab-a")

    assert "tab-a" not in sockets._debounce_states
