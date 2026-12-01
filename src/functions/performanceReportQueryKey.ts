// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { ReportLocation } from '../definitions/Reports';
import { StackedGroupBy } from '../definitions/StackedPerfTable';
import { Signpost } from '../model/Signpost';

/** Every filter the `perf-results/report` request varies on. */
export interface PerformanceReportParams {
    startSignpost: Signpost | null;
    endSignpost: Signpost | null;
    hideHostOps: boolean;
    mergeDevices: boolean;
    tracingMode: boolean;
    groupBy: StackedGroupBy;
}

/**
 * @description The filters the memory<->performance match needs held still:
 * one row per operation, host ops out of the way, and the whole run rather
 * than a signpost window. `groupBy` only selects the stacked report's shape and
 * cannot affect `report` at all, but it belongs here too — it is part of the
 * query key, so following the tab's grouping control would blank the link
 * report on every switch, which is the failure this exists to prevent (#1812).
 *
 * `tracingMode` is pinned too: since tt-perf-report 1.5.0 it changes the order
 * of a merged report's rows, so following it would let a view control move the
 * answer (#1812). Pinned off, links read host-start order. The tracingMode note
 * in CONVENTIONS.md has the mechanism and what it means for trace-captured runs.
 *
 * Every value is the performance tab's own default, so while the tab sits at
 * those defaults link resolution shares its cache entry and costs nothing. Move
 * the tab off any of them — a signpost window, devices unmerged, host ops shown,
 * the stacked grouping switched, or tracing mode on — and the two keys diverge
 * into a second `perf-results/report` request.
 *
 * Expect that on the first toggle of any of those controls, not as a rare case:
 * `RangeSlider` is mounted app-wide and subscribes to both queries, so once they
 * diverge the app holds two live report queries for the rest of the session, each
 * retaining a full `PerfTableRow[]` under `staleTime: Infinity`. Unmerging adds
 * no third: per-device rows are linked through the linked report's own
 * `device_row_ids` rather than a whole-run unmerged report (#2177). Backend
 * memoisation amortises repeated requests for each exact filter shape (#1886);
 * splitting the stacked report would be a separate way to stop grouping alone
 * forking this query.
 */
export const LINKED_PERFORMANCE_REPORT_FILTERS = {
    startSignpost: null,
    endSignpost: null,
    hideHostOps: true,
    mergeDevices: true,
    tracingMode: false,
    groupBy: StackedGroupBy.OP,
} as const;

/**
 * @description The parameter set link resolution fetches with. Every filter is
 * pinned, so this takes no arguments — no performance-tab control can move it.
 *
 * Exported so the hook and its tests compose the set the same way. A test that
 * spread `LINKED_PERFORMANCE_REPORT_FILTERS` itself would assert against its own
 * composition, and would keep passing if the hook started forwarding a view
 * filter again. The `PerformanceReportParams` return type also makes a new filter
 * added to that interface a compile error until it is pinned above.
 */
export const getLinkedPerformanceReportParams = (): PerformanceReportParams => ({
    ...LINKED_PERFORMANCE_REPORT_FILTERS,
});

/**
 * @description The grouping tt-perf-report is asked for. Source line is rolled up in
 * the browser from the per-row report, which an operation-grouped request already
 * returns, so it is sent as `OP`. Sent as is, tt-perf-report would get a grouping it
 * does not know, and switching between the two would refetch the whole report.
 */
export const toBackendStackedGroupBy = (groupBy: StackedGroupBy): StackedGroupBy =>
    groupBy === StackedGroupBy.SOURCE_LINE ? StackedGroupBy.OP : groupBy;

const getSignpostKey = (label: string, signpost: Signpost | null) =>
    `${label}:${signpost ? `${signpost.id}:${signpost.op_code}` : null}`;

// Shared by the single-report and comparison queries so the two can't drift into
// keying on different filters.
const getFilterKeySegments = (params: PerformanceReportParams): string[] => {
    // Keyed on the interface rather than built as a free-form array: a filter added
    // to `PerformanceReportParams` is a compile error here until it is given a
    // segment. Passing the params as one object stops the request's filters being
    // transposed; this stops one being sent but left out of the key, which caches a
    // request under a key that misdescribes it. Insertion order fixes the segment
    // order, so the keys are unchanged by going through the record.
    const segments: Record<keyof PerformanceReportParams, string> = {
        startSignpost: getSignpostKey('startSignpost', params.startSignpost),
        endSignpost: getSignpostKey('endSignpost', params.endSignpost),
        hideHostOps: `hideHostOps:${params.hideHostOps ? 'true' : 'false'}`,
        mergeDevices: `mergeDevices:${params.mergeDevices ? 'true' : 'false'}`,
        tracingMode: `tracingMode:${params.tracingMode ? 'true' : 'false'}`,
        groupBy: `groupBy:${params.groupBy}`,
    };

    return Object.values(segments);
};

