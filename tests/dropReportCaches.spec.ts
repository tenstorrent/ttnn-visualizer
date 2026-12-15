// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * A report switch drops only the side that changed (#2458): choosing a memory report keeps
 * the performance report's cached rows, and choosing a performance report keeps the memory
 * report's operations, buffers and tensors.
 */

import { QueryClient, QueryKey, QueryObserver } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
    PROFILER_FOLDER_QUERY_KEY,
    dropReportCaches,
    isReportSideQuery,
    refreshLocalComparisonReport,
    refreshReportCaches,
} from '../src/hooks/useAPI';
import { ReportKind } from '../src/definitions/EventLogEvent';
import { ReportLinkRole } from '../src/definitions/ReportLinks';
import * as ReportQueryKeys from '../src/definitions/ReportQueryKeys';
import {
    getDeviceMetaQueryKey,
    getLinkedPerformanceReportParams,
    getPerformanceComparisonReportQueryKey,
    getPerformanceCountersQueryKey,
    getPerformanceReportQueryKey,
} from '../src/functions/performanceReportQueryKey';
import { SettledReportKind } from '../src/store/app';
import { getSourceFileAvailabilityQueryKey } from '../src/functions/sourceFileAvailabilityQueryKey';
import { ReportLocation } from '../src/definitions/Reports';
import { NPE_QUERY_KEY } from '../src/definitions/NPEData';
import sumLinkedReportDeviceTimeUs from '../src/functions/linkedReportDeviceTime';
import getRunAllocations from '../src/functions/getRunAllocations';
import { makeRawPerfRow } from './helpers/perfRowFixtures';

const MEMORY_PATH = '/reports/memory-a';
const PERFORMANCE_NAME = 'performance-a';

const SOURCE_FILE_AVAILABILITY_KEY = getSourceFileAvailabilityQueryKey({
    reportPath: MEMORY_PATH,
    instanceId: 'instance',
    location: ReportLocation.REMOTE,
    filePath: '/models/x.py',
    sourceFileId: null,
});

const MEMORY_KEYS: QueryKey[] = [
    [ReportQueryKeys.OPERATIONS_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_METADATA_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_SOURCE_FILES_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.ALL_BUFFERS_QUERY_KEY, 'L1', MEMORY_PATH],
    [ReportQueryKeys.BUFFERS_BY_OPERATION_QUERY_KEY, 'L1', MEMORY_PATH],
    [ReportQueryKeys.OPERATION_BUFFERS_QUERY_KEY, 3, MEMORY_PATH],
    [ReportQueryKeys.CLUSTER_DESCRIPTION_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.CLUSTER_TOPOLOGY_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.REPORT_ERRORS_QUERY_KEY, MEMORY_PATH],
    [ReportQueryKeys.OPERATION_DETAIL_QUERY_KEY, 3, MEMORY_PATH],
    [ReportQueryKeys.BUFFER_CHUNKS_QUERY_KEY, 3, 1024, 'L1', MEMORY_PATH],
    [ReportQueryKeys.TENSORS_QUERY_KEY, MEMORY_PATH, 'all'],
    [ReportQueryKeys.DEVICES_QUERY_KEY, MEMORY_PATH],
    SOURCE_FILE_AVAILABILITY_KEY,
    [ReportQueryKeys.REPORT_FINGERPRINTS_QUERY_KEY, ReportLinkRole.PROFILER, MEMORY_PATH, MEMORY_PATH],
];

