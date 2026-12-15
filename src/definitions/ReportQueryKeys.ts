// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// The first element of each report-bound query key, so a report's queries can be found by
// side (`dropReportCaches`) and given a lifetime (`reportQueryLifetimes.ts`) by name. Each
// key's side is declared once, in the list below it; a key in neither list outlives its
// report, and `tests/dropReportCaches.spec.ts` fails for one.

// Memory report queries. Every one is keyed by the active memory report.
export const OPERATIONS_QUERY_KEY = 'get-operations';
export const OPERATION_SUMMARIES_QUERY_KEY = 'get-operation-summaries';
export const OPERATION_RECORDS_QUERY_KEY = 'get-operation-records';
export const ALLOCATION_FAILURES_QUERY_KEY = 'get-allocation-failures';
export const DRAM_FALLBACKS_QUERY_KEY = 'get-dram-fallbacks';
export const L1_PEAK_QUERY_KEY = 'get-l1-peak';
export const CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY = 'get-circular-buffer-allocations';
export const REPORT_METADATA_QUERY_KEY = 'get-report-metadata';
export const REPORT_SOURCE_FILES_QUERY_KEY = 'get-report-source-files';
export const ALL_BUFFERS_QUERY_KEY = 'fetch-all-buffers';
export const BUFFERS_BY_OPERATION_QUERY_KEY = 'fetch-buffers-by-operation';
export const OPERATION_BUFFERS_QUERY_KEY = 'get-operation-buffers';
export const CLUSTER_DESCRIPTION_QUERY_KEY = 'get-cluster-description';
export const CLUSTER_TOPOLOGY_QUERY_KEY = 'get-cluster-topology';
export const REPORT_ERRORS_QUERY_KEY = 'get-report-errors';
export const OPERATION_DETAIL_QUERY_KEY = 'get-operation-detail';
export const BUFFER_CHUNKS_QUERY_KEY = 'get-buffer-chunks';
export const TENSORS_QUERY_KEY = 'get-tensors';
export const DEVICES_QUERY_KEY = 'get-devices';
export const SOURCE_FILE_AVAILABILITY_QUERY_KEY = 'get-source-file-availability';

export const MEMORY_REPORT_QUERY_KEYS: ReadonlySet<string> = new Set([
    OPERATIONS_QUERY_KEY,
    OPERATION_SUMMARIES_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
    ALLOCATION_FAILURES_QUERY_KEY,
    DRAM_FALLBACKS_QUERY_KEY,
    L1_PEAK_QUERY_KEY,
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    REPORT_METADATA_QUERY_KEY,
    REPORT_SOURCE_FILES_QUERY_KEY,
    ALL_BUFFERS_QUERY_KEY,
    BUFFERS_BY_OPERATION_QUERY_KEY,
    OPERATION_BUFFERS_QUERY_KEY,
    CLUSTER_DESCRIPTION_QUERY_KEY,
    CLUSTER_TOPOLOGY_QUERY_KEY,
    REPORT_ERRORS_QUERY_KEY,
    OPERATION_DETAIL_QUERY_KEY,
    BUFFER_CHUNKS_QUERY_KEY,
    TENSORS_QUERY_KEY,
    DEVICES_QUERY_KEY,
    SOURCE_FILE_AVAILABILITY_QUERY_KEY,
]);

// Performance report queries. `performanceReportQueryKey.ts` builds the first four keys.
export const PERFORMANCE_REPORT_QUERY_KEY = 'get-performance-report';
export const PERFORMANCE_COMPARISON_REPORT_QUERY_KEY = 'get-performance-comparison-report';
export const DEVICE_META_QUERY_KEY = 'get-device-log-meta';
export const PERFORMANCE_COUNTERS_QUERY_KEY = 'get-performance-counters';
export const NPE_MANIFEST_QUERY_KEY = 'get-npe-manifest';
// A trace saved in the performance report's `npe_viz` folder; an uploaded trace is `NPEData.ts`'s.
export const NPE_TIMELINE_QUERY_KEY = 'get-npe-timeline';
// The windowed reads of a trace in that folder: its index's summary, and one timestep.
export const NPE_PERFORMANCE_SUMMARY_QUERY_KEY = 'get-npe-performance-summary';
export const NPE_PERFORMANCE_WINDOW_QUERY_KEY = 'get-npe-performance-window';
export const PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY = 'fetch-performance-comparison-candidates';

export const PERFORMANCE_REPORT_QUERY_KEYS: ReadonlySet<string> = new Set([
    PERFORMANCE_REPORT_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    DEVICE_META_QUERY_KEY,
    PERFORMANCE_COUNTERS_QUERY_KEY,
    NPE_MANIFEST_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
    NPE_PERFORMANCE_SUMMARY_QUERY_KEY,
    NPE_PERFORMANCE_WINDOW_QUERY_KEY,
    PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY,
]);

// Both sides: the second key segment is the `ReportLinkRole` it belongs to.
export const REPORT_FINGERPRINTS_QUERY_KEY = 'fetch-report-fingerprints';
