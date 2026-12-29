# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A signpost range tt-perf-report cannot honour is refused, not answered.

`filter_by_signpost` only warns about a name it cannot find, then reports some other
window: the rows after the last signpost when neither name matched, or a one-sided
range when one did. An end before the start returns no rows. The perf report route
used to pass those straight through with a 200.
"""

import warnings
from http import HTTPStatus
from io import StringIO
from unittest import mock

import pandas as pd
import pytest
from tt_perf_report import perf_report
from ttnn_visualizer import csv_queries
from ttnn_visualizer.csv_queries import (
    IGNORED_SIGNPOST_RANGE,
    MAX_CACHED_SIGNPOST_READS,
    MAX_CHECKED_SIGNPOST_NAME_CHARS,
    MAX_CHECKED_SIGNPOST_NAMES,
    MAX_LISTED_SIGNPOST_CHARS,
    MAX_LISTED_SIGNPOSTS,
    OpsPerformanceReportQueries,
    check_signpost_range,
    ignored_range_key,
    range_checked_against,
    resolve_signposts,
    signpost_range_ignored,
    signposts_record,
)
from ttnn_visualizer.exceptions import InvalidSignpostRange, PerformanceSourceChanged
from ttnn_visualizer.extensions import db
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.perf_report_cache import (
    ENTRY_SUFFIX,
    entry_key,
    performance_report_cache_directory,
)
from ttnn_visualizer.tests.hardware_counter_capture import CP1252_MISREADS
from ttnn_visualizer.tests.smoke_capture import (
    MARKED_STARTS,
    SIGNPOST_END_POSITION,
    SIGNPOST_START_POSITION,
    SIGNPOSTED_WINDOW_IDS,
    host_time_reversed_rows,
    signpost,
    signposted_rows,
    smoke_rows,
    write_marked_copy,
    write_ops_perf,
    write_unterminated_ops_perf,
)

REPORT_ENDPOINT = "/api/performance/perf-results/report"

# Both names repeat, as per-iteration signposts do. Positions are data rows from 0:
# A at 0 and 4, B at 2 and 6.
REPEATED = [
    ("signpost", "A"),
    ("tt_dnn_device", "x"),
    ("signpost", "B"),
    ("tt_dnn_device", "y"),
    ("signpost", "A"),
    ("tt_dnn_device", "z"),
    ("signpost", "B"),
]


# Host start times running against file order, so the earliest A by host time is
# its last in the file. Positions: A at 0 and 4, B at 2.
HOST_TIME_REVERSED = [
    ("signpost", "A", "30"),
    ("tt_dnn_device", "x", "25"),
    ("signpost", "B", "20"),
    ("tt_dnn_device", "y", "15"),
    ("signpost", "A", "10"),
]


def _raw_csv(rows) -> str:
    header = "OP TYPE,OP CODE" + (",HOST START TS" if len(rows[0]) == 3 else "")
    return "\n".join([header, *(",".join(row) for row in rows), ""])


def _resolved(rows, tracing_mode=False):
    return resolve_signposts(StringIO(_raw_csv(rows)), tracing_mode)


def _window(rows, start, end, tracing_mode=False):
    """The positions tt-perf-report itself keeps, with signposts printed.

    Sorted first as `generate_perf_report` sorts before it filters, so the window is
    the one the report would hold rather than the filter's alone.
    """
    frame = pd.read_csv(StringIO(_raw_csv(rows)))
    if "HOST START TS" in frame.columns and not tracing_mode:
        frame = frame.sort_values(by="HOST START TS")
    return sorted(perf_report.filter_by_signpost(frame, start, end, False, True).index)


class TestCheckSignpostRange:
    @pytest.mark.parametrize(
        "start, end, window",
        [
            ("A", "B", [1]),
            # One name for both bounds ends at its second occurrence.
            ("A", "A", [1, 2, 3]),
            ("A", None, [1, 2, 3, 4, 5, 6]),
            (None, "B", [0, 1]),
        ],
    )
    def test_an_accepted_range_is_the_first_occurrence_window(self, start, end, window):
        """Pins the semantics the check assumes against the library itself."""
        check_signpost_range(_resolved(REPEATED), start, end)

        assert _window(REPEATED, start, end) == window

    def test_no_range_is_not_checked(self):
        nothing = resolve_signposts(StringIO("not,a\ncsv\n"))

        check_signpost_range(nothing, None, None)
        check_signpost_range(nothing, "", "")

    def test_an_absent_name_is_refused_with_the_names_held(self):
        with pytest.raises(
            InvalidSignpostRange, match="no signpost named 'C'"
        ) as raised:
            check_signpost_range(_resolved(REPEATED), "C", "B")

        assert "'A', 'B'" in str(raised.value)
        # What it guards against: tt-perf-report applies the bound it found and
        # quietly drops the other.
        assert _window(REPEATED, "C", "B") == [0, 1]

    def test_an_absent_end_is_refused_too(self):
        with pytest.raises(InvalidSignpostRange, match="no signpost named 'C'"):
            check_signpost_range(_resolved(REPEATED), "A", "C")

    def test_a_range_on_a_report_without_signposts_is_answered_whole(self):
        """tt-perf-report uses the whole file here, and says so: no other window."""
        resolved = _resolved([("tt_dnn_device", "x")])

        check_signpost_range(resolved, "A", "B")

        assert signpost_range_ignored(resolved, "A", "B")
        assert not signpost_range_ignored(resolved, None, None)
        assert not signpost_range_ignored(_resolved(REPEATED), "A", "B")

    def test_a_long_list_of_names_is_capped(self):
        rows = [("signpost", f"S{index}") for index in range(MAX_LISTED_SIGNPOSTS + 3)]

        with pytest.raises(InvalidSignpostRange, match="and 3 more") as raised:
            check_signpost_range(_resolved(rows), "missing", None)

        assert f"'S{MAX_LISTED_SIGNPOSTS}'" not in str(raised.value)

    def test_a_name_too_long_to_pass_back_is_counted_rather_than_listed(self):
        """It is the capture's text, so the refusal stays short. #2208"""
        at_bound = "A" * MAX_LISTED_SIGNPOST_CHARS
        rows = [("signpost", at_bound), ("signpost", "L" * 300), ("signpost", "B")]

        with pytest.raises(InvalidSignpostRange) as raised:
            check_signpost_range(_resolved(rows), "missing", None)

        refusal = str(raised.value)
        assert f"it holds {at_bound!r}, 'B'; 1 more have names past" in refusal
        assert "LLL" not in refusal
        assert len(refusal) < 2 * MAX_LISTED_SIGNPOST_CHARS

    def test_a_report_whose_every_name_is_too_long_says_so(self):
        rows = [("signpost", "L" * 300), ("signpost", "M" * 300)]

        with pytest.raises(InvalidSignpostRange) as raised:
            check_signpost_range(_resolved(rows), "missing", None)

        assert str(raised.value) == (
            "no signpost named 'missing' in this report; none of its signpost names "
            f"is short enough to list; 2 more have names past "
            f"{MAX_LISTED_SIGNPOST_CHARS} characters, which are not listed"
        )

    def test_one_name_for_both_bounds_needs_two_occurrences(self):
        rows = [("signpost", "A"), ("tt_dnn_device", "x")]

        with pytest.raises(InvalidSignpostRange, match="occurs once"):
            check_signpost_range(_resolved(rows), "A", "A")

    def test_an_end_before_the_start_is_refused_with_both_ids(self):
        # B first occurs at position 2 (id 4), A at 0 (id 2), so B..A is empty --
        # even though a later A follows the first B.
        with pytest.raises(
            InvalidSignpostRange,
            match="'A' resolves to id 2, before start signpost 'B' at id 4",
        ) as raised:
            check_signpost_range(_resolved(REPEATED), "B", "A")

        assert "first occurrence by file position" in str(raised.value)
        assert _window(REPEATED, "B", "A") == []

    def test_a_bound_is_its_earliest_occurrence_by_host_time(self):
        """tt-perf-report sorts by host start time before it resolves a name.

        By file order A..B is the row between them; by host time A is the last row
        in the file, after B, so the report would hold nothing.
        """
        with pytest.raises(InvalidSignpostRange, match="by host start time"):
            check_signpost_range(_resolved(HOST_TIME_REVERSED), "A", "B")

        assert _window(HOST_TIME_REVERSED, "A", "B") == []

    def test_tracing_mode_resolves_by_file_order(self):
        """Tracing mode leaves the rows unsorted, so the first A in the file counts."""
        check_signpost_range(_resolved(HOST_TIME_REVERSED, tracing_mode=True), "A", "B")

        assert _window(HOST_TIME_REVERSED, "A", "B", tracing_mode=True) == [1]

    def test_one_name_for_both_bounds_resolves_by_host_time_too(self):
        """The earliest A by host time is the later one in the file, so A..A is empty."""
        with pytest.raises(InvalidSignpostRange, match="the end its second"):
            check_signpost_range(_resolved(HOST_TIME_REVERSED), "A", "A")

        assert _window(HOST_TIME_REVERSED, "A", "A") == []

    def test_a_report_without_the_signpost_columns_has_no_signposts(self):
        resolved = resolve_signposts(StringIO("OP CODE,HOST START TS\nx,1\n"))

        check_signpost_range(resolved, "A", None)

        assert signpost_range_ignored(resolved, "A", None)

    def test_a_nameless_signpost_is_not_offered(self):
        resolved = _resolved([("signpost", "A"), ("signpost", ""), ("x", "y")])

        assert resolved.listing() == [{"id": 2, "op_code": "A"}]


