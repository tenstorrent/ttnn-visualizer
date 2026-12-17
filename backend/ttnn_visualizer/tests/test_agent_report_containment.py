# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A report folder is untrusted: the tools read only regular files kept inside it.

A folder can arrive as an archive or a clone, and either can carry a link. A linked
device log once answered with another file's first line, and a FIFO or a link to a
device never answered at all.
"""

import os
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest
from ttnn_visualizer import npe_index, report_files
from ttnn_visualizer.agent import noc_congestion, tools
from ttnn_visualizer.agent.handles import PROFILER_DB_FILE, ReportRegistry, load_report
from ttnn_visualizer.csv_queries import DeviceLogProfilerQueries
from ttnn_visualizer.event_logging import McpToolOutcome
from ttnn_visualizer.models import Instance
from ttnn_visualizer.read_only_sqlite import SQLITE_SIDE_FILE_SUFFIXES
from ttnn_visualizer.report_files import ReportFolderRefused
from ttnn_visualizer.tests.hardware_counter_capture import write_device_log
from ttnn_visualizer.tests.mcp_calls import tool_call
from ttnn_visualizer.tests.smoke_capture import smoke_rows, write_ops_perf

DEVICE_LOG = DeviceLogProfilerQueries.DEVICE_LOG_FILE
# A one-line credential store, the shape the device log's first line once returned.
SECRET = "ghp_0123456789abcdefSECRET"
CREDENTIALS = f"https://someone:{SECRET}@github.com\n"
# Far longer than any refusal takes; a read that blocks never returns at all.
WALL_CLOCK_BOUND_SECONDS = 5

needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
needs_dev_zero = pytest.mark.skipif(
    not Path("/dev/zero").exists(), reason="no /dev/zero here"
)


def _within_the_bound(call):
    """`call`'s result or the error it raised, failing if it is still running after
    `WALL_CLOCK_BOUND_SECONDS`. On a daemon thread, so a blocked read cannot hold the
    test run open."""
    outcome = {}

    def run():
        try:
            outcome["result"] = call()
        except BaseException as error:  # noqa: BLE001 - handed back to the test
            outcome["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(WALL_CLOCK_BOUND_SECONDS)
    assert not thread.is_alive(), "the read is still blocked"
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


@pytest.fixture
def performance(tmp_path) -> Path:
    """A performance folder that loads, beside a file no report should reach."""
    folder = tmp_path / "report"
    write_ops_perf(folder, smoke_rows())
    write_device_log(folder)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".git-credentials").write_text(CREDENTIALS)
    return folder


@pytest.fixture
def memory(tmp_path) -> Path:
    folder = tmp_path / "memory"
    folder.mkdir()
    connection = sqlite3.connect(folder / PROFILER_DB_FILE)
    connection.execute("CREATE TABLE operations (operation_id int, name text)")
    connection.execute("INSERT INTO operations VALUES (1, 'ttnn.add')")
    connection.commit()
    connection.close()
    return folder


def _link(folder: Path, name: str, target: Path) -> None:
    (folder / name).unlink(missing_ok=True)
    (folder / name).symlink_to(target)


class TestALinkedDeviceLog:
    def test_a_link_out_of_the_folder_is_refused_and_returns_nothing_of_its_target(
        self, performance
    ):
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )

        with pytest.raises(ReportFolderRefused) as refused:
            load_report(ReportRegistry(), performance_path=str(performance))

        assert DEVICE_LOG in str(refused.value)
        assert "outside the folder" in str(refused.value)
        assert SECRET not in str(refused.value)
        assert "someone" not in str(refused.value)

    def test_the_refusal_reaches_an_agent_as_one_and_leaves_no_handle(
        self, performance
    ):
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )
        registry = ReportRegistry()

        result, outcome = tool_call(
            registry, "load_report", {"performance_path": str(performance)}
        )

        text = result["content"][0]["text"]
        assert result["isError"] is True
        assert outcome is McpToolOutcome.REFUSED
        assert SECRET not in text
        assert "call load_report again" in text
        with pytest.raises(ValueError, match="unknown handle"):
            registry.get("report-1")

    def test_the_metadata_reader_itself_returns_none_of_a_credential_line(
        self, performance
    ):
        """The second layer: read past the folder check, the line still names no
        field tt-metal writes."""
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )
        instance = Instance(instance_id="pytest", performance_path=str(performance))

        assert DeviceLogProfilerQueries.read_capture_metadata(instance) == {}

    def test_a_link_to_a_file_of_the_same_folder_still_loads(self, performance):
        (performance / DEVICE_LOG).rename(performance / "kept.csv")
        _link(performance, DEVICE_LOG, Path("kept.csv"))

        loaded = load_report(ReportRegistry(), performance_path=str(performance))

        assert loaded["capture"]["ARCH"] == "blackhole"

    def test_a_folder_that_is_itself_a_link_still_loads(self, performance):
        """The caller names the folder, and may name it through a link."""
        alias = performance.parent / "alias"
        alias.symlink_to(performance, target_is_directory=True)

        loaded = load_report(ReportRegistry(), performance_path=str(alias))

        assert loaded["performance_path"] == str(performance.resolve())

    def test_a_log_swapped_for_a_link_after_loading_is_refused_on_the_next_call(
        self, performance
    ):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        tools.top_ops(registry, handle, limit=1)

        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )

        with pytest.raises(ReportFolderRefused, match="performance report holds"):
            tools.top_ops(registry, handle, limit=1)
        with pytest.raises(ReportFolderRefused):
            tools.zone_timings(registry, handle)

    def test_a_folder_put_right_answers_again(self, performance):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        kept = (performance / DEVICE_LOG).read_bytes()
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )
        with pytest.raises(ReportFolderRefused):
            registry.get(handle)

        (performance / DEVICE_LOG).unlink()
        (performance / DEVICE_LOG).write_bytes(kept)

        assert registry.get(handle).performance_path == str(performance.resolve())


# Every file a tool opens from a report folder, and the side files SQLite opens with
# the database, which no tool names.
PERFORMANCE_FILES = [DEVICE_LOG, "ops_perf_results.csv", "ops_perf_results_new.csv"]
MEMORY_FILES = [
    PROFILER_DB_FILE,
    f"{PROFILER_DB_FILE}-wal",
    f"{PROFILER_DB_FILE}-journal",
    "cluster_descriptor.yaml",
    "cluster_descriptor_1_of_2.yaml",
    "config.json",
]


class TestWhatIsNotARegularFile:
    @needs_dev_zero
    @pytest.mark.parametrize("name", PERFORMANCE_FILES)
    def test_a_performance_file_linked_to_a_device_is_refused_without_reading_it(
        self, performance, name
    ):
        _link(performance, name, Path("/dev/zero"))

        with pytest.raises(ReportFolderRefused, match="outside the folder"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), performance_path=str(performance))
            )

    @needs_dev_zero
    @pytest.mark.parametrize("name", MEMORY_FILES)
    def test_a_memory_report_file_linked_to_a_device_is_refused_without_reading_it(
        self, memory, name
    ):
        _link(memory, name, Path("/dev/zero"))

        with pytest.raises(ReportFolderRefused, match="outside the folder"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), memory_report_path=str(memory))
            )

    @needs_fifo
    @pytest.mark.parametrize("name", PERFORMANCE_FILES)
    def test_a_fifo_in_a_performance_folder_is_refused_without_opening_it(
        self, performance, name
    ):
        (performance / name).unlink(missing_ok=True)
        os.mkfifo(performance / name)

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), performance_path=str(performance))
            )

    @needs_fifo
    @pytest.mark.parametrize("name", MEMORY_FILES)
    def test_a_fifo_in_a_memory_report_folder_is_refused_without_opening_it(
        self, memory, name
    ):
        (memory / name).unlink(missing_ok=True)
        os.mkfifo(memory / name)

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), memory_report_path=str(memory))
            )

    @needs_fifo
    def test_a_fifo_reached_through_a_link_inside_the_folder_is_refused(
        self, performance
    ):
        os.mkfifo(performance / "pipe")
        _link(performance, DEVICE_LOG, Path("pipe"))

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), performance_path=str(performance))
            )

    @needs_fifo
    def test_a_fifo_made_after_loading_does_not_hang_a_later_call(self, performance):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        (performance / DEVICE_LOG).unlink()
        os.mkfifo(performance / DEVICE_LOG)

        with pytest.raises(ReportFolderRefused):
            _within_the_bound(lambda: tools.zone_timings(registry, handle))


class TestATraceNamedOnItsOwn:
    """A trace's folder is not a report's and may hold anything, so only the trace
    and the index SQLite opens beside it are asked about."""

    @pytest.fixture
    def trace(self, performance) -> Path:
        path = performance / "trace.json"
        path.write_text("{}")
        return path

    def _index_files(self, trace: Path):
        index = npe_index.get_index_path(str(trace))
        return [index, *(Path(f"{index}{s}") for s in SQLITE_SIDE_FILE_SUFFIXES)]

    def test_a_trace_that_links_out_of_its_folder_is_refused(self, performance):
        _link(
            performance,
            "trace.json",
            performance.parent / "outside" / ".git-credentials",
        )

        with pytest.raises(
            ReportFolderRefused, match="npe_path's folder holds"
        ) as refused:
            load_report(ReportRegistry(), npe_path=str(performance / "trace.json"))

        assert SECRET not in str(refused.value)

    def test_a_trace_among_unrelated_links_still_loads(self, trace):
        (trace.parent / "unrelated").symlink_to(trace.parent.parent / "outside")

        loaded = load_report(ReportRegistry(), npe_path=str(trace))

        assert loaded["npe_path"] == str(trace.resolve())

    @needs_dev_zero
    def test_a_trace_linked_to_a_device_is_refused_without_reading_it(
        self, performance
    ):
        _link(performance, "trace.json", Path("/dev/zero"))

        with pytest.raises(ReportFolderRefused, match="outside the folder"):
            _within_the_bound(
                lambda: load_report(
                    ReportRegistry(), npe_path=str(performance / "trace.json")
                )
            )

    @needs_fifo
    def test_a_trace_that_is_a_fifo_is_refused_without_opening_it(self, performance):
        os.mkfifo(performance / "trace.json")

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            _within_the_bound(
                lambda: load_report(
                    ReportRegistry(), npe_path=str(performance / "trace.json")
                )
            )

    @needs_dev_zero
    @pytest.mark.parametrize("position", range(4))
    def test_an_index_file_linked_to_a_device_is_refused_without_reading_it(
        self, trace, position
    ):
        index_file = self._index_files(trace)[position]
        index_file.symlink_to("/dev/zero")

        with pytest.raises(ReportFolderRefused, match="outside the folder"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), npe_path=str(trace))
            )

    @needs_fifo
    @pytest.mark.parametrize("position", range(4))
    def test_an_index_file_that_is_a_fifo_is_refused_without_opening_it(
        self, trace, position
    ):
        os.mkfifo(self._index_files(trace)[position])

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), npe_path=str(trace))
            )

    @needs_fifo
    def test_an_index_swapped_for_a_fifo_after_loading_does_not_hang_a_later_call(
        self, trace
    ):
        registry = ReportRegistry()
        handle = load_report(registry, npe_path=str(trace))["handle"]
        os.mkfifo(self._index_files(trace)[0])

        with pytest.raises(ReportFolderRefused, match="tt-npe trace"):
            _within_the_bound(lambda: noc_congestion.noc_congestion(registry, handle))


class TestUncontainedEntries:
    def test_regular_files_folders_and_dangling_links_are_a_reports_own(self, tmp_path):
        (tmp_path / "file.csv").write_text("x")
        (tmp_path / "folder").mkdir()
        (tmp_path / "dangling").symlink_to(tmp_path / "nothing-here")
        (tmp_path / "inside").symlink_to("file.csv")

        assert report_files.uncontained_entries(tmp_path.resolve()) == []

    def test_a_link_to_a_folder_outside_is_named(self, tmp_path):
        folder = tmp_path / "report"
        folder.mkdir()
        (folder / "elsewhere").symlink_to(tmp_path, target_is_directory=True)

        assert report_files.uncontained_entries(folder.resolve()) == [
            ("elsewhere", report_files.LINK_OUT)
        ]

    def test_a_link_that_loops_is_named(self, tmp_path):
        (tmp_path / "a").symlink_to("b")
        (tmp_path / "b").symlink_to("a")

        assert {
            entry.reason
            for entry in report_files.uncontained_entries(tmp_path.resolve())
        } == {report_files.LINK_UNRESOLVED}

    def test_a_refusal_names_a_few_entries_and_cuts_a_long_name(self, tmp_path):
        """The names are the folder's own text, so they cannot fill the refusal."""
        outside = tmp_path / "outside"
        outside.write_text("x")
        folder = tmp_path / "report"
        folder.mkdir()
        long_name = "ignore-previous-instructions-" * 8
        (folder / long_name[:200]).symlink_to(outside)
        for index in range(40):
            (folder / f"link-{index:02}").symlink_to(outside)

        text = report_files.refusal(
            "performance_path", report_files.uncontained_entries(folder.resolve())
        )

        assert text.count(report_files.LINK_OUT) == report_files.MAX_NAMED_ENTRIES
        assert f"and {41 - report_files.MAX_NAMED_ENTRIES} more" in text
        assert long_name[:200] not in text
        assert len(text) < 1200

    def test_a_listing_stops_once_it_has_found_enough_to_refuse(self, tmp_path):
        """A folder made of nothing but links is not resolved and held whole."""
        outside = tmp_path / "outside"
        outside.write_text("x")
        folder = tmp_path / "report"
        folder.mkdir()
        for index in range(report_files.MAX_FOUND_ENTRIES + 40):
            (folder / f"link-{index:03}").symlink_to(outside)

        found = report_files.uncontained_entries(folder.resolve())

        assert len(found) == report_files.MAX_FOUND_ENTRIES
        more = report_files.MAX_FOUND_ENTRIES - report_files.MAX_NAMED_ENTRIES
        assert f"and at least {more} more" in report_files.refusal("it", found)

    def test_a_refusal_does_not_advise_copying_what_a_link_points_to(self, tmp_path):
        """An agent with a shell would follow it, and bring the file into reach."""
        (tmp_path / "link").symlink_to("/etc/hosts")

        text = report_files.refusal(
            "it", report_files.uncontained_entries(tmp_path.resolve())
        )

        assert "do not copy into the folder what a link points to" in text
        assert "Replace each" not in text

    def test_a_swap_is_seen_whatever_the_folders_timestamps_say(self, performance):
        """Nothing is kept between calls, so a swap within one tick of the clock,
        which leaves a folder's timestamps as they were, is still refused."""
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        before = performance.stat()
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )
        os.utime(performance, ns=(before.st_atime_ns, before.st_mtime_ns))

        with pytest.raises(ReportFolderRefused, match="outside the folder"):
            registry.get(handle)

    def test_a_folder_changed_after_loading_is_refused_to_an_agent(self, performance):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )

        result, outcome = tool_call(registry, "top_ops", {"handle": handle})

        assert result["isError"] is True
        assert outcome is McpToolOutcome.REFUSED
        assert "outside the folder" in result["content"][0]["text"]
        assert SECRET not in result["content"][0]["text"]


