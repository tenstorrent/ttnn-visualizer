// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient } from '@tanstack/react-query';
import {
    ALL_BUFFERS_QUERY_KEY,
    BUFFERS_BY_OPERATION_QUERY_KEY,
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
    OPERATIONS_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    PERFORMANCE_REPORT_QUERY_KEY,
    TENSORS_QUERY_KEY,
} from '../definitions/ReportQueryKeys';
import { MLIR_QUERY_KEY } from '../definitions/MLIRData';
import { releaseRunAllocationsWithQueries } from './getRunAllocations';
import { limitNpeWindowCache } from './npeWindowCache';

/**
 * How long a whole-report payload stays cached once nothing reads it. Long enough to
 * survive a quick hop between routes or a filter toggled and back; short of the 5-minute
 * default, which kept a closed report's payloads in the heap beside the new one's (#2458).
 */
export const WHOLE_REPORT_GC_TIME_MS = 30_000;

/**
 * The queries that each hold a whole report: every row of a performance report, or every
 * operation, buffer, circular buffer or tensor of a memory report, or a whole saved NPE
 * trace. A new query of that size belongs here.
 */
export const WHOLE_REPORT_QUERY_KEYS: ReadonlySet<string> = new Set([
    PERFORMANCE_REPORT_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    OPERATIONS_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
    ALL_BUFFERS_QUERY_KEY,
    BUFFERS_BY_OPERATION_QUERY_KEY,
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    TENSORS_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
]);

/**
 * Whole payloads that belong to neither report side, so no report switch drops them and
 * `gcTime` is their only release: an MLIR graph bundle. They take the whole-report lifetime.
 */
export const STANDALONE_PAYLOAD_QUERY_KEYS: ReadonlySet<string> = new Set([MLIR_QUERY_KEY]);

/**
 * @description Gives the app's client its whole-report lifetimes. Set as query defaults
 * rather than on each hook, so a test's own client keeps the `gcTime` it chose.
 * `staleTime: Infinity` stays on the hooks: a cached report never goes stale, it is only
 * released sooner. A module cache derived from these queries is released with them, and
 * NPE timestep windows are capped by count (`limitNpeWindowCache`); the returned function
 * stops both, for a test's own client.
 */
export const applyReportQueryLifetimes = (queryClient: QueryClient): (() => void) => {
    for (const key of [...WHOLE_REPORT_QUERY_KEYS, ...STANDALONE_PAYLOAD_QUERY_KEYS]) {
        queryClient.setQueryDefaults([key], { gcTime: WHOLE_REPORT_GC_TIME_MS });
    }

    const stopReleasingRunAllocations = releaseRunAllocationsWithQueries(queryClient);
    const stopLimitingNpeWindows = limitNpeWindowCache(queryClient);

    return () => {
        stopReleasingRunAllocations();
        stopLimitingNpeWindows();
    };
};