@pytest.mark.parametrize("tracing_mode", [False, True])
def test_a_chunked_parse_resolves_the_same_positions(tracing_mode):
    """`low_memory`, which the agent reads with: ties in host time included."""
    tied = [
        ("signpost", "A", "10"),
        ("tt_dnn_device", "x", "10"),
        ("signpost", "B", "10"),
        ("signpost", "A", "5"),
    ]
    for rows in (REPEATED, HOST_TIME_REVERSED, tied):
        raw = _raw_csv(rows)

        chunked = resolve_signposts(StringIO(raw), tracing_mode, low_memory=True)

        assert chunked == resolve_signposts(StringIO(raw), tracing_mode)


# pandas sizes a chunk by row count from the table's width; 61 more columns make it 8,192
# rows, as a real capture's hundred-odd columns do, so these rows span two chunks.
FILLER_COLUMNS = 61
ROWS_PER_CHUNK = 8_192
CHUNKED_ROW_COUNT = 12_000


# Every column the read answers from typed apart at once.
ALL_ODD = {"odd_host_time": "oops", "odd_device_id": "host", "numeric_names": True}


def _wide_csv(odd_host_time=None, odd_device_id=None, numeric_names=False):
    """Eight devices' rows, with an odd value past the first chunk if asked for, or
    only numeric names there: one blank, and the end signpost named by its row."""
    filler = "," * FILLER_COLUMNS
    header = "OP TYPE,OP CODE,HOST START TS,DEVICE ID" + "".join(
        f",F{index}" for index in range(FILLER_COLUMNS)
    )
    lines = [header]
    for index in range(CHUNKED_ROW_COUNT):
        op_type, op_code, host_start = "tt_dnn_device", "x", str(index)
        device_id = str(index % 8)
        if numeric_names and index >= ROWS_PER_CHUNK:
            op_code = "" if index == ROWS_PER_CHUNK else str(index)
        if index == 10:
            op_type, op_code = "signpost", "START"
        elif index == CHUNKED_ROW_COUNT - 10:
            op_type, op_code = "signpost", str(index) if numeric_names else "END"
        if odd_host_time is not None and index == CHUNKED_ROW_COUNT - 100:
            host_start = odd_host_time
        if odd_device_id is not None and index == CHUNKED_ROW_COUNT - 50:
            device_id = odd_device_id
        lines.append(f"{op_type},{op_code},{host_start},{device_id}{filler}")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    "odd, names, device_count",
    [
        ({}, {"START", "END"}, 8),
        ({"odd_host_time": "oops"}, {"START", "END"}, 8),
        # The whole-file parse keeps the column as text: "0" to "7", and "host",
        # which tt-perf-report does not read as a device, so neither does the count.
        # Not "N/A", which pandas reads as missing in every chunk alike.
        ({"odd_device_id": "host"}, {"START", "END"}, 8),
        # Text too, as the first chunk's "x" keeps it: the end is "11990", not 11990.0.
        ({"numeric_names": True}, {"START", "11990"}, 8),
        (ALL_ODD, {"START", "11990"}, 8),
    ],
)
def test_a_chunked_parse_types_each_column_as_the_whole_file_does(
    odd, names, device_count
):
    """A chunk holding one non-numeric host time typed the column apart from the
    rest, and sorting the mix raised `TypeError` where the whole-file parse sorts;
    `nunique` counted one chunk's 1 and another's "1" apart; and a name the listing
    offers as "7" was checked as "7.0", so a range on it was refused."""
    raw = _wide_csv(**odd)

    chunked = resolve_signposts(StringIO(raw), low_memory=True)

    assert chunked == resolve_signposts(StringIO(raw))
    assert set(chunked.positions_by_name) == names
    assert chunked.device_count == device_count