/**
 * @description Report names are bare folder basenames, so two instances can hold
 * different reports under one name — a local copy and a remote-synced copy of the
 * same timestamped run, most obviously. These queries run at `staleTime: Infinity`
 * and report selection does not always clear the cache, so a basename-only key
 * would serve one instance's report as another's. The NPE queries scope their keys
 * for the same reason.
 *
 * `instanceId` alone does not cover the local/remote pair: it is per browser
 * session, so both selections carry the same one. `location` is what the server
 * actually resolves the name against — `?name=` is joined onto the parent of the
 * instance's `performance_path`, and that parent is the uploads folder for a local
 * report and the synced folder for a remote one — so the same name genuinely
 * addresses two different reports. A switch drops the performance side's entries
 * (`dropReportCaches`), but a report the range slider unloads after an error leaves
 * its entries until `gcTime` releases them, and choosing the other copy then would be
 * answered from them without this segment.
 *
 * Taken as one object rather than positionally: the report name and `instanceId`
 * are adjacent strings, and transposing them would key every report under the
 * instance and vice versa without a type error.
 */
interface PerformanceReportQueryKeyInput {
    instanceId: string;
    location: ReportLocation | null;
    params: PerformanceReportParams;
}

export const PERFORMANCE_REPORT_QUERY_KEY = 'get-performance-report';
export const PERFORMANCE_COMPARISON_REPORT_QUERY_KEY = 'get-performance-comparison-report';
export const DEVICE_META_QUERY_KEY = 'get-device-log-meta';
export const PERFORMANCE_COUNTERS_QUERY_KEY = 'get-performance-counters';

export const getPerformanceReportQueryKey = ({
    name,
    instanceId,
    location,
    params,
}: PerformanceReportQueryKeyInput & { name: string | null }) => [
    PERFORMANCE_REPORT_QUERY_KEY,
    instanceId,
    location,
    name,
    ...getFilterKeySegments(params),
];

/**
 * @description One comparison report, read with the performance tab's view filters. Each
 * report has its own entry, so adding a comparison fetches only that report rather than
 * every one already loaded (#2458).
 *
 * `directory` is the folder the comparisons were picked from. `?name=` reads from
 * whichever folder holds the active report, and `location` does not tell two folders at
 * one location apart, so a namesake picked in each would otherwise share an entry. A
 * report opened by path restores with no location today (#2119), which keeps it from an
 * upload's entries; once it stores one, this is what does. It also keeps a comparison
 * from sharing the active report's entry for the same name.
 */
export const getPerformanceComparisonReportQueryKey = ({
    name,
    instanceId,
    location,
    directory,
    params,
}: PerformanceReportQueryKeyInput & { name: string; directory: string | null }) => [
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    instanceId,
    location,
    directory,
    name,
    ...getFilterKeySegments(params),
];

/**
 * @description One report's device metadata, keyed as its rows are, so a namesake in
 * another instance, location or folder is asked for afresh rather than answered with
 * this one's architecture and core count. `directory` is the comparisons' folder, as
 * in `getPerformanceComparisonReportQueryKey`, and null for the active report.
 */
export const getDeviceMetaQueryKey = ({
    name,
    instanceId,
    location,
    directory,
}: Omit<PerformanceReportQueryKeyInput, 'params'> & { name: string | null; directory: string | null }) => [
    DEVICE_META_QUERY_KEY,
    instanceId,
    location,
    directory,
    name,
];

/** One performance row's hardware counters, keyed on the report as its rows are. */
export const getPerformanceCountersQueryKey = ({
    name,
    instanceId,
    location,
    perfId,
}: Omit<PerformanceReportQueryKeyInput, 'params'> & { name: string | null; perfId: number | null }) => [
    PERFORMANCE_COUNTERS_QUERY_KEY,
    instanceId,
    location,
    name,
    perfId,
];