const PERFORMANCE_KEYS: QueryKey[] = [
    [ReportQueryKeys.PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME],
    [ReportQueryKeys.PERFORMANCE_COMPARISON_REPORT_QUERY_KEY, 'instance', 'local', '/reports', 'performance-b'],
    [ReportQueryKeys.DEVICE_META_QUERY_KEY, 'instance', 'local', null, PERFORMANCE_NAME],
    [ReportQueryKeys.PERFORMANCE_COUNTERS_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME, 7],
    [ReportQueryKeys.PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY, 'instance', PERFORMANCE_NAME, 'local'],
    [ReportQueryKeys.NPE_MANIFEST_QUERY_KEY, { path: PERFORMANCE_NAME }],
    [ReportQueryKeys.NPE_TIMELINE_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME, 'saved.json'],
    [ReportQueryKeys.NPE_PERFORMANCE_SUMMARY_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME, 'saved.json'],
    [ReportQueryKeys.NPE_PERFORMANCE_WINDOW_QUERY_KEY, 'instance', 'local', PERFORMANCE_NAME, 'saved.json', 4],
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
    getRunAllocations.reset();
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

    it('keeps the comparison reports when asked to, and drops the rest of the performance report', () => {
        const queryClient = seed();

        dropReportCaches(queryClient, ReportKind.PERFORMANCE, { keepComparisons: true });

        expect(cachedKeys(queryClient)).toEqual([
            ...MEMORY_KEYS,
            ...PERFORMANCE_KEYS.filter(([name]) => name === ReportQueryKeys.PERFORMANCE_COMPARISON_REPORT_QUERY_KEY),
            ...OTHER_KEYS,
        ]);
    });

    // A drop that changes no atom, a failed upload's, would otherwise leave the reader fetching for good.
    it('tells a mounted reader its in-flight request was dropped', async () => {
        const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
        const observer = new QueryObserver(queryClient, {
            queryKey: PERFORMANCE_KEYS[0],
            queryFn: () => new Promise(() => {}),
        });
        const unsubscribe = observer.subscribe(() => {});

        expect(observer.getCurrentResult().isFetching).toBe(true);

        dropReportCaches(queryClient, ReportKind.PERFORMANCE);
        await Promise.resolve();

        expect(observer.getCurrentResult().isFetching).toBe(false);
        unsubscribe();
    });

    // A failed upload into the active report's folder changes no key, so only a reset reaches its readers.
    it('hands a mounted reader of a settled query fresh rows when its side is refreshed', async () => {
        const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
        let rows = 'before the upload';
        const observer = new QueryObserver(queryClient, {
            queryKey: PERFORMANCE_KEYS[0],
            queryFn: () => Promise.resolve(rows),
            staleTime: Infinity,
        });
        const unsubscribe = observer.subscribe(() => {});
        await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe('before the upload'));

        rows = 'after the upload';
        refreshReportCaches(queryClient, ReportKind.PERFORMANCE);

        await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe('after the upload'));
        unsubscribe();
    });

    it('has mounted Source buttons ask again on a performance pick, which can change their remote connection', async () => {
        const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
        let available = true;
        const observer = new QueryObserver(queryClient, {
            queryKey: SOURCE_FILE_AVAILABILITY_KEY,
            queryFn: () => Promise.resolve({ available }),
            staleTime: Infinity,
        });
        const unsubscribe = observer.subscribe(() => {});
        await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual({ available: true }));

        available = false;
        dropReportCaches(queryClient, ReportKind.PERFORMANCE);

        await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual({ available: false }));
        unsubscribe();
    });

    it('refreshes one side in place, and leaves the comparisons and the other side as they were', () => {
        const queryClient = seed();

        refreshReportCaches(queryClient, ReportKind.PERFORMANCE);

        const held = (key: QueryKey) => queryClient.getQueryData(key) !== undefined;
        expect(PERFORMANCE_KEYS.filter(held)).toEqual(
            PERFORMANCE_KEYS.filter(([name]) => name === ReportQueryKeys.PERFORMANCE_COMPARISON_REPORT_QUERY_KEY),
        );
        expect([...MEMORY_KEYS, ...OTHER_KEYS].every(held)).toBe(true);
    });

    it('refreshes only the local comparison of the uploaded name and its metadata', () => {
        const queryClient = new QueryClient();
        const comparison = (location: ReportLocation, name: string) =>
            getPerformanceComparisonReportQueryKey({
                name,
                instanceId: 'instance',
                location,
                directory: '/reports',
                params: getLinkedPerformanceReportParams(),
            });
        const refreshed = [
            comparison(ReportLocation.LOCAL, 'uploaded'),
            getDeviceMetaQueryKey({
                name: 'uploaded',
                instanceId: 'instance',
                location: ReportLocation.LOCAL,
                directory: '/reports',
            }),
        ];
        const kept = [
            comparison(ReportLocation.REMOTE, 'uploaded'),
            comparison(ReportLocation.LOCAL, 'another'),
            // The active report's metadata, which the side's own refresh covers.
            getDeviceMetaQueryKey({
                name: 'uploaded',
                instanceId: 'instance',
                location: ReportLocation.LOCAL,
                directory: null,
            }),
        ];
        for (const key of [...refreshed, ...kept]) {
            queryClient.setQueryData(key, { cached: true });
        }

        refreshLocalComparisonReport(queryClient, 'uploaded');

        expect(refreshed.map((key) => queryClient.getQueryData(key))).toEqual([undefined, undefined]);
        expect(kept.every((key) => queryClient.getQueryData(key) !== undefined)).toBe(true);
    });

    const SIDES: SettledReportKind[] = [ReportKind.PROFILER, ReportKind.PERFORMANCE];
    const sidesOf = (key: QueryKey) => SIDES.filter((kind) => isReportSideQuery(key, kind));

    // A key named in `ReportQueryKeys.ts` but listed on neither side would outlive its report.
    it.each(
        Object.entries(ReportQueryKeys).filter(
            ([name]) => name.endsWith('_QUERY_KEY') && name !== 'REPORT_FINGERPRINTS_QUERY_KEY',
        ),
    )('puts %s on exactly one side', (_name, key) => {
        expect(sidesOf([key])).toHaveLength(1);
    });

    // The builders take their names from `ReportQueryKeys.ts`; this ties each one to the performance side.
    it.each([
        [
            'report',
            getPerformanceReportQueryKey({
                name: 'a',
                instanceId: 'i',
                location: null,
                params: getLinkedPerformanceReportParams(),
            }),
        ],
        [
            'comparison',
            getPerformanceComparisonReportQueryKey({
                name: 'a',
                instanceId: 'i',
                location: null,
                directory: null,
                params: getLinkedPerformanceReportParams(),
            }),
        ],
        ['device meta', getDeviceMetaQueryKey({ name: 'a', instanceId: 'i', location: null, directory: null })],
        ['counters', getPerformanceCountersQueryKey({ name: 'a', instanceId: 'i', location: null, perfId: 1 })],
    ])('puts the built %s key on the performance side', (_label, key) => {
        expect(sidesOf(key)).toEqual([ReportKind.PERFORMANCE]);
    });

    it.each([
        [ReportKind.PROFILER, MEMORY_KEYS[0], PERFORMANCE_KEYS[0]],
        [ReportKind.PERFORMANCE, PERFORMANCE_KEYS[0], MEMORY_KEYS[0]],
    ] as const)('cancels in-flight requests on the %s side only', async (kind, droppedKey, keptKey) => {
        const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
        const signals = new Map<QueryKey, AbortSignal>();
        const fetchPending = (queryKey: QueryKey) =>
            queryClient
                .fetchQuery({
                    queryKey,
                    queryFn: ({ signal }) => {
                        signals.set(queryKey, signal);
                        return new Promise((resolve) => {
                            setTimeout(() => resolve({ fetched: true }), 0);
                        });
                    },
                })
                .catch(() => undefined);

        const dropped = fetchPending(droppedKey);
        const kept = fetchPending(keptKey);

        dropReportCaches(queryClient, kind);
        await Promise.all([dropped, kept]);

        expect(signals.get(droppedKey)?.aborted).toBe(true);
        expect(signals.get(keptKey)?.aborted).toBe(false);
        expect(queryClient.getQueryData(droppedKey)).toBeUndefined();
        expect(queryClient.getQueryData(keptKey)).toEqual({ fetched: true });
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

    it('releases the counted allocations on a memory report switch, and keeps them on a performance one', () => {
        const runData: Parameters<typeof getRunAllocations> = [[], [], [], [], []];
        const counted = getRunAllocations(...runData);

        dropReportCaches(new QueryClient(), ReportKind.PERFORMANCE);
        expect(getRunAllocations(...runData)).toBe(counted);

        dropReportCaches(new QueryClient(), ReportKind.PROFILER);
        expect(getRunAllocations(...runData)).not.toBe(counted);
    });
});