@pytest.mark.parametrize(
    "odd, column",
    [
        ({"odd_host_time": "oops"}, "HOST START TS"),
        ({"odd_device_id": "host"}, "DEVICE ID"),
        ({"numeric_names": True}, "OP CODE"),
    ],
)
def test_the_wide_csv_spans_chunks_that_type_its_odd_column_apart(odd, column):
    """The premise of the tests around it, which would pass without reaching the
    re-read if pandas sized its chunks differently."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", pd.errors.DtypeWarning)
        rows = pd.read_csv(StringIO(_wide_csv(**odd)), low_memory=True)

    assert pd.api.types.infer_dtype(rows[column], skipna=True).startswith("mixed")


@pytest.mark.parametrize(
    "odd, read_again",
    [
        ({}, []),
        ({"odd_host_time": "oops"}, ["HOST START TS"]),
        ({"odd_device_id": "host"}, ["DEVICE ID"]),
        ({"numeric_names": True}, ["OP CODE"]),
        (ALL_ODD, ["OP CODE", "HOST START TS", "DEVICE ID"]),
    ],
)
def test_only_the_columns_typed_apart_are_read_again_in_one_chunked_pass(
    odd, read_again
):
    """A whole-file re-read brought back the peak `low_memory` is there to avoid, and
    a pass per column made three of them."""
    raw = _wide_csv(**odd)
    header = raw.split("\n", 1)[0].split(",")

    with mock.patch.object(pd, "read_csv", wraps=pd.read_csv) as read:
        resolve_signposts(StringIO(raw), low_memory=True)

    first, *again = read.call_args_list
    assert first.kwargs["low_memory"] is True
    assert len(again) == (1 if read_again else 0)
    for call in again:
        assert call.kwargs["low_memory"] is True
        assert call.kwargs["dtype"] is str
        assert [name for name in header if call.kwargs["usecols"](name)] == read_again


class TestSignpostListing:
    """The `signposts` list is what the app's range picker offers.

    The picker offers as an end only the entries after the chosen start, so the list
    must order names the way a bound resolves them -- or the app builds a range the
    route refuses.
    """

    @pytest.mark.parametrize(
        "rows, tracing_mode",
        [
            (REPEATED, False),
            (HOST_TIME_REVERSED, False),
            (HOST_TIME_REVERSED, True),
        ],
    )
    def test_every_range_the_picker_offers_is_accepted(self, rows, tracing_mode):
        resolved = _resolved(rows, tracing_mode)
        names = [entry["op_code"] for entry in resolved.listing()]

        for index, start in enumerate(names):
            for end in names[index + 1 :]:
                check_signpost_range(resolved, start, end)
            for end in names[:index]:
                with pytest.raises(InvalidSignpostRange, match="before start"):
                    check_signpost_range(resolved, start, end)

    def test_an_entry_is_the_row_a_bound_resolves_to(self):
        # By host time A's earliest row is position 4 (id 6), after B at id 4.
        assert _resolved(HOST_TIME_REVERSED).listing() == [
            {"id": 4, "op_code": "B"},
            {"id": 6, "op_code": "A"},
        ]
        assert _resolved(HOST_TIME_REVERSED, tracing_mode=True).listing() == [
            {"id": 2, "op_code": "A"},
            {"id": 4, "op_code": "B"},
        ]


def _write_capture(app, tmp_path, rows, instance_id) -> str:
    write_ops_perf(tmp_path / instance_id, rows)
    return _mounted(app, tmp_path / instance_id, instance_id)


def _write_unreadable_capture(app, tmp_path, instance_id) -> str:
    write_unterminated_ops_perf(tmp_path / instance_id)
    return _mounted(app, tmp_path / instance_id, instance_id)


def _mounted(app, performance_path, instance_id) -> str:
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id=instance_id,
                active_report={},
                performance_path=str(performance_path),
            )
        )
        db.session.commit()

    return instance_id


@pytest.fixture
def unsignposted_instance(app, tmp_path):
    """The smoke capture as it is: no signposts at all."""
    return _write_capture(app, tmp_path, smoke_rows(), "pytest-signpost-none")


@pytest.fixture
def signposted_instance(app, tmp_path):
    """The smoke capture with two signposts bounding `SIGNPOSTED_WINDOW_IDS`."""
    return _write_capture(app, tmp_path, signposted_rows(), "pytest-signpost-range")


@pytest.fixture
def host_time_reversed_instance(app, tmp_path):
    """See `host_time_reversed_rows`: the two tracing modes resolve its bounds apart."""
    return _write_capture(
        app, tmp_path, host_time_reversed_rows(), "pytest-signpost-host-time"
    )


class TestReportRoute:
    def _get(self, client, instance_id, **signposts):
        return client.get(
            REPORT_ENDPOINT,
            query_string={
                "instanceId": instance_id,
                "hide_host_ops": "false",
                **signposts,
            },
        )

    def test_a_valid_range_narrows_the_report(self, client, signposted_instance):
        whole = self._get(client, signposted_instance)
        ranged = self._get(
            client,
            signposted_instance,
            start_signpost="PERF_START",
            end_signpost="PERF_END",
        )

        assert whole.status_code == ranged.status_code == HTTPStatus.OK
        ranged_ids = {int(row["id"]) for row in ranged.get_json()["report"]}
        whole_ids = {int(row["id"]) for row in whole.get_json()["report"]}
        window = set(SIGNPOSTED_WINDOW_IDS)
        # Every row the whole report holds between the boundaries, and no other:
        # a window one row short or long at either end changes the set.
        assert ranged_ids == whole_ids & window
        assert ranged_ids
        assert whole_ids - window

    @pytest.mark.parametrize(
        "signposts, message",
        [
            ({"start_signpost": "PERF_STRAT"}, "no signpost named 'PERF_STRAT'"),
            ({"end_signpost": "PERF_ED"}, "no signpost named 'PERF_ED'"),
            (
                {"start_signpost": "PERF_START", "end_signpost": "PERF_ED"},
                "no signpost named 'PERF_ED'",
            ),
            (
                {"start_signpost": "PERF_END", "end_signpost": "PERF_START"},
                "before start signpost",
            ),
            (
                {"start_signpost": "PERF_START", "end_signpost": "PERF_START"},
                "occurs once",
            ),
        ],
    )
    def test_a_range_it_cannot_honour_is_a_bad_request(
        self, client, signposted_instance, signposts, message
    ):
        with mock.patch(
            "ttnn_visualizer.csv_queries.perf_report.generate_perf_report"
        ) as generate:
            response = self._get(client, signposted_instance, **signposts)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert message in response.get_json()["error"]
        generate.assert_not_called()

    def test_tracing_mode_decides_which_occurrence_bounds_the_range(
        self, client, host_time_reversed_instance
    ):
        """The route hands tracing mode to the check, as it does to tt-perf-report."""
        sorted_by_host_time = self._get(
            client,
            host_time_reversed_instance,
            start_signpost="PERF_START",
            end_signpost="PERF_END",
            tracing_mode="false",
        )
        unsorted = self._get(
            client,
            host_time_reversed_instance,
            start_signpost="PERF_START",
            end_signpost="PERF_END",
            tracing_mode="true",
        )

        assert sorted_by_host_time.status_code == HTTPStatus.BAD_REQUEST
        assert "by host start time" in sorted_by_host_time.get_json()["error"]
        assert unsorted.status_code == HTTPStatus.OK
        ranged_ids = {int(row["id"]) for row in unsorted.get_json()["report"]}
        assert ranged_ids
        assert ranged_ids <= set(SIGNPOSTED_WINDOW_IDS)

    def test_the_listed_signposts_are_the_rows_a_bound_resolves_to(
        self, client, host_time_reversed_instance
    ):
        response = self._get(client, host_time_reversed_instance)

        assert response.status_code == HTTPStatus.OK
        assert response.get_json()["signposts"] == [
            {"id": 15, "op_code": "PERF_END"},
            {"id": 17, "op_code": "PERF_START"},
        ]

    @pytest.mark.parametrize(
        "signposts", [{}, {"start_signpost": "A"}], ids=["no range", "a range"]
    )
    def test_a_capture_the_signpost_read_cannot_parse_is_unprocessable(
        self, app, client, tmp_path, signposts
    ):
        """A CSV pandas cannot tokenise is the caller's data: a 422, not a 500."""
        instance_id = _write_unreadable_capture(
            app, tmp_path, "pytest-signpost-unterminated"
        )

        with mock.patch(
            "ttnn_visualizer.csv_queries.perf_report.generate_perf_report"
        ) as generate:
            response = self._get(client, instance_id, **signposts)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "could not read the report's signposts" in response.get_json()["error"]
        generate.assert_not_called()

    def test_tt_perf_report_answers_a_range_only_host_time_order_accepts(
        self, client, host_time_reversed_instance
    ):
        """Pins the premise of the check against the library, not a copy of its sort.

        By host time PERF_START resolves to position 15, after PERF_END at 13, so
        PERF_END..PERF_START holds position 14 (id 16). In file order PERF_START is 4,
        before PERF_END, so tracing mode refuses it. If tt-perf-report stopped sorting
        before it filters, the accepted range would come back without that row.
        """
        signposts = {"start_signpost": "PERF_END", "end_signpost": "PERF_START"}

        sorted_by_host_time = self._get(
            client,
            host_time_reversed_instance,
            tracing_mode="false",
            merge_devices="false",
            **signposts,
        )
        unsorted = self._get(
            client, host_time_reversed_instance, tracing_mode="true", **signposts
        )

        assert sorted_by_host_time.status_code == HTTPStatus.OK
        report = sorted_by_host_time.get_json()["report"]
        assert [int(row["id"]) for row in report] == [16]
        assert unsorted.status_code == HTTPStatus.BAD_REQUEST
        assert "before start signpost" in unsorted.get_json()["error"]

    def test_a_range_on_a_report_without_signposts_is_the_whole_report_flagged(
        self, client, unsignposted_instance
    ):
        """Answered whole, as tt-perf-report answers it, and flagged as not narrowed."""
        whole = self._get(client, unsignposted_instance)
        ranged = self._get(
            client,
            unsignposted_instance,
            start_signpost="PERF_DECODE",
            end_signpost="PERF_DECODE_END",
        )

        assert whole.status_code == ranged.status_code == HTTPStatus.OK
        assert [row["id"] for row in ranged.get_json()["report"]] == [
            row["id"] for row in whole.get_json()["report"]
        ]
        assert ranged.get_json()["signpost_range_ignored"] is True
        assert whole.get_json()["signpost_range_ignored"] is False

    def test_a_narrowed_report_is_not_flagged(self, client, signposted_instance):
        ranged = self._get(
            client,
            signposted_instance,
            start_signpost="PERF_START",
            end_signpost="PERF_END",
        )

        assert ranged.status_code == HTTPStatus.OK
        assert ranged.get_json()["signpost_range_ignored"] is False

    @pytest.mark.parametrize(
        "signposts",
        [
            {"start_signpost": "PERF_STRAT"},
            {"end_signpost": "PERF_ED"},
            {"start_signpost": "PERF_START", "end_signpost": "PERF_ED"},
        ],
    )
    def test_an_unknown_name_is_refused_before_any_build_starts(
        self, client, signposted_instance, signposts
    ):
        """A build refused later still held the worker's build slot. #2620"""
        with mock.patch("ttnn_visualizer.csv_queries.report_frame") as report_frame:
            response = self._get(client, signposted_instance, **signposts)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "no signpost named" in response.get_json()["error"]
        report_frame.assert_not_called()

    def test_ranges_on_a_report_without_signposts_share_one_entry(
        self, app, client, unsignposted_instance
    ):
        """Its names are all ignored, so each new one stored the same report again."""
        ranges = [
            {"start_signpost": "x0"},
            {"start_signpost": "x1"},
            {"start_signpost": "x2", "end_signpost": "y2"},
            {"end_signpost": "y3"},
        ]
        with mock.patch(
            "ttnn_visualizer.csv_queries.build_report_json",
            wraps=csv_queries.build_report_json,
        ) as build:
            whole = self._get(client, unsignposted_instance)
            ranged = [
                self._get(client, unsignposted_instance, **signposts)
                for signposts in ranges
            ]

        whole_ids = [row["id"] for row in whole.get_json()["report"]]
        for response in ranged:
            assert response.status_code == HTTPStatus.OK
            assert response.get_json()["signpost_range_ignored"] is True
            assert [row["id"] for row in response.get_json()["report"]] == whole_ids
        # The whole report's, and the one every range shares: their flags differ.
        assert build.call_count == 2
        cache_directory = performance_report_cache_directory(app.config)
        assert len(list(cache_directory.glob(f"*{ENTRY_SUFFIX}"))) == 2

    def test_a_copy_of_one_ignored_range_is_current_for_another(
        self, client, unsignposted_instance
    ):
        """What a client revalidates by is the key the shared entry is stored under."""
        first = self._get(client, unsignposted_instance, start_signpost="x0")

        response = client.get(
            REPORT_ENDPOINT,
            query_string={
                "instanceId": unsignposted_instance,
                "hide_host_ops": "false",
                "start_signpost": "x1",
            },
            headers={"If-None-Match": first.headers["ETag"]},
        )

        assert response.status_code == HTTPStatus.NOT_MODIFIED

    def test_a_csvs_signposts_are_read_once_and_in_chunks(
        self, client, signposted_instance
    ):
        """In chunks, as the worker reads them: a whole-file parse grows it by about
        four times the CSV."""
        with mock.patch(
            "ttnn_visualizer.csv_queries.read_signposts",
            wraps=csv_queries.read_signposts,
        ) as read:
            for name in ("PERF_STRAT", "PERF_STRAT", "PERF_ED"):
                response = self._get(client, signposted_instance, start_signpost=name)
                assert response.status_code == HTTPStatus.BAD_REQUEST

        assert read.call_count == 1
        assert read.call_args.kwargs["low_memory"] is True

    def test_a_rewritten_csv_has_its_signposts_read_again(self, app, client, tmp_path):
        instance_id = _write_capture(
            app, tmp_path, smoke_rows(), "pytest-signpost-rewritten"
        )
        signposts = {"start_signpost": "PERF_START", "end_signpost": "PERF_END"}
        before = self._get(client, instance_id, **signposts)

        write_ops_perf(tmp_path / instance_id, signposted_rows())
        after = self._get(client, instance_id, **signposts)

        assert before.get_json()["signpost_range_ignored"] is True
        assert after.status_code == HTTPStatus.OK
        assert after.get_json()["signpost_range_ignored"] is False

    def test_a_capture_that_cannot_be_read_is_read_once(self, app, client, tmp_path):
        """Its failure is kept as its signposts would be, so a range costs no read."""
        instance_id = _write_unreadable_capture(app, tmp_path, "pytest-signpost-bad")

        with mock.patch(
            "ttnn_visualizer.csv_queries.read_signposts",
            wraps=csv_queries.read_signposts,
        ) as read:
            responses = [
                self._get(client, instance_id, start_signpost=name)
                for name in ("A", "B")
            ]

        assert [response.status_code for response in responses] == [
            HTTPStatus.UNPROCESSABLE_ENTITY
        ] * 2
        assert read.call_count == 1

    def test_a_valid_range_and_an_unknown_name_share_one_read(
        self, client, signposted_instance
    ):
        with mock.patch(
            "ttnn_visualizer.csv_queries.read_signposts",
            wraps=csv_queries.read_signposts,
        ) as read:
            honoured = self._get(
                client,
                signposted_instance,
                start_signpost="PERF_START",
                end_signpost="PERF_END",
            )
            refused = self._get(client, signposted_instance, start_signpost="PERF_ED")

        assert honoured.status_code == HTTPStatus.OK
        assert refused.status_code == HTTPStatus.BAD_REQUEST
        # The second is the build's own read, of the file it opened.
        assert [call.kwargs.get("low_memory") for call in read.call_args_list] == [
            True,
            None,
        ]

    def test_an_unknown_name_is_refused_whatever_copy_the_client_holds(
        self, client, signposted_instance
    ):
        whole = self._get(client, signposted_instance)

        response = client.get(
            REPORT_ENDPOINT,
            query_string={
                "instanceId": signposted_instance,
                "hide_host_ops": "false",
                "start_signpost": "PERF_STRAT",
            },
            headers={"If-None-Match": whole.headers["ETag"]},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_a_check_evicted_from_the_cache_costs_one_read_not_a_build(
        self, client, tmp_path, signposted_instance
    ):
        """What a copy's revalidation costs once enough other CSVs have been checked."""
        signposts = {"start_signpost": "PERF_START", "end_signpost": "PERF_END"}
        first = self._get(client, signposted_instance, **signposts)
        for index in range(MAX_CACHED_SIGNPOST_READS):
            other = write_ops_perf(tmp_path / f"other-{index}", smoke_rows())
            OpsPerformanceReportQueries._range_checked_options(
                FileSource.at(other), start_signpost="x"
            )

        with (
            mock.patch(
                "ttnn_visualizer.csv_queries.read_signposts",
                wraps=csv_queries.read_signposts,
            ) as read,
            mock.patch("ttnn_visualizer.csv_queries.report_frame") as report_frame,
        ):
            response = client.get(
                REPORT_ENDPOINT,
                query_string={
                    "instanceId": signposted_instance,
                    "hide_host_ops": "false",
                    **signposts,
                },
                headers={"If-None-Match": first.headers["ETag"]},
            )

        assert response.status_code == HTTPStatus.NOT_MODIFIED
        assert read.call_count == 1
        report_frame.assert_not_called()

    def test_a_csv_too_many_names_to_keep_leaves_its_range_to_the_build(
        self, app, client, tmp_path
    ):
        """No refusal of its own, so a capture with more names is answered as before
        (#2695 tracks refusing it first)."""
        rows = smoke_rows()
        named = [
            signpost(f"S{index}", rows[0])
            for index in range(MAX_CHECKED_SIGNPOST_NAMES + 1)
        ]
        instance_id = _write_capture(
            app, tmp_path, named + rows, "pytest-signpost-many"
        )

        with mock.patch(
            "ttnn_visualizer.csv_queries.report_frame",
            wraps=csv_queries.report_frame,
        ) as report_frame:
            response = self._get(client, instance_id, start_signpost="NO_SUCH")

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "no signpost named 'NO_SUCH'" in response.get_json()["error"]
        report_frame.assert_called_once()


class TestRangeCheckedOptions:
    """What a report is keyed and built with, for a range on a CSV the worker reads."""

    def test_a_range_the_csv_honours_keeps_the_callers_names(self, tmp_path):
        source = FileSource.at(write_ops_perf(tmp_path, signposted_rows()))

        options = OpsPerformanceReportQueries._range_checked_options(
            source, start_signpost="PERF_START", end_signpost="PERF_END"
        )

        assert (options.start_signpost, options.end_signpost) == (
            "PERF_START",
            "PERF_END",
        )

    def test_any_range_on_a_csv_without_signposts_is_the_stand_in(self, tmp_path):
        source = FileSource.at(write_ops_perf(tmp_path, smoke_rows()))

        options = OpsPerformanceReportQueries._range_checked_options(
            source, start_signpost="x0", end_signpost="y0"
        )

        assert (options.start_signpost, options.end_signpost) == IGNORED_SIGNPOST_RANGE

    def test_a_csv_rewritten_before_its_read_is_refused_and_not_kept(self, tmp_path):
        """Not even parsed: its names would be kept under the file's old identity."""
        path = write_ops_perf(tmp_path, signposted_rows())
        before = FileSource.at(path)
        write_ops_perf(tmp_path, smoke_rows())

        with (
            mock.patch("ttnn_visualizer.csv_queries.read_signposts") as read,
            pytest.raises(PerformanceSourceChanged),
        ):
            OpsPerformanceReportQueries._range_checked_options(
                before, start_signpost="PERF_START"
            )

        read.assert_not_called()
        assert csv_queries._read_signposts_once.cache_info().currsize == 0

    def test_a_csv_rewritten_during_its_read_is_refused_and_not_kept(self, tmp_path):
        """In place, as `write_ops_perf` rewrites it: the names may mix two captures."""
        path = write_ops_perf(tmp_path, signposted_rows())
        source = FileSource.at(path)
        read_signposts = csv_queries.read_signposts

        def _rewritten_mid_read(*args, **kwargs):
            signposts = read_signposts(*args, **kwargs)
            write_ops_perf(tmp_path, smoke_rows())
            return signposts

        with mock.patch(
            "ttnn_visualizer.csv_queries.read_signposts", _rewritten_mid_read
        ):
            with pytest.raises(PerformanceSourceChanged):
                OpsPerformanceReportQueries._range_checked_options(
                    source, start_signpost="PERF_START"
                )

        assert csv_queries._read_signposts_once.cache_info().currsize == 0


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"error": "could not read the report's signposts: EOF inside string"},
        {"positions_by_name": {}, "sorted_by_host_time": False},
    ],
    ids=["too many names", "unreadable", "no signposts"],
)
def test_a_report_asked_for_whole_is_built_whole_whatever_its_signposts(record):
    """As a build's child checks one: an unreadable CSV's build says why itself."""
    options = OpsPerformanceReportQueries._report_options()

    assert range_checked_against(record, options) is options