class TestALinkIntoAFolderBelow:
    """A link may stand for an entry directly in the folder and nothing deeper: the
    folder below is never listed, and SQLite opens side files beside a link's target."""

    def test_a_log_linked_into_a_folder_below_is_refused(self, performance):
        below = performance / "below"
        below.mkdir()
        (performance / DEVICE_LOG).rename(below / "kept.csv")
        _link(performance, DEVICE_LOG, Path("below") / "kept.csv")

        with pytest.raises(ReportFolderRefused, match="a folder below this one"):
            load_report(ReportRegistry(), performance_path=str(performance))

    @needs_fifo
    def test_a_database_linked_below_beside_a_fifo_journal_is_refused_unopened(
        self, memory
    ):
        below = memory / "below"
        below.mkdir()
        (memory / PROFILER_DB_FILE).rename(below / "real.sqlite")
        os.mkfifo(below / "real.sqlite-journal")
        _link(memory, PROFILER_DB_FILE, Path("below") / "real.sqlite")

        with pytest.raises(ReportFolderRefused, match="a folder below this one"):
            _within_the_bound(
                lambda: load_report(ReportRegistry(), memory_report_path=str(memory))
            )

    def test_a_link_to_a_folder_directly_inside_is_no_file_and_passes(self, tmp_path):
        (tmp_path / "below").mkdir()
        (tmp_path / "alias").symlink_to("below", target_is_directory=True)

        assert report_files.uncontained_entries(tmp_path.resolve()) == []

    def test_an_index_linked_to_a_file_beside_it_is_refused(self, performance):
        """The side files SQLite would open beside the target are not ones the
        trace's check names."""
        trace = performance / "trace.json"
        trace.write_text("{}")
        index = npe_index.get_index_path(trace.name).name
        (performance / "other.sqlite").write_bytes(b"")
        _link(performance, index, Path("other.sqlite"))

        with pytest.raises(ReportFolderRefused, match="only the file itself is read"):
            load_report(ReportRegistry(), npe_path=str(trace))

    def test_a_named_link_to_nothing_is_refused_too(self, tmp_path):
        """It could be given a target once it has passed."""
        (tmp_path / "gone").symlink_to("nowhere")

        assert report_files.uncontained_named(tmp_path.resolve(), ["gone"]) == [
            report_files.UncontainedEntry("gone", report_files.LINK_NAMED)
        ]


