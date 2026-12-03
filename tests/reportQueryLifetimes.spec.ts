// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient, QueryKey, QueryObserver } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
    STANDALONE_PAYLOAD_QUERY_KEYS,
    WHOLE_REPORT_GC_TIME_MS,
    WHOLE_REPORT_QUERY_KEYS,
    applyReportQueryLifetimes,
} from '../src/functions/reportQueryLifetimes';
import { MLIR_QUERY_KEY } from '../src/definitions/MLIRData';
import getRunAllocations from '../src/functions/getRunAllocations';
import {
    ALL_BUFFERS_QUERY_KEY,
    BUFFERS_BY_OPERATION_QUERY_KEY,
    DEVICES_QUERY_KEY,
    DEVICE_META_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
    OPERATIONS_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    PERFORMANCE_REPORT_QUERY_KEY,
    TENSORS_QUERY_KEY,
} from '../src/definitions/ReportQueryKeys';

afterEach(() => {
    vi.useRealTimers();
    getRunAllocations.reset();
});

// Reads a query once through an observer, as a mounted hook would, then lets go of it.
const readAndRelease = async (queryClient: QueryClient, queryKey: QueryKey) => {
    const observer = new QueryObserver(queryClient, { queryKey, queryFn: () => ({ rows: [] }), staleTime: Infinity });
    const unsubscribe = observer.subscribe(() => {});

    await vi.advanceTimersByTimeAsync(0);
    unsubscribe();
};

// As `readAndRelease`, serving the given payload, which it returns.
const readAndReleaseData = async <T>(queryClient: QueryClient, queryKey: QueryKey, data: T): Promise<T> => {
    const observer = new QueryObserver(queryClient, { queryKey, queryFn: () => data, staleTime: Infinity });
    const unsubscribe = observer.subscribe(() => {});

    await vi.advanceTimersByTimeAsync(0);
    unsubscribe();

    return data;
};

describe('applyReportQueryLifetimes', () => {
    it('removes a whole report 30 seconds after its last reader leaves, and keeps a small query', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();
        const reportKey = [PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', 'run'];
        const devicesKey = [DEVICES_QUERY_KEY, '/reports/r'];

        applyReportQueryLifetimes(queryClient);
        await readAndRelease(queryClient, reportKey);
        await readAndRelease(queryClient, devicesKey);

        await vi.advanceTimersByTimeAsync(WHOLE_REPORT_GC_TIME_MS - 1);
        expect(queryClient.getQueryData(reportKey)).toEqual({ rows: [] });

        await vi.advanceTimersByTimeAsync(1);
        expect(queryClient.getQueryCache().find({ queryKey: reportKey })).toBeUndefined();
        expect(queryClient.getQueryData(devicesKey)).toEqual({ rows: [] });
    });

    it('releases a whole report 30 seconds after nothing reads it', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect(WHOLE_REPORT_GC_TIME_MS).toBe(30_000);
        // Named, so a payload leaving the set fails here rather than lingering for five minutes.
        expect([...WHOLE_REPORT_QUERY_KEYS].sort()).toEqual(
            [
                PERFORMANCE_REPORT_QUERY_KEY,
                PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
                OPERATIONS_QUERY_KEY,
                ALL_BUFFERS_QUERY_KEY,
                BUFFERS_BY_OPERATION_QUERY_KEY,
                TENSORS_QUERY_KEY,
                NPE_TIMELINE_QUERY_KEY,
            ].sort(),
        );
        for (const key of WHOLE_REPORT_QUERY_KEYS) {
            expect(queryClient.getQueryDefaults([key]).gcTime).toBe(WHOLE_REPORT_GC_TIME_MS);
        }
    });

    it('applies to every entry under a whole-report key, whatever follows the name', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect(queryClient.getQueryDefaults([PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', 'run']).gcTime).toBe(
            WHOLE_REPORT_GC_TIME_MS,
        );
        expect(queryClient.getQueryDefaults([BUFFERS_BY_OPERATION_QUERY_KEY, 'L1', '/reports/r']).gcTime).toBe(
            WHOLE_REPORT_GC_TIME_MS,
        );
    });

    it('gives standalone whole payloads the whole-report lifetime', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect([...STANDALONE_PAYLOAD_QUERY_KEYS]).toEqual([MLIR_QUERY_KEY]);
        expect(queryClient.getQueryDefaults([MLIR_QUERY_KEY, 'graph.mlir']).gcTime).toBe(WHOLE_REPORT_GC_TIME_MS);
    });

    it('leaves small report queries on the default lifetime', () => {
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        expect(queryClient.getQueryDefaults([DEVICE_META_QUERY_KEY]).gcTime).toBeUndefined();
        expect(queryClient.getQueryDefaults([DEVICES_QUERY_KEY]).gcTime).toBeUndefined();
    });

    it('releases the counted allocations when the client evicts a buffers query they derive from', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        const l1 = await readAndReleaseData(queryClient, [BUFFERS_BY_OPERATION_QUERY_KEY, 1, '/reports/r'], []);
        await readAndReleaseData(queryClient, [TENSORS_QUERY_KEY, '/reports/r'], []);
        const runData: Parameters<typeof getRunAllocations> = [[], l1, [], []];
        const counted = getRunAllocations(...runData);

        queryClient.removeQueries({ queryKey: [TENSORS_QUERY_KEY] });
        expect(getRunAllocations(...runData)).toBe(counted);

        await vi.advanceTimersByTimeAsync(WHOLE_REPORT_GC_TIME_MS);
        expect(queryClient.getQueryCache().find({ queryKey: [BUFFERS_BY_OPERATION_QUERY_KEY] })).toBeUndefined();
        expect(getRunAllocations(...runData)).not.toBe(counted);
    });

    it('releases the counted allocations when a query they derive from is removed outright', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyReportQueryLifetimes(queryClient);

        const operations = await readAndReleaseData(queryClient, [OPERATIONS_QUERY_KEY, '/reports/r'], []);
        const runData: Parameters<typeof getRunAllocations> = [operations, [], [], []];
        const counted = getRunAllocations(...runData);

        queryClient.removeQueries({ queryKey: [OPERATIONS_QUERY_KEY] });

        expect(getRunAllocations(...runData)).not.toBe(counted);
    });
});
