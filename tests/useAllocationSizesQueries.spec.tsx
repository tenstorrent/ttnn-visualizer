// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * The cached allocations are released by matching the payloads they were counted from against the query
 * cache, so the hook must hand the queries' own data to the count. A real client and the real query hooks
 * pin that here; only the HTTP layer is stubbed.
 */

import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider, QueryKey } from '@tanstack/react-query';
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import { Provider, createStore } from 'jotai';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AllocationKind } from '../src/definitions/AllocationSizes';
import Endpoints from '../src/definitions/Endpoints';
import { ReportFolder } from '../src/definitions/Reports';
import {
    BUFFERS_BY_OPERATION_QUERY_KEY,
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
} from '../src/definitions/ReportQueryKeys';
import getRunAllocations from '../src/functions/getRunAllocations';
import { WHOLE_REPORT_GC_TIME_MS } from '../src/functions/reportQueryLifetimes';
import { useAllocationSizes } from '../src/hooks/useAllocationSizes';
import axiosInstance from '../src/libs/axiosInstance';
import { BufferType } from '../src/model/BufferType';
import { activeProfilerReportAtom } from '../src/store/app';
import { applyTestReportQueryLifetimes } from './helpers/reportQueryLifetimes';

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

const REPORT = { path: '/reports/run', reportName: 'run' } as ReportFolder;

const BUFFER_BY_TYPE: Partial<Record<BufferType, [address: number, size: number]>> = {
    [BufferType.L1]: [100, 2048],
    [BufferType.L1_SMALL]: [200, 16],
    [BufferType.DRAM]: [300, 4096],
};

const getBody = (url: string, bufferType: BufferType | undefined): unknown => {
    if (url === Endpoints.OPERATION_RECORDS) {
        return {
            operations: [
                {
                    id: 1,
                    name: 'ttnn.op',
                    arguments: [],
                    inputs: [],
                    outputs: [{ id: 7, address: 100, buffer_type: BufferType.L1 }],
                },
            ],
            next_cursor: null,
            has_more: false,
            total_count: 1,
        };
    }

    if (url === Endpoints.CIRCULAR_BUFFER_ALLOCATIONS) {
        return [{ operation_id: 1, address: 400, size: 64 }];
    }

    const [address, size] = (bufferType === undefined ? undefined : BUFFER_BY_TYPE[bufferType]) ?? [0, 0];

    return [{ id: 1, name: 'ttnn.op', buffers: [{ address, size, device_id: 0, buffer_type: bufferType }] }];
};

// Fresh bodies per request, as a refetch would bring.
const answerRequests = () =>
    vi.mocked(axiosInstance.get).mockImplementation((url, config) =>
        Promise.resolve({
            data: getBody(String(url), (config?.params as { buffer_type: BufferType } | undefined)?.buffer_type),
            headers: {},
        }),
    );

const RUN_KEYS: QueryKey[] = [
    [OPERATION_RECORDS_QUERY_KEY, REPORT.path],
    [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.L1, REPORT.path],
    [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.L1_SMALL, REPORT.path],
    [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.DRAM, REPORT.path],
    [CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY, REPORT.path],
];

// Five real queries settle through React Query's own scheduling, which can outlast waitFor's 1 s default on a busy run.
const WAIT_FOR_OPTIONS = { timeout: 5000 };

afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
    getRunAllocations.reset();
});

describe('useAllocationSizes over the real queries', () => {
    it('keeps the count across remounts, and lets it go with the queries gcTime evicts', async () => {
        const queryClient = new QueryClient();
        const store = createStore();

        applyTestReportQueryLifetimes(queryClient);
        store.set(activeProfilerReportAtom, REPORT);
        answerRequests();

        const wrapper = ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        );
        const mount = () => renderHook(() => useAllocationSizes(), { wrapper });

        const first = mount();
        await waitFor(() => expect(first.result.current.allocations).not.toBeNull(), WAIT_FOR_OPTIONS);
        const counted = first.result.current.allocations;
        // The served circular buffer reaches the count as the operation's own.
        expect(counted).toContainEqual({
            kind: AllocationKind.CIRCULAR_BUFFER,
            address: 400,
            size: 64,
            firstOperationId: 1,
            lastOperationId: 1,
            tensorId: null,
        });
        const payloads = RUN_KEYS.map((queryKey) => queryClient.getQueryData(queryKey)) as Parameters<
            typeof getRunAllocations
        >;
        first.unmount();

        const second = mount();
        expect(second.result.current.allocations).toBe(counted);
        // The count holds the queries' own payloads, which is what lets their eviction release it.
        expect(getRunAllocations(...payloads)).toBe(counted);
        const requests = vi.mocked(axiosInstance.get).mock.calls.length;

        vi.useFakeTimers();
        second.unmount();
        await vi.advanceTimersByTimeAsync(WHOLE_REPORT_GC_TIME_MS);
        vi.useRealTimers();

        expect(queryClient.getQueryCache().find({ queryKey: [OPERATION_RECORDS_QUERY_KEY] })).toBeUndefined();
        expect(queryClient.getQueryCache().find({ queryKey: [CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY] })).toBeUndefined();
        expect(getRunAllocations(...payloads)).not.toBe(counted);
        getRunAllocations.reset();

        const third = mount();
        await waitFor(() => expect(third.result.current.allocations).not.toBeNull(), WAIT_FOR_OPTIONS);
        expect(vi.mocked(axiosInstance.get).mock.calls.length).toBeGreaterThan(requests);
        expect(third.result.current.allocations).not.toBe(counted);
        expect(third.result.current.allocations).toEqual(counted);
    });
});
