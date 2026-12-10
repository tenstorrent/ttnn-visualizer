# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The ingest endpoint is the one piece of network surface the event log has.

Nothing in a local install is authenticated and ``ALLOWED_ORIGINS`` is the only other
gate, so an endpoint that trusted its body would let any permitted page write arbitrary
lines into the exact file we are asking IT to parse. The tests that matter most here are
therefore the ones asserting a rejected batch leaves the log *untouched* — a half-written
batch is worse than a refused one, because a reader cannot tell it from a complete one.
"""

import json
import secrets
from http import HTTPStatus
from pathlib import Path

import pytest
from ttnn_visualizer import event_logging
from ttnn_visualizer.event_logging import (
    CLIENT_EVENT_DETAIL_FIELDS,
    EVENT_FIELD,
    EVENT_LOG_ID_LENGTH,
    EVENT_LOG_ID_SESSION_KEY,
    LOCAL_ONLY_CLIENT_EVENTS,
    LOG_SIZE_CHECK_INTERVAL_BYTES,
    MAX_EVENT_LOG_BATCH_EVENTS,
    RECORDING_DISABLED_ENV_VAR,
    RUN_ID_FIELD,
    SCHEMA_VERSION,
    SCHEMA_VERSION_FIELD,
    SESSION_COOKIE_HEADROOM_BYTES,
    TIMESTAMP_FIELD,
    EventLogEvent,
    get_disabled_marker_path,
)
from ttnn_visualizer.tests.event_log_readers import (
    parse_event_log_line,
    read_event_log_lines,
    total_event_log_events,
)
from ttnn_visualizer.views import MAX_EVENT_LOG_REQUEST_BYTES

EVENT_LOG_ENDPOINT = "/api/event-log/events"

REPORT_LOADED_EVENT = {
    "event": EventLogEvent.REPORT_LOADED.value,
    "details": {"kind": "profiler", "source": "upload"},
}
VIEW_OPENED_EVENT = {
    "event": EventLogEvent.VIEW_OPENED.value,
    "details": {"view": "operations"},
}


@pytest.fixture(autouse=True)
def isolate_event_log(event_log_directory):
    """Autouse rather than opt-in: forgetting it would append to the developer's own log.

    An opt-in fixture fails open here — a test that omits it still passes, having written
    to ``~/.ttnn-visualizer/usage``.
    """
    return event_log_directory


@pytest.fixture(autouse=True)
def local_mode(app):
    # Exercise the longstanding local contract by default; hosted partition tests opt in.
    previous = app.config["SERVER_MODE"]
    app.config["SERVER_MODE"] = False
    yield
    app.config["SERVER_MODE"] = previous


def _post_events(client, events):
    return client.post(EVENT_LOG_ENDPOINT, json={"events": events})


def _event_log_id(client):
    with client.session_transaction() as flask_session:
        return flask_session.get(EVENT_LOG_ID_SESSION_KEY)


def test_hosted_instance_records_to_its_session_directory(
    app, client, event_log_directory
):
    app.config["SERVER_MODE"] = True

    response = _post_events(client, [REPORT_LOADED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT
    event_log_id = _event_log_id(client)
    assert isinstance(event_log_id, str)
    assert len(event_log_id) == EVENT_LOG_ID_LENGTH
    assert len(read_event_log_lines(event_log_directory / event_log_id)) == 1


def test_hosted_session_reuses_its_log(app, client, event_log_directory):
    app.config["SERVER_MODE"] = True

    _post_events(client, [REPORT_LOADED_EVENT])
    event_log_id = _event_log_id(client)
    _post_events(client, [VIEW_OPENED_EVENT])

    assert len(read_event_log_lines(event_log_directory / event_log_id)) == 2
    assert [path.name for path in event_log_directory.iterdir() if path.is_dir()] == [
        event_log_id
    ]


def test_hosted_clients_get_distinct_logs(app, client, event_log_directory):
    app.config["SERVER_MODE"] = True
    other_client = app.test_client()

    _post_events(client, [REPORT_LOADED_EVENT])
    _post_events(other_client, [VIEW_OPENED_EVENT])

    first_id = _event_log_id(client)
    second_id = _event_log_id(other_client)
    assert first_id != second_id
    assert len(read_event_log_lines(event_log_directory / first_id)) == 1
    assert len(read_event_log_lines(event_log_directory / second_id)) == 1


def test_hosted_endpoint_enforces_per_log_batch_rate_limit(
    app, client, event_log_directory, monkeypatch
):
    app.config["SERVER_MODE"] = True
    monkeypatch.setattr(event_logging, "MAX_HOSTED_BATCHES_PER_MINUTE", 1)

    assert (
        _post_events(client, [VIEW_OPENED_EVENT]).status_code == HTTPStatus.NO_CONTENT
    )
    assert (
        _post_events(client, [VIEW_OPENED_EVENT]).status_code == HTTPStatus.NO_CONTENT
    )

    event_log_id = _event_log_id(client)
    assert len(read_event_log_lines(event_log_directory / event_log_id)) == 1


def test_hosted_malformed_batch_is_rejected_before_rate_admission(
    app, client, monkeypatch
):
    app.config["SERVER_MODE"] = True
    monkeypatch.setattr(event_logging, "MAX_HOSTED_BATCHES_PER_MINUTE", 0)

    response = _post_events(client, [{"not": "a valid event"}])

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert _event_log_id(client) is None


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        ("not json", "text/plain"),
        ("{", "application/json"),
    ],
)
def test_hosted_malformed_requests_create_no_session_or_log(
    app, client, event_log_directory, body, content_type
):
    app.config["SERVER_MODE"] = True

    response = client.post(
        EVENT_LOG_ENDPOINT,
        data=body,
        content_type=content_type,
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert _event_log_id(client) is None
    assert not event_log_directory.exists()


def test_hosted_reservation_failure_is_silent_and_warns_once(
    app, client, event_log_directory, monkeypatch, caplog
):
    app.config["SERVER_MODE"] = True

    def _raise_reservation_error(*_args):
        raise OSError("read-only event-log root")

    monkeypatch.setattr(
        event_logging,
        "_reserve_hosted_log",
        _raise_reservation_error,
    )

    with caplog.at_level("WARNING"):
        responses = [_post_events(client, [VIEW_OPENED_EVENT]) for _ in range(3)]

    assert [response.status_code for response in responses] == [
        HTTPStatus.NO_CONTENT
    ] * 3
    assert not event_log_directory.exists()
    warnings = [
        record
        for record in caplog.records
        if "Unable to reserve hosted event log" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_hosted_cookie_headroom_trims_report_history_before_minting_id(
    app, client, event_log_directory
):
    app.config["SERVER_MODE"] = True
    app.config["SESSION_MAX_UPLOADED_REPORTS"] = 100

    serializer = app.session_interface.get_signing_serializer(app)
    target_size = app.config["MAX_COOKIE_SIZE"] - SESSION_COOKIE_HEADROOM_BYTES
    history: list[str] = []
    # Random names, as uploads' are: the cookie is compressed, so repetitive ones would
    # never fill it. Just past the headroom, and still a cookie browsers send.
    while len(serializer.dumps({"profiler_paths": history})) <= target_size:
        history.append(secrets.token_hex(52))
    with client.session_transaction() as flask_session:
        flask_session["profiler_paths"] = history

    response = _post_events(client, [VIEW_OPENED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert _event_log_id(client)
    assert len(read_event_log_lines(event_log_directory / _event_log_id(client))) == 1
    with client.session_transaction() as flask_session:
        kept = flask_session["profiler_paths"]
    assert 0 < len(kept) < len(history)
    assert kept == history[-len(kept) :]


def test_hosted_endpoint_enforces_log_quota(
    app, client, event_log_directory, monkeypatch
):
    app.config["SERVER_MODE"] = True
    monkeypatch.setattr(event_logging, "MAX_HOSTED_EVENT_LOGS", 1)
    other_client = app.test_client()

    assert (
        _post_events(client, [VIEW_OPENED_EVENT]).status_code == HTTPStatus.NO_CONTENT
    )
    assert (
        _post_events(other_client, [VIEW_OPENED_EVENT]).status_code
        == HTTPStatus.NO_CONTENT
    )

    assert (
        len(list(event_log_directory.glob(f"*/{event_logging.EVENT_LOG_FILENAME}")))
        == 1
    )


def test_hosted_log_path_ignores_caller_supplied_ids(app, client, event_log_directory):
    app.config["SERVER_MODE"] = True
    supplied_id = "f" * EVENT_LOG_ID_LENGTH

    response = client.post(
        EVENT_LOG_ENDPOINT,
        query_string={"usageSessionId": supplied_id},
        json={"events": [VIEW_OPENED_EVENT], "usageSessionId": supplied_id},
    )

    actual_id = _event_log_id(client)
    assert response.status_code == HTTPStatus.NO_CONTENT
    assert actual_id != supplied_id
    assert not (event_log_directory / supplied_id).exists()
    assert len(read_event_log_lines(event_log_directory / actual_id)) == 1


def test_hosted_session_replaces_a_malformed_stored_id(
    app, client, event_log_directory
):
    app.config["SERVER_MODE"] = True
    with client.session_transaction() as flask_session:
        flask_session[EVENT_LOG_ID_SESSION_KEY] = "../escape"

    _post_events(client, [VIEW_OPENED_EVENT])

    replacement = _event_log_id(client)
    assert replacement != "../escape"
    assert len(replacement) == EVENT_LOG_ID_LENGTH
    assert len(read_event_log_lines(event_log_directory / replacement)) == 1


def test_minting_a_hosted_event_log_id_does_not_make_the_session_permanent(app, client):
    app.config["SERVER_MODE"] = True

    _post_events(client, [VIEW_OPENED_EVENT])

    with client.session_transaction() as flask_session:
        assert flask_session.get(EVENT_LOG_ID_SESSION_KEY)
        assert flask_session.permanent is False


def test_hosted_event_log_keeps_an_existing_permanent_session_id(
    app, client, event_log_directory
):
    app.config["SERVER_MODE"] = True
    existing_id = "c" * EVENT_LOG_ID_LENGTH
    with client.session_transaction() as flask_session:
        flask_session[EVENT_LOG_ID_SESSION_KEY] = existing_id
        flask_session.permanent = True

    _post_events(client, [VIEW_OPENED_EVENT])

    with client.session_transaction() as flask_session:
        assert flask_session[EVENT_LOG_ID_SESSION_KEY] == existing_id
        assert flask_session.permanent is True
    assert len(read_event_log_lines(event_log_directory / existing_id)) == 1


def test_hosted_opt_out_creates_no_session_or_log(
    app, client, event_log_directory, monkeypatch
):
    app.config["SERVER_MODE"] = True
    monkeypatch.setenv(RECORDING_DISABLED_ENV_VAR, "true")

    response = _post_events(client, [VIEW_OPENED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert _event_log_id(client) is None
    assert not event_log_directory.exists()


def test_string_false_server_mode_remains_local(app, client, event_log_directory):
    app.config["SERVER_MODE"] = "false"

    response = _post_events(client, [VIEW_OPENED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert _event_log_id(client) is None
    assert len(read_event_log_lines(event_log_directory)) == 1


def test_accepted_batch_appends_one_well_formed_line_per_event(
    client, event_log_directory
):
    response = _post_events(client, [REPORT_LOADED_EVENT, VIEW_OPENED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT

    lines = read_event_log_lines(event_log_directory)
    assert len(lines) == 2

    first, second = (parse_event_log_line(line) for line in lines)

    assert first[EVENT_FIELD] == EventLogEvent.REPORT_LOADED.value
    assert first["kind"] == "profiler"
    assert first["source"] == "upload"
    assert second[EVENT_FIELD] == EventLogEvent.VIEW_OPENED.value
    assert second["view"] == "operations"

    for fields in (first, second):
        # Server-supplied, every one of them: a client cannot set any of these.
        assert fields[SCHEMA_VERSION_FIELD] == str(SCHEMA_VERSION)
        assert fields[TIMESTAMP_FIELD].endswith("Z")
        assert fields[RUN_ID_FIELD]


def test_accepted_batch_totals_the_way_the_collector_reads_it(
    client, event_log_directory
):
    """Cumulative counts have to come out right, since a decrease reads as a reset."""
    _post_events(client, [VIEW_OPENED_EVENT] * 3)

    assert total_event_log_events(read_event_log_lines(event_log_directory)) == 3


@pytest.mark.parametrize(
    "event",
    [
        pytest.param({"event": "not_an_event", "details": {}}, id="unknown_event"),
        pytest.param(
            {"event": EventLogEvent.APP_START.value, "details": {}},
            id="server_owned_app_start",
        ),
        pytest.param(
            {
                "event": EventLogEvent.MCP_TOOL_CALLED.value,
                "details": {"tool": "load_report", "outcome": "ok"},
            },
            id="server_owned_mcp_tool_called",
        ),
        pytest.param(
            {
                "event": EventLogEvent.REPORT_LOADED.value,
                "details": {
                    "kind": "profiler",
                    "source": "upload",
                    "extra": "profiler",
                },
            },
            id="unknown_detail_key",
        ),
        pytest.param(
            {
                "event": EventLogEvent.REPORT_LOADED.value,
                "details": {"kind": "profiler"},
            },
            id="missing_detail_key",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "not_a_view"},
            },
            id="out_of_enum_value",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "operations\nts=2026-01-01T00:00:00Z"},
            },
            id="embedded_newline",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "view=forged"},
            },
            id="embedded_equals",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "operations", "ts": "2026-01-01T00:00:00Z"},
            },
            id="client_supplied_timestamp",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "operations", "schema_version": "99"},
            },
            id="client_supplied_schema_version",
        ),
        pytest.param(
            {"event": EventLogEvent.VIEW_OPENED.value, "details": {"view": 1}},
            id="non_string_value",
        ),
        pytest.param(
            {"event": EventLogEvent.VIEW_OPENED.value, "details": "operations"},
            id="details_not_an_object",
        ),
        pytest.param({"event": EventLogEvent.VIEW_OPENED.value}, id="details_absent"),
        pytest.param(
            {"event": EventLogEvent.NPE_PLAYBACK_STARTED.value},
            id="details_absent_on_an_event_without_details",
        ),
        pytest.param(
            {
                "event": EventLogEvent.NPE_PLAYBACK_STARTED.value,
                "details": {"npe_mode": "zones"},
            },
            id="detail_on_an_event_without_details",
        ),
        pytest.param(
            {
                "event": EventLogEvent.FILTER_USED.value,
                "details": {"filter_surface": "operations", "query": "matmul"},
            },
            id="filter_query_text",
        ),
        pytest.param(
            {
                "event": EventLogEvent.DRILLDOWN_OPENED.value,
                "details": {"drilldown_target": "operation_details"},
            },
            id="operation_details_is_not_a_drilldown",
        ),
        pytest.param(
            {
                "event": EventLogEvent.PERF_CHART_VIEWED.value,
                "details": {"perf_chart": "perf-chart-op-duration-histogram"},
            },
            id="perf_chart_as_its_dom_id",
        ),
        pytest.param({"details": {"view": "operations"}}, id="event_name_absent"),
    ],
)
def test_rejected_event_is_refused_and_appends_nothing(
    client, event_log_directory, event
):
    response = _post_events(client, [event])

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert read_event_log_lines(event_log_directory) == []


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("view_opened", id="bare_string"),
        pytest.param(None, id="null"),
        pytest.param(["view_opened"], id="list"),
    ],
)
def test_a_batch_element_that_is_not_an_object_is_refused(
    client, event_log_directory, entry
):
    response = _post_events(client, [entry])

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert read_event_log_lines(event_log_directory) == []


def test_unknown_top_level_event_keys_are_refused(client, event_log_directory):
    """Closed at the envelope level too, so a dropped field cannot pass for a sent one."""
    response = _post_events(
        client, [{**VIEW_OPENED_EVENT, "run_id": "forged01", "note": "hello"}]
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert read_event_log_lines(event_log_directory) == []


ACCEPTED_EVENTS = {
    EventLogEvent.REPORT_LOADED: {"kind": "profiler", "source": "upload"},
    EventLogEvent.REPORT_LOAD_FAILED: {
        "kind": "performance",
        "reason_class": "parse_error",
    },
    EventLogEvent.VIEW_OPENED: {"view": "operations"},
    EventLogEvent.VIEW_ENGAGED: {"view": "performance"},
    EventLogEvent.PERF_CHART_VIEWED: {"perf_chart": "matmul_device_time"},
    EventLogEvent.PERF_TABLE_OPTION_TOGGLED: {"perf_table_option": "tracing_mode"},
    EventLogEvent.PERF_COMPARISON_USED: {"report_count_bucket": "three_or_more"},
    EventLogEvent.NPE_PLAYBACK_STARTED: {},
    EventLogEvent.NPE_MODE_CHANGED: {"npe_mode": "cycles_scale"},
    EventLogEvent.DRILLDOWN_OPENED: {"drilldown_target": "source_file"},
    EventLogEvent.FILTER_USED: {"filter_surface": "perf_op_code"},
    EventLogEvent.REMOTE_CONNECTION_TEST: {
        "connection_test_result": "report_path_failed"
    },
}


def test_the_round_trip_fixture_covers_every_client_postable_event():
    """The parametrisation above is hand-written, so nothing else would notice a gap.

    A new entry in ``CLIENT_EVENT_DETAIL_FIELDS`` fails no existing test: it would
    simply never be posted, and the suite would stay green while end-to-end coverage
    quietly narrowed.
    """
    assert set(ACCEPTED_EVENTS) == set(CLIENT_EVENT_DETAIL_FIELDS)


@pytest.mark.parametrize("event", list(ACCEPTED_EVENTS), ids=lambda event: event.value)
def test_every_client_postable_event_round_trips(client, event_log_directory, event):
    """Every postable event, not only those the other cases happen to use.

    A detail tuple naming the wrong-but-valid field — ``view`` where ``reason_class``
    belongs — would satisfy the schema meta-tests and fail only here.
    """
    details = ACCEPTED_EVENTS[event]

    response = _post_events(client, [{"event": event.value, "details": details}])

    assert response.status_code == HTTPStatus.NO_CONTENT

    written = parse_event_log_line(read_event_log_lines(event_log_directory)[0])

    assert written[EVENT_FIELD] == event.value
    assert set(CLIENT_EVENT_DETAIL_FIELDS[event]) <= set(written)
    for field, value in details.items():
        assert written[field] == value


def test_a_batch_shares_one_run_id(client, event_log_directory):
    """Session shape is only reconstructable if one flush reads as one flush."""
    _post_events(client, [REPORT_LOADED_EVENT, VIEW_OPENED_EVENT])

    first, second = (
        parse_event_log_line(line) for line in read_event_log_lines(event_log_directory)
    )

    assert first[RUN_ID_FIELD] == second[RUN_ID_FIELD]


def test_a_full_batch_of_the_largest_event_fits_the_byte_cap(
    client, event_log_directory
):
    """The two caps have to be consistent, or a legal max batch 413s.

    ``test_batch_at_the_cap_is_accepted`` uses the smallest event and so leaves most of
    the byte budget unused; this posts the longest permitted detail values, which is the
    combination that would break first if either cap moved.
    """
    largest = {
        "event": EventLogEvent.REPORT_LOAD_FAILED.value,
        "details": {
            "kind": "cluster_descriptor",
            "reason_class": "unsupported_version",
        },
    }

    response = _post_events(client, [largest] * MAX_EVENT_LOG_BATCH_EVENTS)

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert len(read_event_log_lines(event_log_directory)) == MAX_EVENT_LOG_BATCH_EVENTS


def test_a_failed_write_does_not_fail_the_request(
    client, event_log_directory, monkeypatch, caplog
):
    """The contract that keeps instrumentation from taking the app down with it.

    Also pins one warning for the batch rather than one per event: a refactor back to
    per-event logging would turn a single failed flush into a screenful on a request
    path.
    """

    # `_append_line` rather than `os.write`, which is process-global while patched: an
    # unrelated write in the window would raise too, including the logging call this test
    # then reads back.
    def failing_append(_line):
        raise OSError("disk full")

    monkeypatch.setattr(event_logging, "_append_line", failing_append)

    with caplog.at_level("WARNING"):
        response = _post_events(client, [REPORT_LOADED_EVENT, VIEW_OPENED_EVENT])

    warnings = [record for record in caplog.records if "events" in record.getMessage()]

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert read_event_log_lines(event_log_directory) == []
    assert len(warnings) == 1
    assert "2 events" in warnings[0].getMessage()


def test_a_log_at_the_cap_accepts_no_further_events(
    client, event_log_directory, monkeypatch
):
    """Growth is client-driven now, so the cap has to hold on the write path too.

    Compaction runs at launch only, so without this an unthrottled client could drive
    the log past a limit the module documents as a privacy control, not just a disk one.

    Several flushes, because refusing one is not a cap. A version that re-derived the
    verdict from the byte counter refused the first flush and then accepted every flush
    until another whole interval had been appended — which a single-flush test cannot
    tell from a cap that holds.

    The log has to exist and hold something first: an absent or empty one is not over
    any cap, so the guard is deliberately silent until there is something to measure.
    """
    _post_events(client, [VIEW_OPENED_EVENT])
    already_written = read_event_log_lines(event_log_directory)
    assert len(already_written) == 1

    monkeypatch.setattr(event_logging, "MAX_LOG_BYTES", 0)
    event_logging._local_log_state.bytes_since_size_check = (
        LOG_SIZE_CHECK_INTERVAL_BYTES
    )

    for _ in range(3):
        response = _post_events(client, [REPORT_LOADED_EVENT])
        # 204 every time: a client that could tell a full log from a written one would
        # have something to back off from, and this is not its business.
        assert response.status_code == HTTPStatus.NO_CONTENT

    assert read_event_log_lines(event_log_directory) == already_written


def test_a_full_log_is_reported_once_rather_than_per_flush(
    client, event_log_directory, monkeypatch, caplog
):
    """Silent refusal reads as "nobody uses this machine" months later.

    One line on the way in, and no more: the endpoint answers 204 either way, so without
    it there is nothing anywhere to distinguish recording having stopped from a user
    having stopped — and with one per flush it would bury the application's own log.
    """
    _post_events(client, [VIEW_OPENED_EVENT])

    monkeypatch.setattr(event_logging, "MAX_LOG_BYTES", 0)
    event_logging._local_log_state.bytes_since_size_check = (
        LOG_SIZE_CHECK_INTERVAL_BYTES
    )

    with caplog.at_level("WARNING"):
        for _ in range(3):
            _post_events(client, [VIEW_OPENED_EVENT])

    warnings = [
        record for record in caplog.records if "byte cap" in record.getMessage()
    ]

    assert len(warnings) == 1


def test_the_size_check_is_amortised_rather_than_per_request(
    client, event_log_directory, monkeypatch
):
    """One stat per interval, not one per flush — this route is called often by design."""
    stats = []
    real_stat = Path.stat

    def counting_stat(self, *args, **kwargs):
        if self.name == event_logging.EVENT_LOG_FILENAME:
            stats.append(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counting_stat)

    for _ in range(5):
        _post_events(client, [VIEW_OPENED_EVENT])

    # Snapshot before reading the log back: `read_event_log_lines` stats it too, via
    # `exists()`, and would be counted as a sixth request's check.
    checks_during_requests = len(stats)

    assert len(read_event_log_lines(event_log_directory)) == 5
    # The first append checks (the fixture primes the counter); the remaining four are
    # nowhere near LOG_SIZE_CHECK_INTERVAL_BYTES of appended data.
    assert checks_during_requests == 1


def test_the_topology_overlay_is_a_countable_view(client, event_log_directory):
    """A modal route is still a view, and this one is easy to lose.

    ``ROUTES.CLUSTER`` has ``element: null`` only because ``Layout`` renders the overlay
    itself, so a mapping built from the route elements rather than from ``ROUTES`` would
    emit nothing here and the counter would read as "nobody opens topology".
    """
    response = _post_events(
        client,
        [{"event": EventLogEvent.VIEW_OPENED.value, "details": {"view": "topology"}}],
    )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert (
        parse_event_log_line(read_event_log_lines(event_log_directory)[0])["view"]
        == "topology"
    )


SECRET = "modelname-customer-a"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param({"event": SECRET, "details": {}}, id="event_name"),
        pytest.param(
            {"event": EventLogEvent.VIEW_OPENED.value, "details": {"view": SECRET}},
            id="detail_value",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "operations", SECRET: "x"},
            },
            id="detail_key",
        ),
        pytest.param(
            {**VIEW_OPENED_EVENT, SECRET: "x"},
            id="top_level_key",
        ),
        pytest.param(
            {"event": EventLogEvent.VIEW_OPENED.value, "details": SECRET},
            id="details_not_an_object",
        ),
        pytest.param(
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": {"a": SECRET}},
            },
            id="non_string_value",
        ),
    ],
)
def test_rejection_never_echoes_the_offending_value(client, event):
    """A response body must not become the way free-form text re-enters the system.

    Every rejection branch, not the one that happens to be easiest to reach: each message
    is written by hand, so the next one to grow an f-string is the one nobody tested.
    """
    response = _post_events(client, [event])

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert SECRET not in response.get_data(as_text=True)


def test_mixed_batch_appends_nothing_at_all(client, event_log_directory):
    """The case a naive loop passes: partial acceptance is the failure to guard against."""
    response = _post_events(
        client,
        [
            REPORT_LOADED_EVENT,
            VIEW_OPENED_EVENT,
            {
                "event": EventLogEvent.VIEW_OPENED.value,
                "details": {"view": "not_a_view"},
            },
        ],
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert read_event_log_lines(event_log_directory) == []


def test_oversized_batch_is_refused(client, event_log_directory):
    events = [VIEW_OPENED_EVENT] * (MAX_EVENT_LOG_BATCH_EVENTS + 1)

    response = _post_events(client, events)

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert read_event_log_lines(event_log_directory) == []


def test_batch_at_the_cap_is_accepted(client, event_log_directory):
    """Pins the boundary, so the cap cannot drift to off-by-one unnoticed."""
    response = _post_events(client, [VIEW_OPENED_EVENT] * MAX_EVENT_LOG_BATCH_EVENTS)

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert len(read_event_log_lines(event_log_directory)) == MAX_EVENT_LOG_BATCH_EVENTS


def test_oversized_body_is_refused_before_it_is_parsed(client, event_log_directory):
    """413 from Werkzeug, not 400: asserted rather than assumed, as it is framework-owned.

    The body is well-formed and would otherwise be accepted, so only the byte cap can
    reject it. Hosted ``MAX_CONTENT_LENGTH`` defaults to a report-sized cap, while
    local installs can leave it unlimited, so this route sets its own request limit.
    """
    padding = "x" * MAX_EVENT_LOG_REQUEST_BYTES

    response = client.post(
        EVENT_LOG_ENDPOINT,
        data=json.dumps({"events": [VIEW_OPENED_EVENT], "padding": padding}),
        content_type="application/json",
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == (
        f"Request exceeds the maximum request size of "
        f"{MAX_EVENT_LOG_REQUEST_BYTES} bytes."
    )
    assert read_event_log_lines(event_log_directory) == []


def test_plain_text_body_is_refused(client, event_log_directory):
    """Pins the contract the client's ``sendBeacon`` flush has to honour.

    A bare-string beacon is sent as ``text/plain``, which fails ``is_json`` and lands
    here; the client must post a Blob typed ``application/json``. Requiring the JSON
    content type is also what makes this a non-simple request, so a hostile origin needs
    a preflight ``ALLOWED_ORIGINS`` refuses.
    """
    response = client.post(
        EVENT_LOG_ENDPOINT,
        data=json.dumps({"events": [VIEW_OPENED_EVENT]}),
        content_type="text/plain;charset=UTF-8",
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert read_event_log_lines(event_log_directory) == []


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="events_absent"),
        pytest.param({"events": {}}, id="events_not_a_list"),
        pytest.param({"events": []}, id="events_empty"),
        pytest.param([REPORT_LOADED_EVENT], id="body_not_an_object"),
    ],
)
def test_malformed_body_is_refused(client, event_log_directory, payload):
    response = client.post(EVENT_LOG_ENDPOINT, json=payload)

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert read_event_log_lines(event_log_directory) == []


def test_unparseable_json_is_refused(client, event_log_directory):
    response = client.post(
        EVENT_LOG_ENDPOINT, data="{not json", content_type="application/json"
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert read_event_log_lines(event_log_directory) == []


def test_switch_off_via_environment_writes_nothing(
    client, event_log_directory, monkeypatch
):
    """Answers the same either way: whether a log exists here is not the client's business."""
    monkeypatch.setenv(RECORDING_DISABLED_ENV_VAR, "true")

    response = _post_events(client, [REPORT_LOADED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert read_event_log_lines(event_log_directory) == []


@pytest.mark.parametrize(
    "post",
    [
        pytest.param(
            lambda client: client.post(
                EVENT_LOG_ENDPOINT, data="{not json", content_type="application/json"
            ),
            id="unparseable_body",
        ),
        pytest.param(
            lambda client: _post_events(
                client, [VIEW_OPENED_EVENT] * (MAX_EVENT_LOG_BATCH_EVENTS + 1)
            ),
            id="oversized_batch",
        ),
        pytest.param(
            lambda client: _post_events(client, [{"event": "not_an_event"}]),
            id="unknown_event",
        ),
    ],
)
def test_a_disabled_install_answers_before_it_validates(
    client, event_log_directory, monkeypatch, post
):
    """The early off-switch check is what keeps a disabled install from parsing 16 KB.

    Pinned because moving it below validation is invisible otherwise: the other off-switch
    tests post well-formed bodies, so a disabled install would start answering 400 and 422
    to bodies it currently accepts silently, and the response would begin to depend on
    machine-local state the client is deliberately not told about.
    """
    monkeypatch.setenv(RECORDING_DISABLED_ENV_VAR, "true")

    response = post(client)

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert read_event_log_lines(event_log_directory) == []


def test_switch_off_via_marker_file_writes_nothing(client, event_log_directory):
    """The file half of the off switch, which is independent of the environment half."""
    event_log_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    get_disabled_marker_path().touch()

    response = _post_events(client, [REPORT_LOADED_EVENT])

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert read_event_log_lines(event_log_directory) == []


_LOCAL_ONLY_EVENT_DETAILS = {
    EventLogEvent.PERF_COMPARISON_USED: {"report_count_bucket": "one"},
    EventLogEvent.REMOTE_CONNECTION_TEST: {"connection_test_result": "success"},
}


def test_every_local_only_event_has_a_case_below():
    assert set(_LOCAL_ONLY_EVENT_DETAILS) == LOCAL_ONLY_CLIENT_EVENTS


@pytest.mark.parametrize("event", sorted(LOCAL_ONLY_CLIENT_EVENTS, key=str))
def test_hosted_endpoint_refuses_an_event_for_a_local_only_feature(
    app, client, event_log_directory, event
):
    """Comparison and remote sync do not exist hosted, so a hosted post is not real use."""
    app.config["SERVER_MODE"] = True

    response = _post_events(
        client,
        [
            REPORT_LOADED_EVENT,
            {EVENT_FIELD: event.value, "details": _LOCAL_ONLY_EVENT_DETAILS[event]},
        ],
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert (
        response.get_json()["error"] == "That event is not recorded under SERVER_MODE"
    )
    # Refused whole, like any batch carrying a bad event, so the session gains no log.
    assert _event_log_id(client) is None


@pytest.mark.parametrize("event", sorted(LOCAL_ONLY_CLIENT_EVENTS, key=str))
def test_local_endpoint_records_an_event_for_a_local_only_feature(
    client, event_log_directory, event
):
    response = _post_events(
        client,
        [{EVENT_FIELD: event.value, "details": _LOCAL_ONLY_EVENT_DETAILS[event]}],
    )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert len(read_event_log_lines(event_log_directory)) == 1
