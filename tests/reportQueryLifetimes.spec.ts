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
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    DEVICES_QUERY_KEY,
    DEVICE_META_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
    OPERATIONS_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    PERFORMANCE_REPORT_QUERY_KEY,
    TENSORS_QUERY_KEY,
} from '../src/definitions/ReportQueryKeys';
import { BufferType } from '../src/model/BufferType';
import { applyTestReportQueryLifetimes } from './helpers/reportQueryLifetimes';

afterEach(() => {
    vi.useRealTimers();
    getRunAllocations.reset();
});

// Reads queries once through observers, as mounted hooks would, then lets go of them; returns the payloads they served.
const readAndReleaseAll = async (queryClient: QueryClient, reads: [queryKey: QueryKey, data: unknown][]) => {
    const unsubscribes = reads.map(([queryKey, data]) =>
        new QueryObserver(queryClient, { queryKey, queryFn: () => data, staleTime: Infinity }).subscribe(() => {}),
    );

    await vi.advanceTimersByTimeAsync(0);
    unsubscribes.forEach((unsubscribe) => unsubscribe());

    return reads.map(([, data]) => data);
};

const readAndRelease = (queryClient: QueryClient, queryKey: QueryKey) =>
    readAndReleaseAll(queryClient, [[queryKey, { rows: [] }]]);

// The five queries the allocations derive from, each with a fresh payload, read and released as the tab does.
const readRun = async (queryClient: QueryClient, path: string, operations: unknown[] = []) =>
    (await readAndReleaseAll(queryClient, [
        [[OPERATION_RECORDS_QUERY_KEY, path], operations],
        [[BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.L1, path], []],
        [[BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.L1_SMALL, path], []],
        [[BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.DRAM, path], []],
        [[CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY, path], []],
    ])) as Parameters<typeof getRunAllocations>;