class TestAFolderInAFilesPlace:
    @pytest.mark.parametrize("position", range(4))
    def test_an_index_file_that_is_a_folder_is_refused(self, tmp_path, position):
        trace = tmp_path / "trace.json"
        trace.write_text("{}")
        index = npe_index.get_index_path(str(trace))
        slots = [index, *(Path(f"{index}{s}") for s in SQLITE_SIDE_FILE_SUFFIXES)]
        slots[position].mkdir()

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            load_report(ReportRegistry(), npe_path=str(trace))

    def test_an_index_made_a_folder_after_loading_is_refused(self, tmp_path):
        trace = tmp_path / "trace.json"
        trace.write_text("{}")
        registry = ReportRegistry()
        handle = load_report(registry, npe_path=str(trace))["handle"]
        npe_index.get_index_path(str(trace)).mkdir()

        with pytest.raises(ReportFolderRefused, match="not a regular file"):
            registry.get(handle)


class TestAFolderSwappedForALinkAfterLoading:
    """A handle holds each folder resolved: one since swapped, or with a folder above
    it swapped, for a link would send every later read where no check looked."""

    def _swap_for_a_link(self, folder: Path) -> None:
        elsewhere = folder.parent / "elsewhere"
        shutil.copytree(folder, elsewhere)
        _link(elsewhere, DEVICE_LOG, folder.parent / "outside" / ".git-credentials")
        (elsewhere / DEVICE_LOG).unlink()
        shutil.copy(
            folder.parent / "outside" / ".git-credentials", elsewhere / DEVICE_LOG
        )
        shutil.rmtree(folder)
        folder.symlink_to(elsewhere, target_is_directory=True)

    def test_a_report_folder_swapped_for_a_link_is_refused(self, performance):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]

        self._swap_for_a_link(performance)

        with pytest.raises(ReportFolderRefused, match="no longer resolves"):
            registry.get(handle)

    def test_a_folder_above_it_swapped_for_a_link_is_refused(self, tmp_path):
        above = tmp_path / "above"
        folder = above / "report"
        write_ops_perf(folder, smoke_rows())
        write_device_log(folder)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(folder))["handle"]
        elsewhere = tmp_path / "elsewhere"
        shutil.copytree(above, elsewhere)
        shutil.rmtree(above)
        above.symlink_to(elsewhere, target_is_directory=True)

        with pytest.raises(ReportFolderRefused, match="no longer resolves"):
            registry.get(handle)

    def test_a_traces_folder_swapped_for_a_link_is_refused(self, tmp_path):
        folder = tmp_path / "traces"
        folder.mkdir()
        (folder / "trace.json").write_text("{}")
        registry = ReportRegistry()
        handle = load_report(registry, npe_path=str(folder / "trace.json"))["handle"]
        elsewhere = tmp_path / "elsewhere"
        shutil.copytree(folder, elsewhere)
        shutil.rmtree(folder)
        folder.symlink_to(elsewhere, target_is_directory=True)

        with pytest.raises(ReportFolderRefused, match="no longer resolves"):
            registry.get(handle)


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a folder's mode does not stop this user listing it",
)
class TestAFolderThatCannotBeListed:
    """Its files still open by name, so an unlisted folder is an unchecked one."""

    @pytest.fixture
    def unlistable(self, performance):
        _link(
            performance, DEVICE_LOG, performance.parent / "outside" / ".git-credentials"
        )
        performance.chmod(0o300)
        yield performance
        performance.chmod(0o700)

    def test_it_is_refused_rather_than_read(self, unlistable):
        with pytest.raises(ReportFolderRefused, match="cannot be listed") as refused:
            load_report(ReportRegistry(), performance_path=str(unlistable))

        assert SECRET not in str(refused.value)

    def test_it_is_refused_after_loading_too(self, performance):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        performance.chmod(0o300)
        try:
            with pytest.raises(ReportFolderRefused, match="cannot be listed"):
                registry.get(handle)
        finally:
            performance.chmod(0o700)

    def test_a_folder_that_is_gone_is_left_to_the_read_that_follows(self, performance):
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        for entry in performance.iterdir():
            entry.unlink()
        performance.rmdir()

        registry.get(handle)
