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
import Endpoints from '../src/definitions/Endpoints';
import { ReportFolder } from '../src/definitions/Reports';
import { BUFFERS_BY_OPERATION_QUERY_KEY, OPERATIONS_QUERY_KEY } from '../src/definitions/ReportQueryKeys';
import getRunAllocations from '../src/functions/getRunAllocations';
import { WHOLE_REPORT_GC_TIME_MS, applyReportQueryLifetimes } from '../src/functions/reportQueryLifetimes';
import { useAllocationSizes } from '../src/hooks/useAllocationSizes';
import axiosInstance from '../src/libs/axiosInstance';
import { BufferType } from '../src/model/BufferType';
import { activeProfilerReportAtom } from '../src/store/app';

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

// Fresh bodies per request, as a refetch would bring.
const answerRequests = () =>
    vi.mocked(axiosInstance.get).mockImplementation((url, config) => {
        const bufferType = (config?.params as { buffer_type: BufferType } | undefined)?.buffer_type;
        const [address, size] = (bufferType === undefined ? undefined : BUFFER_BY_TYPE[bufferType]) ?? [0, 0];

        return Promise.resolve({
            data:
                url === Endpoints.OPERATIONS_LIST
                    ? [
                          {
                              id: 1,
                              name: 'ttnn.op',
                              stack_trace: '',
                              arguments: [],
                              inputs: [],
                              outputs: [{ id: 7, address: 100, buffer_type: BufferType.L1 }],
                              device_operations: [],
                          },
                      ]
                    : [
                          {
                              id: 1,
                              name: 'ttnn.op',
                              buffers: [{ address, size, device_id: 0, buffer_type: bufferType }],
                          },
                      ],
            headers: {},
        });
    });

const RUN_KEYS: QueryKey[] = [
    [OPERATIONS_QUERY_KEY, REPORT.path],
    [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.L1, REPORT.path],
    [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.L1_SMALL, REPORT.path],
    [BUFFERS_BY_OPERATION_QUERY_KEY, BufferType.DRAM, REPORT.path],
];

// Four real queries settle through React Query's own scheduling, which can outlast waitFor's 1 s default on a busy run.
const LOAD_WAIT = { timeout: 5000 };

let stopLifetimes: (() => void) | null = null;

afterEach(() => {
    cleanup();
    stopLifetimes?.();
    stopLifetimes = null;
    vi.useRealTimers();
    vi.clearAllMocks();
    getRunAllocations.reset();
});

describe('useAllocationSizes over the real queries', () => {
    it('keeps the count across remounts, and lets it go with the queries gcTime evicts', async () => {
        const queryClient = new QueryClient();
        const store = createStore();

        stopLifetimes = applyReportQueryLifetimes(queryClient);
        store.set(activeProfilerReportAtom, REPORT);
        answerRequests();

        const wrapper = ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        );
        const mount = () => renderHook(() => useAllocationSizes(), { wrapper });

        const first = mount();
        await waitFor(() => expect(first.result.current.allocations).not.toBeNull(), LOAD_WAIT);
        const counted = first.result.current.allocations;
        const payloads = RUN_KEYS.map((queryKey) => queryClient.getQueryData(queryKey));
        first.unmount();

        const second = mount();
        expect(second.result.current.allocations).toBe(counted);
        // The count holds the queries' own payloads, which is what lets their eviction release it.
        expect(getRunAllocations(...(payloads as Parameters<typeof getRunAllocations>))).toBe(counted);
        const requests = vi.mocked(axiosInstance.get).mock.calls.length;

        vi.useFakeTimers();
        second.unmount();
        await vi.advanceTimersByTimeAsync(WHOLE_REPORT_GC_TIME_MS);
        vi.useRealTimers();

        expect(queryClient.getQueryCache().find({ queryKey: [OPERATIONS_QUERY_KEY] })).toBeUndefined();
        expect(getRunAllocations(...(payloads as Parameters<typeof getRunAllocations>))).not.toBe(counted);
        getRunAllocations.reset();

        const third = mount();
        await waitFor(() => expect(third.result.current.allocations).not.toBeNull(), LOAD_WAIT);
        expect(vi.mocked(axiosInstance.get).mock.calls.length).toBeGreaterThan(requests);
        expect(third.result.current.allocations).not.toBe(counted);
        expect(third.result.current.allocations).toEqual(counted);
    });
});