describe('applyReportQueryLifetimes', () => {
    it('removes a whole report 30 seconds after its last reader leaves, and keeps a small query', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();
        const reportKey = [PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', 'run'];
        const devicesKey = [DEVICES_QUERY_KEY, '/reports/r'];

        applyTestReportQueryLifetimes(queryClient);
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

        applyTestReportQueryLifetimes(queryClient);

        expect(WHOLE_REPORT_GC_TIME_MS).toBe(30_000);
        // Named, so a payload leaving the set fails here rather than lingering for five minutes.
        expect([...WHOLE_REPORT_QUERY_KEYS].sort()).toEqual(
            [
                PERFORMANCE_REPORT_QUERY_KEY,
                PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
                OPERATIONS_QUERY_KEY,
                OPERATION_RECORDS_QUERY_KEY,
                ALL_BUFFERS_QUERY_KEY,
                BUFFERS_BY_OPERATION_QUERY_KEY,
                CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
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

        applyTestReportQueryLifetimes(queryClient);

        expect(queryClient.getQueryDefaults([PERFORMANCE_REPORT_QUERY_KEY, 'instance', 'local', 'run']).gcTime).toBe(
            WHOLE_REPORT_GC_TIME_MS,
        );
        expect(queryClient.getQueryDefaults([BUFFERS_BY_OPERATION_QUERY_KEY, 'L1', '/reports/r']).gcTime).toBe(
            WHOLE_REPORT_GC_TIME_MS,
        );
    });

    it('gives standalone whole payloads the whole-report lifetime', () => {
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        expect([...STANDALONE_PAYLOAD_QUERY_KEYS]).toEqual([MLIR_QUERY_KEY]);
        expect(queryClient.getQueryDefaults([MLIR_QUERY_KEY, 'graph.mlir']).gcTime).toBe(WHOLE_REPORT_GC_TIME_MS);
    });

    it('leaves small report queries on the default lifetime', () => {
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        expect(queryClient.getQueryDefaults([DEVICE_META_QUERY_KEY]).gcTime).toBeUndefined();
        expect(queryClient.getQueryDefaults([DEVICES_QUERY_KEY]).gcTime).toBeUndefined();
    });
});

describe('the counted allocations', () => {
    it('are released once gcTime evicts a query they derive from, and kept past an unrelated removal', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        await readAndRelease(queryClient, [TENSORS_QUERY_KEY, '/reports/r']);
        const counted = getRunAllocations(...run);

        queryClient.removeQueries({ queryKey: [TENSORS_QUERY_KEY] });
        expect(getRunAllocations(...run)).toBe(counted);

        await vi.advanceTimersByTimeAsync(WHOLE_REPORT_GC_TIME_MS);
        expect(queryClient.getQueryCache().find({ queryKey: [BUFFERS_BY_OPERATION_QUERY_KEY] })).toBeUndefined();
        expect(getRunAllocations(...run)).not.toBe(counted);
    });

    it('are released when a query they derive from is removed outright', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        const counted = getRunAllocations(...run);

        queryClient.removeQueries({ queryKey: [OPERATION_RECORDS_QUERY_KEY] });

        expect(getRunAllocations(...run)).not.toBe(counted);
    });

    it.each([
        ['operation records', [OPERATION_RECORDS_QUERY_KEY, '/reports/r']],
        ['DRAM buffers', [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.DRAM, '/reports/r']],
        ['circular buffers', [CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY, '/reports/r']],
    ])('are released when the %s query they derive from gets new data', async (_source, queryKey) => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        const counted = getRunAllocations(...run);

        // Different rows, since structural sharing keeps the old payload for equal ones.
        queryClient.setQueryData(queryKey, [{ id: 1, name: 'ttnn.op', buffers: [] }]);

        expect(getRunAllocations(...run)).not.toBe(counted);
    });

    it('are released when a query they derive from is reset with nothing reading it', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        getRunAllocations(...run);

        // Checked straight away: a reset query is never evicted, and gcTime evicting its siblings would release it anyway.
        await queryClient.resetQueries({ queryKey: [OPERATION_RECORDS_QUERY_KEY, '/reports/r'], exact: true });

        expect(getRunAllocations.cachedArgs()).toBeNull();
    });

    it("are kept when another query or another report's source query gets new data", async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        const counted = getRunAllocations(...run);

        queryClient.setQueryData([TENSORS_QUERY_KEY, '/reports/r'], [{ id: 1 }]);
        queryClient.setQueryData([OPERATION_RECORDS_QUERY_KEY, '/reports/b'], [{ id: 1 }]);

        expect(getRunAllocations(...run)).toBe(counted);
    });

    it('are kept when a source query refetches deep-equal rows', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();
        const queryKey = [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.DRAM, '/reports/r'];

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        const counted = getRunAllocations(...run);

        await queryClient.fetchQuery({ queryKey, queryFn: () => [] });

        expect(queryClient.getQueryData(queryKey)).toBe(run[3]);
        expect(getRunAllocations(...run)).toBe(counted);
    });

    it("are kept for a later count when an earlier count's query goes", async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        getRunAllocations(...(await readRun(queryClient, '/reports/a')));
        const laterRun = await readRun(queryClient, '/reports/b');
        const counted = getRunAllocations(...laterRun);

        queryClient.removeQueries({ queryKey: [OPERATION_RECORDS_QUERY_KEY, '/reports/a'] });

        expect(getRunAllocations(...laterRun)).toBe(counted);
    });

    it('are still released through their own queries after a later count throws', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();

        applyTestReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        const counted = getRunAllocations(...run);
        const brokenRun = await readRun(queryClient, '/reports/broken', [null]);

        expect(() => getRunAllocations(...brokenRun)).toThrow();

        queryClient.removeQueries({ queryKey: [OPERATION_RECORDS_QUERY_KEY, '/reports/r'] });

        expect(getRunAllocations(...run)).not.toBe(counted);
    });

    it('are no longer released once the subscription is undone', async () => {
        vi.useFakeTimers();
        const queryClient = new QueryClient();
        const stop = applyReportQueryLifetimes(queryClient);

        const run = await readRun(queryClient, '/reports/r');
        const counted = getRunAllocations(...run);

        stop();
        queryClient.removeQueries({ queryKey: [OPERATION_RECORDS_QUERY_KEY] });

        expect(getRunAllocations(...run)).toBe(counted);
    });
});