def test_the_key_a_child_may_move_a_range_to_is_the_one_its_check_gives(tmp_path):
    """A worker takes a child's report under `ignored_range_key` besides the key it
    asked for, so that must be the key the child's own check moves a range to."""
    source = FileSource.at(write_ops_perf(tmp_path, smoke_rows()))
    ranged = OpsPerformanceReportQueries._report_options(start_signpost="x0")
    no_signposts = {"positions_by_name": {}, "sorted_by_host_time": True}

    moved = range_checked_against(no_signposts, ranged)

    assert ignored_range_key(source, ranged) == entry_key(source, moved)
    assert (
        ignored_range_key(source, OpsPerformanceReportQueries._report_options()) is None
    )


class TestSignpostsRecord:
    """What a range is checked against, kept per CSV: bounded whatever the CSV holds."""

    def _record(self, tmp_path, rows):
        path = tmp_path / "ops_perf_results.csv"
        path.write_text(_raw_csv(rows))
        return signposts_record(FileSource.at(path), tracing_mode=False)

    def test_each_name_keeps_its_first_two_positions(self, tmp_path):
        """All a range needs: a name's second is the end when it names both bounds."""
        record = self._record(tmp_path, REPEATED + [("signpost", "A")])

        assert record == {
            "positions_by_name": {"A": [0, 4], "B": [2, 6]},
            "sorted_by_host_time": False,
        }

    @pytest.mark.parametrize(
        "names",
        [
            [f"S{index}" for index in range(MAX_CHECKED_SIGNPOST_NAMES + 1)],
            [
                "S" * (MAX_CHECKED_SIGNPOST_NAME_CHARS // 2 + 1),
                "T" * (MAX_CHECKED_SIGNPOST_NAME_CHARS // 2),
            ],
        ],
        ids=["too many names", "too many characters"],
    )
    def test_a_csv_past_either_limit_keeps_nothing_to_check(self, tmp_path, names):
        record = self._record(tmp_path, [("signpost", name) for name in names])

        assert record == {}

    def test_a_csv_at_both_limits_is_kept(self, tmp_path):
        names = [f"S{index}" for index in range(MAX_CHECKED_SIGNPOST_NAMES)]
        names[0] += "x" * (MAX_CHECKED_SIGNPOST_NAME_CHARS - sum(map(len, names)))

        record = self._record(tmp_path, [("signpost", name) for name in names])

        assert list(record["positions_by_name"]) == names

    @pytest.fixture(params=["host", "cp1252"])
    def each_locale(self, request):
        """The host's locale, then cp1252's, where a read in the locale's encoding
        loses the first column of a marked CSV."""
        if request.param == "cp1252":
            request.getfixturevalue("cp1252_locale")

    @pytest.mark.parametrize("start", MARKED_STARTS)
    def test_a_byte_order_mark_reads_as_its_unmarked_copy(
        self, tmp_path, start, each_locale
    ):
        """Read past as the build reads past it, so a range on a CSV re-saved as
        Excel's "CSV UTF-8" is checked against its names. #2473"""
        plain = write_ops_perf(tmp_path / "plain", signposted_rows())
        marked = write_marked_copy(plain, tmp_path / "marked", start)

        plain_record, marked_record = (
            signposts_record(FileSource.at(path), tracing_mode=False)
            for path in (plain, marked)
        )

        assert marked_record == plain_record
        assert plain_record["positions_by_name"] == {
            "PERF_START": [SIGNPOST_START_POSITION],
            "PERF_END": [SIGNPOST_END_POSITION],
        }

    @pytest.mark.parametrize("text", CP1252_MISREADS)
    def test_a_cp1252_locale_reads_its_names_as_utf_8(
        self, tmp_path, text, cp1252_locale
    ):
        """Decoded as the build decodes it: in cp1252, a name holding `µ` would be
        refused as unknown, and a CSV holding `”` answered as unreadable. #2473"""
        rows = signposted_rows()
        rows[SIGNPOST_START_POSITION]["OP CODE"] = f"PERF_START {text}"
        path = write_ops_perf(tmp_path, rows)

        record = signposts_record(FileSource.at(path), tracing_mode=False)

        assert record == {
            "positions_by_name": {
                f"PERF_START {text}": [SIGNPOST_START_POSITION],
                "PERF_END": [SIGNPOST_END_POSITION],
            },
            "sorted_by_host_time": True,
        }
