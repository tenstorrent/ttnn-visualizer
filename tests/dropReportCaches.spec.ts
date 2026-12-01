// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * A report switch drops only the side that changed (#2458): choosing a memory report keeps
 * the performance report's cached rows, and choosing a performance report keeps the memory
 * report's operations, buffers and tensors.
 */

import { QueryClient, QueryKey } from '@tanstack/react-query';
import { afterEach, describe, expect, it } from 'vitest';
import { PROFILER_FOLDER_QUERY_KEY, dropReportCaches, isReportSideQuery } from '../src/hooks/useAPI';
import { ReportKind } from '../src/definitions/EventLogEvent';
import { ReportLinkRole } from '../src/definitions/ReportLinks';
import * as ReportQueryKeys from '../src/definitions/ReportQueryKeys';
import {
    DEVICE_META_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    PERFORMANCE_COUNTERS_QUERY_KEY,
    PERFORMANCE_REPORT_QUERY_KEY,
} from '../src/functions/performanceReportQueryKey';
import { NPE_QUERY_KEY } from '../src/definitions/NPEData';
import sumLinkedReportDeviceTimeUs from '../src/functions/linkedReportDeviceTime';
import { makeRawPerfRow } from './helpers/perfRowFixtures';

const MEMORY_PATH = '/reports/memory-a';
const PERFORMANCE_NAME = 'performance-a';

const MEMORY_KEYS: QueryKey[] = [
    [ReportQueryKeys.OPERATIONS_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_METADATA_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_SOURCE_FILES_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.ALL_BUFFERS_QUERY_KEY, 'L1', MEMORY_PATH],
    [ReportQueryKeys.OPERATION_BUFFERS_QUERY_KEY, 3, MEMORY_PATH],
    [ReportQueryKeys.CLUSTER_DESCRIPTION_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.CLUSTER_TOPOLOGY_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_ERRORS_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.OPERATION_DETAIL_QUERY_KEY, 3, MEMORY_PATH],
    [ReportQueryKeys.BUFFER_CHUNKS_QUERY_KEY, 3, 1024, 'L1', MEMORY_PATH],
    [ReportQueryKeys.TENSORS_QUERY_KEY, MEMORY_PATH, 'all'],
    [ReportQueryKeys.DEVICES_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_FINGERPRINTS_QUERY_KEY, ReportLinkRole.PROFILER, MEMORY_PATH, MEMORY_PATH],
];

const PERFORMANCE_KEYS: QueryKey[] = [
    [PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME],
    [PERFORMANCE_COMPARISON_REPORT_QUERY_KEY, 'instance', 'local', '/reports', 'performance-b'],
    [DEVICE_META_QUERY_KEY, 'instance', 'local', null, PERFORMANCE_NAME],
    [PERFORMANCE_COUNTERS_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME, 7],
    [ReportQueryKeys.PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY, 'instance', PERFORMANCE_NAME, 'local'],
    [ReportQueryKeys.NPE_MANIFEST_QUERY_KEY, { path: PERFORMANCE_NAME }],
    [ReportQueryKeys.REPORT_FINGERPRINTS_QUERY_KEY, ReportLinkRole.PERFORMANCE, PERFORMANCE_NAME, PERFORMANCE_NAME],
];

// Neither side's: app-level, or keyed by both reports and moving with them anyway.
const OTHER_KEYS: QueryKey[] = [
    ['fetch-instance', MEMORY_PATH, PERFORMANCE_NAME, null, null],
    [NPE_QUERY_KEY, 'instance', 'trace.json'],
    [PROFILER_FOLDER_QUERY_KEY],
];

const seed = () => {
    const queryClient = new QueryClient();

    for (const key of [...MEMORY_KEYS, ...PERFORMANCE_KEYS, ...OTHER_KEYS]) {
        queryClient.setQueryData(key, { cached: true });
    }

    return queryClient;
};

const cachedKeys = (queryClient: QueryClient) =>
    queryClient
        .getQueryCache()
        .getAll()
        .map((query) => query.queryKey);

afterEach(() => {
    sumLinkedReportDeviceTimeUs.reset();
});

describe('dropReportCaches', () => {
    it('drops every memory report query and keeps the performance report and the rest', () => {
        const queryClient = seed();

        dropReportCaches(queryClient, ReportKind.PROFILER);

        expect(cachedKeys(queryClient)).toEqual([...PERFORMANCE_KEYS, ...OTHER_KEYS]);
    });

    it('drops every performance report query and keeps the memory report and the rest', () => {
        const queryClient = seed();

        dropReportCaches(queryClient, ReportKind.PERFORMANCE);

        expect(cachedKeys(queryClient)).toEqual([...MEMORY_KEYS, ...OTHER_KEYS]);
    });

    // A key added to `ReportQueryKeys.ts` but to neither side's set would outlive its report.
    it.each(Object.entries(ReportQueryKeys).filter(([name]) => name !== 'REPORT_FINGERPRINTS_QUERY_KEY'))(
        'puts %s on exactly one side',
        (_name, key) => {
            const sides = [ReportKind.PROFILER, ReportKind.PERFORMANCE].filter((kind) =>
                isReportSideQuery([key], kind as ReportKind.PROFILER | ReportKind.PERFORMANCE),
            );

            expect(sides).toHaveLength(1);
        },
    );

    it.each([
        DEVICE_META_QUERY_KEY,
        PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
        PERFORMANCE_COUNTERS_QUERY_KEY,
        PERFORMANCE_REPORT_QUERY_KEY,
    ])('puts the built %s key on the performance side', (key) => {
        expect(isReportSideQuery([key], ReportKind.PERFORMANCE)).toBe(true);
        expect(isReportSideQuery([key], ReportKind.PROFILER)).toBe(false);
    });

    it.each([ReportKind.PROFILER, ReportKind.PERFORMANCE] as const)(
        'releases the linked report device-time total on a %s switch',
        (kind) => {
            let deviceTimeReads = 0;
            const rows = [
                Object.defineProperty(makeRawPerfRow({ id: '1' }), 'device_time', {
                    get: () => {
                        deviceTimeReads += 1;
                        return '10';
                    },
                }),
            ];

            sumLinkedReportDeviceTimeUs(rows);
            sumLinkedReportDeviceTimeUs(rows);
            expect(deviceTimeReads).toBe(1);

            dropReportCaches(new QueryClient(), kind);
            sumLinkedReportDeviceTimeUs(rows);

            expect(deviceTimeReads).toBe(2);
        },
    );
});
