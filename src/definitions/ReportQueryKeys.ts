// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// The first element of each report-bound query key, so a report's queries can be found by
// side (`dropReportCaches`) and given a lifetime (`reportQueryLifetimes.ts`) by name.

// Memory report queries. Every one is keyed by the active memory report, and
// `dropReportCaches` drops them together when that report changes.
export const OPERATIONS_QUERY_KEY = 'get-operations';
export const REPORT_METADATA_QUERY_KEY = 'get-report-metadata';
export const REPORT_SOURCE_FILES_QUERY_KEY = 'get-report-source-files';
export const ALL_BUFFERS_QUERY_KEY = 'fetch-all-buffers';
export const OPERATION_BUFFERS_QUERY_KEY = 'get-operation-buffers';
export const CLUSTER_DESCRIPTION_QUERY_KEY = 'get-cluster-description';
export const CLUSTER_TOPOLOGY_QUERY_KEY = 'get-cluster-topology';
export const REPORT_ERRORS_QUERY_KEY = 'get-report-errors';
export const OPERATION_DETAIL_QUERY_KEY = 'get-operation-detail';
export const BUFFER_CHUNKS_QUERY_KEY = 'get-buffer-chunks';
export const TENSORS_QUERY_KEY = 'get-tensors';
export const DEVICES_QUERY_KEY = 'get-devices';

// Performance report queries beyond the ones `performanceReportQueryKey.ts` builds, which
// exports its own.
export const NPE_MANIFEST_QUERY_KEY = 'get-npe-manifest';
export const PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY = 'fetch-performance-comparison-candidates';

// Both sides: the second key segment is the `ReportLinkRole` it belongs to.
export const REPORT_FINGERPRINTS_QUERY_KEY = 'fetch-report-fingerprints';
